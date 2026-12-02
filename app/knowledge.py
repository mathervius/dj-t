"""Optional, cached music-chart knowledge.

The public server does not include a chart dataset. An operator may supply a
compatible local gzip/JSON bundle through ``DJT_CHART_DATA``; it is imported
into SQLite once, matched to local recordings, and reused by station creation
and selection. Existing cached evidence is preserved when no bundle is present.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import re
import threading
from collections import defaultdict
from pathlib import Path
from typing import Iterable

from .db import MUSIC_KNOWLEDGE_SCHEMA, now_iso, tx
from .genres import normalize_text

logger = logging.getLogger("djt.knowledge")

BUNDLE_SOURCE = "billboard_music_charts"
DEFAULT_SOURCE = "billboard_hot_100"
VERSION = 3
# Chart data is not distributable with the public server. Operators may supply a
# compatible gzip/JSON bundle at this path or through DJT_CHART_DATA.
CHART_DATA_ENV = "DJT_CHART_DATA"

CHART_SOURCES = {
    "billboard_hot_100": {
        "chart": "hot_100",
        "label": "Billboard Hot 100",
        "evidence_type": "billboard_hot_100_chart_success",
        "years": (1958, 2026),
        "note": "Hot 100 chart success; combines the chart's era-specific inputs.",
    },
    "billboard_pop_songs": {
        "chart": "pop_songs",
        "label": "Billboard Pop Airplay",
        "evidence_type": "billboard_pop_airplay",
        "years": (1992, 2018),
        "note": "Pop radio airplay chart; distinct from Hot 100.",
    },
    "billboard_hot_rock_songs": {
        "chart": "hot_rock_songs",
        "label": "Billboard Hot Rock Songs",
        "evidence_type": "billboard_hot_rock_songs",
        "years": (2009, 2018),
        "note": "Billboard rock songs chart; distinct from Mainstream Rock radio.",
    },
    "billboard_hot_country_songs": {
        "chart": "hot_country_songs",
        "label": "Billboard Hot Country Songs",
        "evidence_type": "billboard_hot_country_songs",
        "years": (1958, 2018),
        "note": "Billboard country chart; distinct from Hot 100.",
    },
    "billboard_hot_rnb_hiphop_songs": {
        "chart": "hot_rnb_hiphop_songs",
        "label": "Billboard R&B/Hip-Hop Songs",
        "evidence_type": "billboard_hot_rnb_hiphop_songs",
        "years": (1958, 2018),
        "note": "Billboard R&B/Hip-Hop chart; distinct from Hot 100.",
    },
    "billboard_alternative_airplay": {
        "chart": "alternative_airplay",
        "label": "Billboard Alternative Airplay",
        "evidence_type": "billboard_alternative_year_end",
        "years": (2006, 2025),
        "note": "Year-end Alternative Airplay rank; distinct from Hot 100.",
    },
}
MIN_MATCH_CONFIDENCE = 0.75
_LOCK = threading.Lock()

_FEATURE_RE = re.compile(r"\b(?:feat|ft|featuring|with)\b", re.IGNORECASE)
_TRAILING_BRACKET_RE = re.compile(r"\s*[\(\[].*?[\)\]]\s*$")
_TRAILING_DASH_RE = re.compile(r"\s+-\s+.*$")
_VERSION_PENALTY_RE = re.compile(
    r"\b(?:live|demo|instrumental|karaoke|tribute|cover|acoustic|remix|mix)\b",
    re.IGNORECASE,
)


def ensure_schema(conn) -> None:
    conn.executescript(MUSIC_KNOWLEDGE_SCHEMA)


def chart_data_path(explicit: str | Path | None = None) -> Path | None:
    if explicit:
        return Path(explicit).expanduser()
    value = os.environ.get(CHART_DATA_ENV, "").strip()
    return Path(value).expanduser() if value else None


def _seed_payload(path: Path) -> dict:
    if path.suffix.lower() == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _seed_fingerprint(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        stat = path.stat()
    except OSError:
        return {"path": str(path), "missing": True}
    return {
        "path": str(path), "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
    }


def _artist_variants(value: str | None) -> dict[str, float]:
    """Normalized artist keys with a small false-match penalty."""
    norm = normalize_text(value)
    if not norm:
        return {}
    variants = {norm: 0.0}
    if norm.startswith("the "):
        variants[norm[4:]] = 0.04
    # A chart credit often adds a featured artist while the local artist is the
    # primary act. Keep the full key as the strongest match.
    primary = _FEATURE_RE.split(norm, maxsplit=1)[0].strip()
    if primary and primary != norm:
        variants[primary] = 0.08
    # Collaboration credits are useful only as a fallback; the exact title
    # still has to match.
    if " and " in norm:
        first = norm.split(" and ", 1)[0].strip()
        if len(first) >= 4:
            variants[first] = 0.14
    return variants


def _title_variants(value: str | None) -> dict[str, float]:
    norm = normalize_text(value)
    if not norm:
        return {}
    variants = {norm: 0.0}
    raw = str(value or "")
    stripped = normalize_text(_TRAILING_BRACKET_RE.sub("", raw).strip())
    if stripped and stripped != norm:
        variants[stripped] = 0.06
    dash = normalize_text(_TRAILING_DASH_RE.sub("", raw).strip())
    if dash and dash not in variants:
        variants[dash] = 0.06
    featured = normalize_text(_FEATURE_RE.split(raw, maxsplit=1)[0].strip())
    if featured and featured not in variants:
        variants[featured] = 0.08
    return variants


def _version_penalty(title: str | None, album: str | None) -> float:
    text = f"{title or ''} {album or ''}"
    return 0.12 if _VERSION_PENALTY_RE.search(text) else 0.0


def _record_for_track(track, artist_penalty: float, title_penalty: float) -> dict:
    return {
        "track_id": int(track["id"]),
        "artist_penalty": artist_penalty,
        "title_penalty": title_penalty,
        "year": track["year"],
        "album": track["album"],
        "title": track["title"],
    }


def _match_records(conn, evidence_rows) -> tuple[list[dict], dict[int, dict]]:
    """Match chart evidence to local recordings with conservative normalization."""
    tracks = conn.execute(
        "SELECT id, artist, title, album, year FROM tracks WHERE available=1"
    ).fetchall()
    by_key: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for track in tracks:
        for artist_key, artist_penalty in _artist_variants(track["artist"]).items():
            for title_key, title_penalty in _title_variants(track["title"]).items():
                by_key[(artist_key, title_key)].append(
                    _record_for_track(track, artist_penalty, title_penalty)
                )

    matches: dict[tuple[int, int], dict] = {}
    for evidence in evidence_rows:
        artist_variants = _artist_variants(evidence["artist"])
        title_variants = _title_variants(evidence["title"])
        year_start = int(evidence["year_start"] or 0)
        year_end = int(evidence["year_end"] or year_start)
        for artist_key, artist_penalty in artist_variants.items():
            for title_key, title_penalty in title_variants.items():
                for track in by_key.get((artist_key, title_key), ()):
                    title = track["title"]
                    album = track["album"]
                    score = (
                        1.0
                        - artist_penalty
                        - title_penalty
                        - track["artist_penalty"]
                        - track["title_penalty"]
                        - _version_penalty(title, album)
                    )
                    year = track["year"]
                    if year is not None and year_start:
                        if year_start - 1 <= int(year) <= year_end + 1:
                            score += 0.03
                        elif int(year) < year_start - 5 or int(year) > year_end + 5:
                            score -= 0.05
                    if score < MIN_MATCH_CONFIDENCE:
                        continue
                    key = (int(evidence["id"]), track["track_id"])
                    previous = matches.get(key)
                    if previous is None or score > previous["score"]:
                        method = "exact"
                        if artist_penalty or title_penalty:
                            method = "normalized_variant"
                        if track["artist_penalty"] or track["title_penalty"]:
                            method = "normalized_variant"
                        matches[key] = {
                            "evidence_id": int(evidence["id"]),
                            "track_id": track["track_id"],
                            "score": round(min(1.0, score), 3),
                            "method": method,
                            "preferred": 0,
                            "notes": {
                                "artist_key": artist_key,
                                "title_key": title_key,
                                "year": year,
                            },
                        }
    # Keep the best local recording per chart evidence. Other acceptable
    # versions remain stored but are not preferred.
    grouped: dict[int, list[dict]] = defaultdict(list)
    for item in matches.values():
        grouped[item["evidence_id"]].append(item)
    for group in grouped.values():
        best = max(group, key=lambda item: (
            item["score"], 1 if item["notes"].get("year") else 0,
        ))
        best["preferred"] = 1
    return list(matches.values()), grouped


def _state(conn) -> dict | None:
    row = conn.execute(
        "SELECT * FROM music_research_state WHERE source=?", (BUNDLE_SOURCE,)
    ).fetchone()
    return dict(row) if row else None


def _summary(conn, state: dict | None = None) -> dict:
    state = state or _state(conn) or {}
    return {
        "source": BUNDLE_SOURCE,
        "status": state.get("status", "empty"),
        "version": int(state.get("version", 0) or 0),
        "records": int(state.get("records", 0) or 0),
        "matched_entries": int(state.get("matched_entries", 0) or 0),
        "matched_tracks": int(state.get("matched_tracks", 0) or 0),
        "imported_at": state.get("imported_at"),
        "matched_at": state.get("matched_at"),
        "last_error": state.get("last_error"),
    }


def ensure_music_knowledge(conn, *, force: bool = False,
                          data_path: str | Path | None = None) -> dict:
    """Import and match an optional operator-supplied chart index.

    The public image does not contain chart data. Existing evidence imported by
    an older installation is preserved and rematched; a missing or removed
    bundle never deletes rows from SQLite. A fresh installation without chart
    data reports ``unavailable`` so normal station generation can continue
    without a chart gate.
    """
    ensure_schema(conn)
    path = chart_data_path(data_path)
    fingerprint = _seed_fingerprint(path)
    with _LOCK:
        state = _state(conn)
        track_count = int(conn.execute(
            "SELECT count(*) FROM tracks WHERE available=1"
        ).fetchone()[0])
        details: dict = {}
        try:
            details = json.loads((state or {}).get("details_json") or "{}")
        except ValueError:
            details = {}
        same_tracks = int(details.get("track_count", -1)) == track_count
        hit_count = int(conn.execute(
            "SELECT count(*) FROM music_hit_tracks"
        ).fetchone()[0])
        same_seed = (not path) or details.get("data_fingerprint") == fingerprint
        if (
            not force
            and state is not None
            and same_tracks
            and same_seed
            and (
                (state.get("status") == "ready"
                 and int(state.get("version") or 0) == VERSION
                 and (int(state.get("matched_tracks") or 0) == 0 or hit_count > 0))
                or state.get("status") == "unavailable"
            )
        ):
            return _summary(conn, state)

        now = now_iso()
        payload = None
        records: list = []
        seed_error = None
        if path is not None:
            try:
                payload = _seed_payload(path)
                records = list(payload.get("records") or [])
            except Exception as exc:
                seed_error = exc
                logger.warning(
                    "music_knowledge_seed_unavailable path=%s category=%s",
                    path, type(exc).__name__,
                )

        existing_evidence = int(conn.execute(
            "SELECT count(*) FROM music_evidence"
        ).fetchone()[0])
        if payload is None and existing_evidence == 0:
            status = "error" if seed_error is not None else "unavailable"
            last_error = str(seed_error)[:500] if seed_error is not None else None
            with tx(conn):
                conn.execute(
                    """INSERT INTO music_research_state(
                           source,status,version,records,matched_entries,matched_tracks,
                           last_error,imported_at,matched_at,details_json)
                       VALUES(?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(source) DO UPDATE SET
                           status=excluded.status, last_error=excluded.last_error,
                           details_json=excluded.details_json""",
                    (BUNDLE_SOURCE, status, VERSION, 0, 0, 0, last_error,
                     None, None, json.dumps({"track_count": track_count,
                                            "data_fingerprint": fingerprint})),
                )
            return _summary(conn)

        needs_import = (
            payload is not None
            and (
                force
                or state is None
                or state.get("status") != "ready"
                or int(state.get("version") or 0) != VERSION
                or not same_seed
            )
        )
        if needs_import:
            with tx(conn):
                conn.execute("DELETE FROM track_music_evidence")
                conn.execute("DELETE FROM music_hit_tracks")
                conn.execute("DELETE FROM music_evidence")
                for record in records:
                    conn.execute(
                        """INSERT INTO music_evidence(
                               source,chart,evidence_type,artist,title,artist_key,title_key,
                               chart_years_json,year_start,year_end,peak_position,
                               weeks_on_chart,weeks_at_no1,first_chart_date,last_chart_date,
                               confidence,status,provenance_json,method,version,
                               fetched_at,created_at,updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            record["source"], record["chart"], record["evidence_type"],
                            record["artist"], record["title"],
                            record["artist_key"], record["title_key"],
                            json.dumps(record.get("chart_years") or []),
                            record.get("year_start"), record.get("year_end"),
                            record.get("peak_position"), record.get("weeks_on_chart", 0),
                            record.get("weeks_at_no1", 0), record.get("first_chart_date"),
                            record.get("last_chart_date"), 1.0, "verified",
                            json.dumps({
                                "source_repo": (payload.get("sources") or {}).get(
                                    record["source"], {}
                                ).get("repo", payload.get("source_repo")),
                                "source_urls": (payload.get("sources") or {}).get(
                                    record["source"], {}
                                ).get("urls", [payload.get("source_url")]),
                                "source_commit": (payload.get("sources") or {}).get(
                                    record["source"], {}
                                ).get("commit", payload.get("source_commit")),
                                "license": (payload.get("sources") or {}).get(
                                    record["source"], {}
                                ).get("license", payload.get("license")),
                                "notes": payload.get("notes") or [],
                                "chart_years": record.get("chart_years") or [],
                            }, ensure_ascii=False),
                            "billboard_weekly_aggregate", VERSION,
                            payload.get("fetched_at"), now, now,
                        ),
                    )

        evidence_rows = conn.execute(
            """SELECT id,source,artist,title,artist_key,title_key,year_start,year_end,
                      peak_position,weeks_on_chart
               FROM music_evidence ORDER BY id"""
        ).fetchall()
        with tx(conn):
            conn.execute("DELETE FROM track_music_evidence")
            conn.execute("DELETE FROM music_hit_tracks")
        matches, grouped = _match_records(conn, evidence_rows)
        evidence_by_id = {int(row["id"]): row for row in evidence_rows}
        with tx(conn):
            conn.executemany(
                """INSERT INTO track_music_evidence(
                       track_id,evidence_id,match_method,match_confidence,preferred,
                       notes_json,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                [
                    (
                        item["track_id"], item["evidence_id"], item["method"],
                        item["score"], item["preferred"],
                        json.dumps(item["notes"], ensure_ascii=False), now,
                    )
                    for item in matches
                ],
            )
            conn.executemany(
                """INSERT INTO music_hit_tracks(
                       track_id,evidence_id,source,year_start,year_end,
                       peak_position,weeks_on_chart,preferred)
                   VALUES(?,?,?,?,?,?,?,?)""",
                [
                    (
                        item["track_id"], item["evidence_id"],
                        evidence_by_id[item["evidence_id"]]["source"],
                        evidence_by_id[item["evidence_id"]]["year_start"],
                        evidence_by_id[item["evidence_id"]]["year_end"],
                        evidence_by_id[item["evidence_id"]]["peak_position"],
                        evidence_by_id[item["evidence_id"]]["weeks_on_chart"],
                        item["preferred"],
                    )
                    for item in matches
                ],
            )
            matched_entries = len(grouped)
            matched_tracks = len({item["track_id"] for item in matches if item["preferred"]})
            imported_at = (state or {}).get("imported_at") or now
            source_commit = (
                payload.get("source_commit") if payload is not None
                else (details or {}).get("source_commit")
            )
            evidence_type = (
                "billboard_music_charts" if payload is not None
                else (details or {}).get("evidence_type") or "operator_chart_data"
            )
            conn.execute(
                """INSERT INTO music_research_state(
                       source,status,version,records,matched_entries,matched_tracks,
                       last_error,imported_at,matched_at,details_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(source) DO UPDATE SET
                       status='ready', version=excluded.version,
                       records=excluded.records, matched_entries=excluded.matched_entries,
                       matched_tracks=excluded.matched_tracks, last_error=NULL,
                       imported_at=excluded.imported_at, matched_at=excluded.matched_at,
                       details_json=excluded.details_json""",
                (
                    BUNDLE_SOURCE, "ready", VERSION,
                    len(records) if payload is not None else len(evidence_rows),
                    matched_entries, matched_tracks, None, imported_at, now,
                    json.dumps({
                        "track_count": track_count,
                        "source_commit": source_commit,
                        "evidence_type": evidence_type,
                        "data_fingerprint": fingerprint if payload is not None else (details or {}).get("data_fingerprint", {}),
                    }),
                ),
            )
        return _summary(conn)

def invalidate_track_evidence(conn, track_id: int) -> None:
    """Remove chart matches for a recording whose identity tags changed.

    The next research request rematches the existing cached chart index; the
    full external/seed import is not repeated.
    """
    try:
        conn.execute("DELETE FROM track_music_evidence WHERE track_id=?", (int(track_id),))
        conn.execute("DELETE FROM music_hit_tracks WHERE track_id=?", (int(track_id),))
        row = conn.execute(
            "SELECT details_json FROM music_research_state WHERE source=?", (BUNDLE_SOURCE,)
        ).fetchone()
        if row:
            try:
                details = json.loads(row["details_json"] or "{}")
            except ValueError:
                details = {}
            details["track_count"] = -1
            conn.execute(
                "UPDATE music_research_state SET details_json=? WHERE source=?",
                (json.dumps(details, ensure_ascii=False), BUNDLE_SOURCE),
            )
    except Exception:
        logger.exception("music_evidence_invalidate_failed track=%s", track_id)


def evidence_scores(
    conn, track_ids: list[int], *, sources: Iterable[str] | None = None,
) -> dict[int, dict]:
    ids = [int(item) for item in track_ids if item is not None]
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    source_list = [source for source in (sources or []) if source in CHART_SOURCES]
    source_sql = ""
    params: list = []
    if source_list:
        source_sql = " AND me.source IN (" + ",".join("?" for _ in source_list) + ")"
        params.extend(source_list)
    params.extend(ids)
    rows = conn.execute(
        f"""SELECT tme.track_id,
                   MAX(tme.preferred) AS preferred,
                   MIN(me.peak_position) AS peak,
                   MAX(me.weeks_on_chart) AS weeks,
                   MAX(me.weeks_at_no1) AS weeks_at_no1,
                   MIN(me.year_start) AS year_start,
                   MAX(me.year_end) AS year_end,
                   MAX(me.source) AS source,
                   MAX(me.chart) AS chart,
                   MAX(me.evidence_type) AS evidence_type,
                   MAX(tme.match_confidence) AS confidence,
                   COUNT(*) AS evidence_count
            FROM track_music_evidence tme
            JOIN music_evidence me ON me.id=tme.evidence_id
            WHERE 1=1 {source_sql}
              AND tme.track_id IN ({placeholders})
            GROUP BY tme.track_id""",
        [*params],
    ).fetchall()
    return {
        int(row["track_id"]): {
            "preferred": bool(row["preferred"]),
            "peak": int(row["peak"]) if row["peak"] is not None else None,
            "weeks": int(row["weeks"] or 0),
            "weeks_at_no1": int(row["weeks_at_no1"] or 0),
            "year_start": row["year_start"],
            "year_end": row["year_end"],
            "source": row["source"],
            "chart": row["chart"],
            "evidence_type": row["evidence_type"],
            "confidence": float(row["confidence"] or 0),
            "evidence_count": int(row["evidence_count"] or 0),
        }
        for row in rows
    }



def source_stats(conn, source: str) -> dict:
    """Counts for one distinct chart source, not the whole bundle."""
    records = int(conn.execute(
        "SELECT count(*) FROM music_evidence WHERE source=?", (source,)
    ).fetchone()[0])
    matched_entries = int(conn.execute(
        """SELECT count(DISTINCT tme.evidence_id)
           FROM track_music_evidence tme
           JOIN music_evidence me ON me.id=tme.evidence_id
           WHERE me.source=?""", (source,)
    ).fetchone()[0])
    matched_tracks = int(conn.execute(
        """SELECT count(DISTINCT tme.track_id)
           FROM track_music_evidence tme
           JOIN music_evidence me ON me.id=tme.evidence_id
           WHERE me.source=? AND tme.preferred=1""", (source,)
    ).fetchone()[0])
    return {
        "records": records,
        "matched_entries": matched_entries,
        "matched_tracks": matched_tracks,
    }


def attach_chart_evidence(conn, profile: dict) -> dict:
    """Attach verified chart eligibility to a parsed popularity request."""
    popularity = profile.get("popularity") or {}
    if popularity.get("kind") != "hits":
        return profile
    intent = profile.get("chart_intent") or {}
    source = str(intent.get("source") or DEFAULT_SOURCE)
    max_peak = intent.get("max_peak")
    fallback = bool(intent.get("fallback"))
    fallback_note = intent.get("note") if fallback else None
    if source not in CHART_SOURCES:
        fallback = True
        fallback_note = (
            f"{intent.get('requested_label') or intent.get('source') or 'Requested format'} "
            "historical data is unavailable; using Billboard Hot 100 evidence."
        )
        source = DEFAULT_SOURCE
    source_meta = CHART_SOURCES[source]
    try:
        summary = ensure_music_knowledge(conn)
    except Exception as exc:
        logger.exception("music_knowledge_unavailable")
        profile["knowledge"] = {
            "source": source, "status": "error", "require_verified": False,
            "limited": True, "note": f"Chart research unavailable: {type(exc).__name__}",
        }
        return profile
    if summary.get("status") != "ready":
        profile["knowledge"] = {
            "source": source, "status": summary.get("status", "unavailable"),
            "require_verified": False, "limited": True,
            "note": "Chart research is unavailable; no hit filter applied.",
        }
        return profile
    stats = source_stats(conn, source)
    if isinstance(popularity, dict):
        popularity["catalog_supported"] = bool(stats["matched_tracks"])
        popularity["evidence_source"] = source
        popularity["note"] = (
            f"Verified {source_meta['label']} evidence is cached locally; "
            "station eligibility uses matched local recordings."
        )
    note = source_meta["note"]
    if fallback_note:
        note = f"{note} {fallback_note}"
    label = source_meta["label"]
    if max_peak == 1:
        label += " #1 hits"
    elif max_peak == 40:
        label += " Top 40 hits"
    else:
        label += " hits"
    profile["knowledge"] = {
        "source": source,
        "chart": source_meta["chart"],
        "evidence_type": source_meta["evidence_type"],
        "label": label,
        "max_peak": int(max_peak) if max_peak is not None else None,
        "status": "ready",
        "version": summary.get("version"),
        "records": stats["records"],
        "matched_entries": stats["matched_entries"],
        "matched_tracks": stats["matched_tracks"],
        "require_verified": True,
        "limited": False,
        "fallback": fallback,
        "note": note,
    }
    return profile
