"""Persistent music enrichment and bounded background research.

Original tags are never changed. AI/web-derived knowledge lives in
``artist_enrichment`` and ``track_enrichment``; the ``tracks`` table keeps
materialized effective values so station selection stays a fast SQLite query.
Manual overrides are authoritative and are never overwritten by research.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from . import jobs, lyrics
from .db import connect, now_iso, tx
from .genres import (
    FAMILY_LABELS,
    detect_families,
    detect_moods,
    genre_families,
    normalize_text,
)
from .research import (
    ENRICH_VERSION,
    Gate,
    ResearchBudgetError,
    ResearchContext,
    ResearchError,
    research_artist,
    research_lyrics,
    stat_get,
    stat_inc,
)
from .safety import SAFETY_VERSION

logger = logging.getLogger("djt.enrichment")

ARTIST_STATUSES = ("pending", "enriched", "reviewed", "stale", "error")
TRACK_STATUSES = ("pending", "enriched", "reviewed", "stale", "error")


def artist_key(name: str | None) -> str:
    return normalize_text(name) or (name or "").strip().lower()


def _json(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def _now() -> str:
    return now_iso()


def _activity_key(name: str) -> str:
    return f"activity:{datetime.now(timezone.utc).date().isoformat()}:{name}"


def _track_snapshot(conn, uid: str):
    return conn.execute(
        """SELECT t.enrichment_source, l.status AS lyrics_status
           FROM tracks t LEFT JOIN track_lyrics l ON l.track_id=t.id
           WHERE t.uid=?""",
        (uid,),
    ).fetchone()


def _record_track_activity(conn, uid: str, before, result: str | None,
                           failed: bool = False) -> None:
    after = _track_snapshot(conn, uid)
    if failed or result in {"error", "missing", "deferred"}:
        stat_inc(conn, _activity_key("failures"))
        return
    stat_inc(conn, _activity_key("tracks"))
    before_source = before["enrichment_source"] if before is not None else None
    after_source = after["enrichment_source"] if after is not None else None
    if after_source and (after_source != before_source or result == "enriched"):
        stat_inc(conn, _activity_key("metadata_updated"))
    before_lyrics = before["lyrics_status"] if before is not None else None
    after_lyrics = after["lyrics_status"] if after is not None else None
    if (
        after_lyrics in {"complete", "partial", "instrumental"}
        and after_lyrics != before_lyrics
    ):
        stat_inc(conn, _activity_key("lyrics_found"))


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------


def enqueue(conn: sqlite3.Connection, kind: str, key: str, *, priority: int = 0,
            reason: str | None = None, force: bool = False,
            not_before: str | None = None, queue_max: int = 200) -> bool:
    if kind not in {"artist", "track"} or not key:
        return False
    existing = conn.execute(
        "SELECT * FROM research_queue WHERE kind=? AND key=?", (kind, key)
    ).fetchone()
    if existing is not None:
        if existing["state"] in {"queued", "running"}:
            conn.execute(
                "UPDATE research_queue SET priority=MAX(priority,?), reason=COALESCE(?,reason), "
                "force=MAX(force,?), not_before=CASE WHEN ? THEN NULL ELSE not_before END, "
                "updated_at=? WHERE id=?",
                (int(priority), reason, 1 if force else 0, 1 if force else 0,
                 _now(), existing["id"]),
            )
            return False
        if existing["state"] == "done" and not force:
            return False
        if not force and existing["not_before"] and existing["not_before"] > _now():
            return False
        conn.execute(
            """UPDATE research_queue SET state='queued', priority=?, reason=?,
                      force=?, attempts=attempts+1, not_before=?, updated_at=?, last_error=NULL
               WHERE id=?""",
            (int(priority), reason, 1 if force else 0, not_before, _now(), existing["id"]),
        )
        return True
    queued = conn.execute(
        "SELECT count(*) FROM research_queue WHERE state IN ('queued','running')"
    ).fetchone()[0]
    if int(queued) >= int(queue_max):
        return False
    conn.execute(
        """INSERT INTO research_queue(kind, key, priority, reason, force, state, attempts,
                                      not_before, created_at, updated_at)
           VALUES(?,?,?,?,?, 'queued', 0, ?, ?, ?)""",
        (kind, key, int(priority), reason, 1 if force else 0, not_before, _now(), _now()),
    )
    return True


def enqueue_track(conn, uid: str, *, priority: int = 50, reason: str = "manual",
                  force: bool = False, queue_max: int = 200) -> bool:
    row = conn.execute("SELECT uid, artist FROM tracks WHERE uid=?", (uid,)).fetchone()
    if row is None:
        return False
    added = False
    if row["artist"]:
        added |= enqueue(conn, "artist", artist_key(row["artist"]), priority=priority + 50,
                         reason=reason, force=force, queue_max=queue_max)
    added |= enqueue(conn, "track", row["uid"], priority=priority, reason=reason,
                     force=force, queue_max=queue_max)
    return added


def enqueue_track_only(conn, uid: str, *, priority: int = 50, reason: str = "safety",
                       force: bool = False, queue_max: int = 200) -> bool:
    """Queue a track without also queueing its artist.

    Safety work is recording-specific. The worker can still add the artist as a
    dependency when genre context is needed, but station safety candidates do
    not flood the queue with artist jobs.
    """
    row = conn.execute("SELECT available FROM tracks WHERE uid=?", (uid,)).fetchone()
    if row is None or not int(row["available"] or 0):
        return False
    return enqueue(conn, "track", uid, priority=priority, reason=reason,
                   force=force, queue_max=queue_max)


def enqueue_tracks(conn, uids, *, priority: int = 50, reason: str = "station",
                   force: bool = False, limit: int = 20, queue_max: int = 200) -> int:
    added = 0
    for uid in list(dict.fromkeys(uids))[:limit]:
        if enqueue_track(conn, uid, priority=priority, reason=reason, force=force,
                         queue_max=queue_max):
            added += 1
    return added


def enqueue_stale(conn, *, limit: int = 10, queue_max: int = 200) -> int:
    added = 0
    rows = conn.execute(
        "SELECT uid FROM track_enrichment te JOIN tracks t ON t.id=te.track_id "
        "WHERE (te.status='stale' OR te.version < ?) "
        "AND (te.retry_after IS NULL OR te.retry_after<=?) "
        "AND te.manual_override=0 LIMIT ?",
        (ENRICH_VERSION, _now(), limit),
    ).fetchall()
    for row in rows:
        if enqueue_track(conn, row["uid"], priority=20, reason="stale", queue_max=queue_max):
            added += 1
    rows = conn.execute(
        "SELECT artist_name FROM artist_enrichment "
        "WHERE (status='stale' OR version < ?) AND manual_override=0 "
        "AND (retry_after IS NULL OR retry_after<=?) LIMIT ?",
        (ENRICH_VERSION, _now(), limit),
    ).fetchall()
    for row in rows:
        if enqueue(conn, "artist", artist_key(row["artist_name"]), priority=30,
                   reason="stale", queue_max=queue_max):
            added += 1
    return added


def _queue_next(conn):
    now = _now()
    row = conn.execute(
        "SELECT * FROM research_queue WHERE state='queued' "
        "AND (not_before IS NULL OR not_before<=?) "
        "ORDER BY priority DESC, id LIMIT 1",
        (now,),
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE research_queue SET state='running', updated_at=? WHERE id=?",
        (now, row["id"]),
    )
    return row


def _queue_done(conn, item_id: int) -> None:
    conn.execute(
        "UPDATE research_queue SET state='done', updated_at=?, last_error=NULL WHERE id=?",
        (_now(), item_id),
    )


def _queue_retry(conn, item: sqlite3.Row, error: str, *, minutes: int = 60) -> None:
    retry = (datetime.now(timezone.utc).replace(microsecond=0)
             + timedelta(minutes=minutes)).isoformat()
    conn.execute(
        """UPDATE research_queue SET state='queued', attempts=attempts+1,
                  not_before=?, updated_at=?, last_error=? WHERE id=?""",
        (retry, _now(), error[:300], item["id"]),
    )


def _queue_retry_until(conn, item: sqlite3.Row, error: str, retry: str) -> None:
    conn.execute(
        """UPDATE research_queue SET state='queued', attempts=attempts+1,
                  not_before=?, updated_at=?, last_error=? WHERE id=?""",
        (retry, _now(), error[:300], item["id"]),
    )


def _queue_skip(conn, item_id: int, reason: str) -> None:
    conn.execute(
        "UPDATE research_queue SET state='skipped', updated_at=?, last_error=? WHERE id=?",
        (_now(), reason[:300], item_id),
    )


# ---------------------------------------------------------------------------
# Effective metadata helpers
# ---------------------------------------------------------------------------


def _effective_safety(conn, track_id: int, status: str, reason: str,
                      confidence: float, source: str, checked_at: str | None = None) -> bool:
    row = conn.execute(
        "SELECT safety_status, safety_source, safety_confidence FROM tracks WHERE id=?",
        (track_id,),
    ).fetchone()
    if row is None:
        return False
    if row["safety_source"] == "manual":
        return False
    current_conf = float(row["safety_confidence"] or 0.0)
    current_status = row["safety_status"] or "unknown"
    if status == "unknown" and current_status != "unknown" and current_conf > 0:
        return False
    if current_status != "unknown" and current_conf > float(confidence) + 0.001:
        return False
    conn.execute(
        """UPDATE tracks SET safety_status=?, safety_reason=?, safety_source=?,
                  safety_confidence=?, safety_checked_at=?, safety_version=?
           WHERE id=?""",
        (status, reason, source, round(float(confidence), 3),
         checked_at or _now(), SAFETY_VERSION, track_id),
    )
    return True


def _effective_genre(conn, track_id: int, families: list[str], subgenre: str | None,
                     moods: list[str], energy: float | None, confidence: float,
                     source: str, now: str) -> bool:
    row = conn.execute(
        "SELECT enrichment_source, enrichment_confidence FROM tracks WHERE id=?",
        (track_id,),
    ).fetchone()
    if row is None:
        return False
    if row["enrichment_source"] == "manual":
        return False
    current = float(row["enrichment_confidence"] or 0.0)
    if row["enrichment_source"] and current > float(confidence) + 0.05:
        return False
    family1 = families[0] if families else None
    family2 = families[1] if len(families) > 1 else None
    conn.execute(
        """UPDATE tracks SET genre_family=?, genre_family2=?, subgenre=?,
                  moods_json=?, energy=?, enrichment_source=?,
                  enrichment_confidence=?, enrichment_updated_at=?
           WHERE id=?""",
        (family1, family2, subgenre, json.dumps(moods, ensure_ascii=False),
         energy, source, round(float(confidence), 3), now, track_id),
    )
    return True


# ---------------------------------------------------------------------------
# Artist enrichment
# ---------------------------------------------------------------------------


def _artist_payload(row) -> dict:
    return {
        "artist_key": row["artist_key"],
        "artist_name": row["artist_name"],
        "mbid": row["mbid"],
        "genres": _json(row["genres_json"], []),
        "families": _json(row["families_json"], []),
        "moods": _json(row["moods_json"], []),
        "energy": row["energy"],
        "related": _json(row["related_json"], []),
        "influences": _json(row["influences_json"], []),
        "confidence": row["confidence"],
        "source": row["source"],
        "evidence": _json(row["evidence_json"], {}),
        "method": row["method"],
        "version": row["version"],
        "status": row["status"],
        "manual_override": bool(row["manual_override"]),
        "last_enriched_at": row["last_enriched_at"],
        "last_checked_at": row["last_checked_at"],
        "retry_after": row["retry_after"],
        "last_error": row["last_error"],
    }


def _artist_row(conn, name: str):
    return conn.execute(
        "SELECT * FROM artist_enrichment WHERE artist_key=?", (artist_key(name),)
    ).fetchone()


def apply_artist_to_tracks(conn: sqlite3.Connection, artist, *, source: str | None = None,
                           method: str | None = None, confidence: float | None = None) -> int:
    """Apply artist-level genre/mood knowledge to all of its recordings.

    Track-level manual or stronger recording evidence always wins. One artist
    lookup therefore improves many tracks without duplicate web requests.
    """
    if artist is None:
        return 0
    families = _json(artist["families_json"], [])
    moods = _json(artist["moods_json"], [])
    genres = _json(artist["genres_json"], [])
    if not families:
        return 0
    subgenre = genres[0]["name"] if genres and isinstance(genres[0], dict) else (
        genres[0] if genres and isinstance(genres[0], str) else None
    )
    conf = float(confidence if confidence is not None else artist["confidence"] or 0.0)
    src = source or artist["source"] or "musicbrainz_artist"
    meth = method or artist["method"] or "musicbrainz_artist_v1"
    now = _now()
    name = artist["artist_name"]
    patterns = [f"{name} feat%", f"{name} featuring %", f"{name} with %"]
    rows = conn.execute(
        """SELECT t.id, t.uid, t.artist, t.base_genre_family, t.base_genre_family2,
                  t.genre_family, t.genre_family2, t.mtime_ns AS file_mtime_ns, t.size,
                  te.track_id AS te_id, te.status AS te_status,
                  te.confidence AS te_confidence, te.manual_override AS te_manual,
                  te.method AS te_method, te.source AS te_source
           FROM tracks t LEFT JOIN track_enrichment te ON te.track_id=t.id
           WHERE t.available=1 AND (
               t.artist COLLATE NOCASE=?
               OR t.artist COLLATE NOCASE LIKE ?
               OR t.artist COLLATE NOCASE LIKE ?
               OR t.artist COLLATE NOCASE LIKE ?)
           LIMIT 3000""",
        (name, *patterns),
    ).fetchall()
    applied = 0
    with tx(conn):
        for row in rows:
            if row["te_manual"]:
                continue
            if (row["te_status"] in {"enriched", "reviewed"}
                    and float(row["te_confidence"] or 0) > conf + 0.05
                    and row["te_method"] not in {"artist_inherited", "manual_artist"}):
                continue
            is_collab = row["artist"].strip().lower() != name.strip().lower()
            row_conf = conf * 0.9 if is_collab else conf
            _effective_genre(conn, int(row["id"]), families, subgenre, moods,
                             artist["energy"], row_conf, src, now)
            evidence = json.dumps(
                {"artist_mbid": artist["mbid"], "artist_name": artist["artist_name"],
                 "genres": genres[:6], "collaboration_credit": is_collab},
                ensure_ascii=False,
            )
            if row["te_id"] is None:
                conn.execute(
                    """INSERT INTO track_enrichment(
                           track_id, artist_key, status, genre, subgenre, family, family2,
                           moods_json, energy, confidence, source, evidence_json, method,
                           version, file_mtime_ns, file_size, last_enriched_at,
                           last_checked_at, created_at, updated_at)
                       VALUES(?,?, 'enriched', ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (row["id"], artist_key(row["artist"]), subgenre, subgenre,
                     families[0] if families else None,
                     families[1] if len(families) > 1 else None,
                     json.dumps(moods, ensure_ascii=False), artist["energy"], row_conf,
                     src, evidence, meth, ENRICH_VERSION,
                     row["file_mtime_ns"], row["size"], now, now, now, now),
                )
            else:
                conn.execute(
                    """UPDATE track_enrichment SET artist_key=?, status='enriched',
                              genre=?, subgenre=?, family=?, family2=?, moods_json=?,
                              energy=?, confidence=?, source=?, evidence_json=?, method=?,
                              version=?, last_enriched_at=?, last_checked_at=?, updated_at=?
                       WHERE track_id=? AND manual_override=0
                         AND NOT (status IN ('enriched','reviewed') AND confidence > ?
                                  AND method NOT IN ('artist_inherited','manual_artist'))""",
                    (artist_key(row["artist"]),
                     subgenre, subgenre, families[0] if families else None,
                     families[1] if len(families) > 1 else None,
                     json.dumps(moods, ensure_ascii=False), artist["energy"], row_conf,
                     src, evidence, meth, ENRICH_VERSION, now, now, now,
                     row["id"], row_conf),
                )
            applied += 1
    return applied


def enrich_artist(conn: sqlite3.Connection, name: str, ctx: ResearchContext,
                  *, force: bool = False) -> str:
    existing = _artist_row(conn, name)
    if existing is not None and existing["manual_override"]:
        return "reviewed"
    now = _now()
    if (existing is not None and not force
            and existing["status"] in {"enriched", "reviewed"}
            and int(existing["version"] or 0) >= ENRICH_VERSION
            and existing["last_checked_at"]
            and (existing["retry_after"] is None or existing["retry_after"] > now)):
        return "cached"

    result = research_artist(ctx, name, force=force)
    status = result.get("status")
    if status == "ok":
        families = result.get("families") or []
        genres = result.get("genres") or []
        moods = result.get("moods") or []
        related = result.get("related") or []
        influences = result.get("influences") or []
        confidence = float(result.get("confidence") or 0.0)
        if (existing is not None and existing["status"] == "enriched"
                and float(existing["confidence"] or 0) > confidence + 0.05):
            # Do not overwrite stronger existing knowledge with weaker evidence.
            conn.execute(
                "UPDATE artist_enrichment SET last_checked_at=?, retry_after=?, updated_at=? "
                "WHERE artist_key=?",
                (now, result.get("retry_after") or _retry_days(90), now,
                 artist_key(name)),
            )
            apply_artist_to_tracks(conn, existing)
            return "kept_stronger"
        conn.execute(
            """INSERT INTO artist_enrichment(
                   artist_key, artist_name, mbid, genres_json, families_json, moods_json,
                   energy, related_json, influences_json, confidence, source, evidence_json,
                   method, version, status, manual_override, last_enriched_at, last_checked_at,
                   retry_after, last_error, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'enriched', 0, ?,?,?, NULL, ?,?)
               ON CONFLICT(artist_key) DO UPDATE SET
                   artist_name=excluded.artist_name, mbid=excluded.mbid,
                   genres_json=excluded.genres_json, families_json=excluded.families_json,
                   moods_json=excluded.moods_json, energy=excluded.energy,
                   related_json=excluded.related_json, influences_json=excluded.influences_json,
                   confidence=excluded.confidence, source=excluded.source,
                   evidence_json=excluded.evidence_json, method=excluded.method,
                   version=excluded.version, status='enriched', last_enriched_at=excluded.last_enriched_at,
                   last_checked_at=excluded.last_checked_at, retry_after=excluded.retry_after,
                   last_error=NULL, updated_at=excluded.updated_at
               WHERE artist_enrichment.manual_override=0""",
            (artist_key(name), result.get("artist_name") or name, result.get("mbid"),
             json.dumps(genres, ensure_ascii=False), json.dumps(families),
             json.dumps(moods), result.get("energy"),
             json.dumps(related, ensure_ascii=False),
             json.dumps(influences, ensure_ascii=False), confidence,
             result.get("source") or "musicbrainz",
             json.dumps(result.get("evidence") or {}, ensure_ascii=False),
             result.get("method") or "musicbrainz_artist_v1", ENRICH_VERSION,
             now, now, result.get("retry_after") or _retry_days(90), now, now),
        )
        artist = _artist_row(conn, name)
        if artist is not None:
            apply_artist_to_tracks(conn, artist)
        stat_inc(conn, "artists_enriched")
        return "enriched"
    if status == "deferred":
        # Temporary provider failure: leave the queue in control and let the
        # worker reschedule after the provider gate's backoff. Do not write a
        # negative artist result.
        return "deferred"
    if status == "not_found":
        _record_artist_failure(conn, name, existing, "not_found", result, retry_days=7)
        return "not_found"
    if status == "error":
        _record_artist_failure(conn, name, existing, result.get("error") or "error",
                               result, retry_hours=4)
        return "error"
    return status or "pending"


def _retry_days(days: int) -> str:
    from datetime import timedelta
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds")


def _retry_hours(hours: int) -> str:
    from datetime import timedelta
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds")


def _record_artist_failure(conn, name: str, existing, reason: str, result: dict, *,
                           retry_days: int = 0, retry_hours: int = 0) -> None:
    retry = _retry_days(retry_days) if retry_days else _retry_hours(retry_hours or 4)
    now = _now()
    if existing is None:
        conn.execute(
            """INSERT INTO artist_enrichment(
                   artist_key, artist_name, status, confidence, source, evidence_json,
                   method, version, last_checked_at, retry_after, last_error, created_at,
                   updated_at)
               VALUES(?,?,?,0,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(artist_key) DO UPDATE SET
                   last_checked_at=excluded.last_checked_at, retry_after=excluded.retry_after,
                   last_error=excluded.last_error, updated_at=excluded.updated_at""",
            (artist_key(name), name, "stale", "musicbrainz",
             json.dumps({"result": {k: result.get(k) for k in ("status", "error", "query_name")}}),
             "musicbrainz_artist_v1", ENRICH_VERSION, now, retry, reason, now, now),
        )
    else:
        # Preserve existing enriched data; only attach the retry/error metadata.
        conn.execute(
            "UPDATE artist_enrichment SET last_checked_at=?, retry_after=?, last_error=?, "
            "updated_at=? WHERE artist_key=? AND manual_override=0",
            (now, retry, reason, now, artist_key(name)),
        )
    stat_inc(conn, "research_errors")


# ---------------------------------------------------------------------------
# Track enrichment and safety
# ---------------------------------------------------------------------------


def _track_row(conn, uid: str):
    return conn.execute("SELECT * FROM tracks WHERE uid=?", (uid,)).fetchone()


def _track_enrichment(conn, track_id: int):
    return conn.execute(
        "SELECT * FROM track_enrichment WHERE track_id=?", (track_id,)
    ).fetchone()


def _artist_for_track(conn, track):
    if not track["artist"]:
        return None
    row = conn.execute(
        "SELECT * FROM artist_enrichment WHERE artist_key=?", (artist_key(track["artist"]),)
    ).fetchone()
    if row is None or row["status"] not in {"enriched", "reviewed"}:
        return None
    return row


def _track_payload(row) -> dict:
    if row is None:
        return {}
    return {
        "track_id": row["track_id"],
        "artist_key": row["artist_key"],
        "status": row["status"],
        "genre": row["genre"],
        "subgenre": row["subgenre"],
        "family": row["family"],
        "family2": row["family2"],
        "moods": _json(row["moods_json"], []),
        "energy": row["energy"],
        "confidence": row["confidence"],
        "source": row["source"],
        "evidence": _json(row["evidence_json"], {}),
        "method": row["method"],
        "version": row["version"],
        "recording_mbid": row["recording_mbid"],
        "release_mbid": row["release_mbid"],
        "lyrics_source": row["lyrics_source"],
        "lyrics_match": row["lyrics_match"],
        "lyrics_explicit": row["lyrics_explicit"],
        "safety_status": row["safety_status"],
        "safety_confidence": row["safety_confidence"],
        "safety_source": row["safety_source"],
        "safety_evidence": _json(row["safety_evidence_json"], {}),
        "safety_method": row["safety_method"],
        "safety_version": row["safety_version"],
        "safety_checked_at": row["safety_checked_at"],
        "manual_override": bool(row["manual_override"]),
        "last_enriched_at": row["last_enriched_at"],
        "last_checked_at": row["last_checked_at"],
        "retry_after": row["retry_after"],
        "last_error": row["last_error"],
    }


def enrich_track(conn: sqlite3.Connection, uid: str, ctx: ResearchContext,
                 *, force: bool = False) -> str:
    track = _track_row(conn, uid)
    if track is None:
        return "missing"
    te = _track_enrichment(conn, int(track["id"]))
    if te is not None and te["manual_override"]:
        return "reviewed"
    now = _now()
    stale_manual_safety = (
        te is not None and te["safety_source"] == "manual" and not te["manual_override"]
    )
    if (te is not None and not force and not stale_manual_safety
            and te["status"] in {"enriched", "reviewed"}
            and int(te["version"] or 0) >= ENRICH_VERSION
            and te["last_checked_at"]
            and (te["retry_after"] is None or te["retry_after"] > now)
            and (te["safety_status"] not in {None, "unknown"} or te["retry_after"])):
        return "cached"

    artist = _artist_for_track(conn, track)
    if artist is None and track["artist"]:
        enqueue(conn, "artist", artist_key(track["artist"]), priority=120,
                reason="track_dependency", queue_max=int(getattr(ctx.config, "enrich_queue_max", 200)))

    base_status = track["base_safety_status"] or track["safety_status"] or "unknown"
    base_reason = track["base_safety_reason"] or track["safety_reason"] or "no_evidence"
    base_conf = float(track["safety_confidence"] or 0.0)
    base_source = track["safety_source"] or "none"

    safety_result = None
    safety_checked = False
    research_error = None
    if (te is not None and te["status"] in {"enriched", "reviewed"}
            and te["safety_checked_at"]
            and not (te["safety_source"] == "manual" and not te["manual_override"])):
        if te["safety_status"] not in {None, "unknown"} or (
            te["retry_after"] is not None and te["retry_after"] > now
        ):
            safety_result = None  # reuse existing valid evidence
            safety_checked = True
    if safety_result is None and not safety_checked:
        if base_status in {"safe", "unsafe"} and not force:
            safety_result = {
                "status": base_status, "reason": base_reason, "confidence": base_conf,
                "source": base_source or "local", "instrumental": False,
                "lyrics_hash": None, "lyrics_chars": 0, "version_hint": None,
                "evidence": {"evidence": "local metadata/lyrics"}, "cache_hit": False,
            }
        else:
            try:
                safety_result = research_lyrics(
                    ctx, dict(track), force=force, include_text=True,
                )
                safety_checked = True
            except ResearchBudgetError as exc:
                research_error = str(exc)
            except Exception as exc:
                logger.exception("lyrics_research_failed uid=%s", uid)
                research_error = f"{type(exc).__name__}: {exc}"

    genre_families_list = _json(artist["families_json"], []) if artist is not None else []
    genres = _json(artist["genres_json"], []) if artist is not None else []
    moods = _json(artist["moods_json"], []) if artist is not None else []
    subgenre = None
    if genres and isinstance(genres[0], dict):
        subgenre = genres[0].get("name")
    artist_conf = float(artist["confidence"] or 0.0) if artist is not None else 0.0
    artist_source = artist["source"] if artist is not None else None
    artist_method = artist["method"] if artist is not None else None

    # Decide which fields this operation may update.
    valid_existing = (
        te is not None and te["status"] in {"enriched", "reviewed"}
        and not (te["safety_source"] == "manual" and not te["manual_override"])
    )
    existing_safety_conf = float(te["safety_confidence"] or 0.0) if valid_existing else 0.0
    existing_safety = te["safety_status"] if valid_existing else None
    accept_safety = False
    if safety_result is not None and safety_result.get("status") in {"safe", "unsafe"}:
        accept_safety = (
            existing_safety is None or existing_safety == "unknown"
            or float(safety_result.get("confidence") or 0) >= existing_safety_conf
        )
    elif safety_result is not None and safety_result.get("status") == "unknown":
        accept_safety = existing_safety is None or existing_safety == "unknown"

    accept_genre = artist is not None and bool(genre_families_list)
    if te is not None and accept_genre:
        if (te["status"] in {"enriched", "reviewed"} and float(te["confidence"] or 0) > artist_conf + 0.05
                and te["method"] not in {"artist_inherited", "manual_artist"}):
            accept_genre = False

    values = {
        "status": "error" if research_error else "enriched",
        "genre": None,
        "subgenre": None,
        "family": None,
        "family2": None,
        "moods": [],
        "energy": None,
        "confidence": 0.0,
        "source": None,
        "evidence": {},
        "method": None,
        "safety_status": None,
        "safety_confidence": None,
        "safety_source": None,
        "safety_evidence": {},
        "safety_method": None,
        "safety_version": SAFETY_VERSION,
        "safety_checked_at": None,
        "lyrics_source": None,
        "lyrics_match": None,
        "lyrics_explicit": None,
        "last_error": research_error,
    }
    if accept_genre:
        values.update({
            "genre": subgenre,
            "subgenre": subgenre,
            "family": genre_families_list[0],
            "family2": genre_families_list[1] if len(genre_families_list) > 1 else None,
            "moods": moods,
            "energy": artist["energy"],
            "confidence": artist_conf,
            "source": artist_source,
            "evidence": {"artist_mbid": artist["mbid"], "artist_name": artist["artist_name"]},
            "method": artist_method or "artist_inherited",
        })
    if safety_result is not None and safety_score_usable(safety_result, accept_safety):
        values.update({
            "safety_status": safety_result.get("status"),
            "safety_confidence": safety_result.get("confidence"),
            "safety_source": safety_result.get("source"),
            "safety_evidence": safety_result.get("evidence") or {},
            "safety_method": "lrclib_lyrics_v1" if safety_result.get("source") in {"lrclib", "lyrics_ovh"} else "local_safety_v3",
            "safety_checked_at": now if safety_checked or safety_result is not None else None,
            "lyrics_source": safety_result.get("source") if safety_result.get("source") in {"lrclib", "lyrics_ovh"} else None,
            "lyrics_match": (safety_result.get("evidence") or {}).get("match_score"),
            "lyrics_explicit": safety_result.get("version_hint"),
        })

    retry_after = now
    if safety_result is not None:
        retry_after = (
            safety_result.get("retry_after")
            or (_retry_days(90) if safety_result.get("status") in {"safe", "unsafe"} else _retry_days(7))
        )
    elif research_error:
        retry_after = _retry_hours(2)
    elif te is not None and te["retry_after"]:
        # Cached/checked evidence: keep the existing retry horizon.
        retry_after = te["retry_after"]

    with tx(conn):
        if te is None:
            conn.execute(
                """INSERT INTO track_enrichment(
                       track_id, artist_key, status, genre, subgenre, family, family2,
                       moods_json, energy, confidence, source, evidence_json, method, version,
                       recording_mbid, release_mbid, lyrics_source, lyrics_match,
                       lyrics_explicit, safety_status, safety_confidence, safety_source,
                       safety_evidence_json, safety_method, safety_version, safety_checked_at,
                       file_mtime_ns, file_size, last_enriched_at, last_checked_at,
                       retry_after, last_error, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (track["id"], artist_key(track["artist"]), values["status"],
                 values["genre"], values["subgenre"], values["family"], values["family2"],
                 json.dumps(values["moods"], ensure_ascii=False), values["energy"],
                 values["confidence"], values["source"],
                 json.dumps(values["evidence"], ensure_ascii=False), values["method"],
                 ENRICH_VERSION, None, None, values["lyrics_source"],
                 values["lyrics_match"], values["lyrics_explicit"],
                 values["safety_status"], values["safety_confidence"],
                 values["safety_source"],
                 json.dumps(values["safety_evidence"], ensure_ascii=False),
                 values["safety_method"], values["safety_version"],
                 values["safety_checked_at"], track["mtime_ns"], track["size"],
                 now, now, retry_after, values["last_error"], now, now),
            )
        else:
            # Preserve stronger safety/genre evidence and never touch manual rows.
            if not accept_safety:
                values["safety_status"] = te["safety_status"]
                values["safety_confidence"] = te["safety_confidence"]
                values["safety_source"] = te["safety_source"]
                values["safety_evidence"] = _json(te["safety_evidence_json"], {})
                values["safety_method"] = te["safety_method"]
                values["safety_checked_at"] = te["safety_checked_at"]
                values["lyrics_source"] = te["lyrics_source"]
                values["lyrics_match"] = te["lyrics_match"]
                values["lyrics_explicit"] = te["lyrics_explicit"]
            if not accept_genre:
                values["genre"] = te["genre"]
                values["subgenre"] = te["subgenre"]
                values["family"] = te["family"]
                values["family2"] = te["family2"]
                values["moods"] = _json(te["moods_json"], [])
                values["energy"] = te["energy"]
                values["confidence"] = te["confidence"]
                values["source"] = te["source"]
                values["evidence"] = _json(te["evidence_json"], {})
                values["method"] = te["method"]
            conn.execute(
                """UPDATE track_enrichment SET artist_key=?, status=?, genre=?, subgenre=?,
                          family=?, family2=?, moods_json=?, energy=?, confidence=?, source=?,
                          evidence_json=?, method=?, version=?, lyrics_source=?, lyrics_match=?,
                          lyrics_explicit=?, safety_status=?, safety_confidence=?,
                          safety_source=?, safety_evidence_json=?, safety_method=?,
                          safety_version=?, safety_checked_at=?, file_mtime_ns=?, file_size=?,
                          last_enriched_at=?, last_checked_at=?, retry_after=?, last_error=?,
                          updated_at=?
                   WHERE track_id=? AND manual_override=0""",
                (artist_key(track["artist"]), values["status"], values["genre"],
                 values["subgenre"], values["family"], values["family2"],
                 json.dumps(values["moods"], ensure_ascii=False), values["energy"],
                 values["confidence"], values["source"],
                 json.dumps(values["evidence"], ensure_ascii=False), values["method"],
                 ENRICH_VERSION, values["lyrics_source"], values["lyrics_match"],
                 values["lyrics_explicit"], values["safety_status"],
                 values["safety_confidence"], values["safety_source"],
                 json.dumps(values["safety_evidence"], ensure_ascii=False),
                 values["safety_method"], values["safety_version"],
                 values["safety_checked_at"], track["mtime_ns"], track["size"],
                 now, now, retry_after, values["last_error"], now, track["id"]),
            )
        if accept_safety and values["safety_status"] in {"safe", "unsafe", "unknown"}:
            _effective_safety(conn, int(track["id"]), values["safety_status"],
                              safety_result.get("reason") or "manual", float(values["safety_confidence"] or 0),
                              values["safety_source"] or "research", values["safety_checked_at"])
        if accept_genre:
            _effective_genre(conn, int(track["id"]), genre_families_list, subgenre,
                             moods, artist["energy"], artist_conf, artist_source or "musicbrainz_artist", now)
    if safety_result is not None and (
        safety_result.get("lyrics_text")
        or safety_result.get("instrumental")
        or safety_result.get("reason") in {"no_match", "ambiguous_match", "research_error"}
    ):
        try:
            lyrics.store_research_result(
                conn, int(track["id"]), safety_result, apply_effective=False,
            )
        except Exception:
            logger.exception("lyrics_persist_failed track=%s", track["id"])
    stat_inc(conn, "tracks_enriched")
    if safety_result is not None:
        stat_inc(conn, "safety_classified")
    return "enriched"


def safety_score_usable(result: dict, accept: bool) -> bool:
    if not accept:
        return False
    return result.get("status") in {"safe", "unsafe", "unknown"}


# ---------------------------------------------------------------------------
# Manual overrides
# ---------------------------------------------------------------------------


def _validate_families(families: list[str] | None, genre: str | None) -> list[str]:
    values: list[str] = []
    for family in families or []:
        family = str(family).strip().lower()
        if family in FAMILY_LABELS and family not in values:
            values.append(family)
    if not values and genre:
        fam1, fam2 = genre_families(genre)
        for family in (fam1, fam2):
            if family and family not in values:
                values.append(family)
    return values[:4]


def set_track_override(conn: sqlite3.Connection, uid: str, data: dict) -> dict:
    track = _track_row(conn, uid)
    if track is None:
        raise LookupError("track not found")
    genre_fields = {"genre", "subgenre", "families", "moods", "energy"}
    genre_override = any(key in data for key in genre_fields)
    safety_override = "safety_status" in data and data.get("safety_status") is not None

    genre = data.get("genre")
    subgenre = data.get("subgenre")
    families = _validate_families(data.get("families"), genre)
    moods = [str(m).strip().lower() for m in (data.get("moods") or []) if str(m).strip()]
    energy = data.get("energy")
    if energy is not None:
        energy = max(0.0, min(1.0, float(energy)))
    safety = data.get("safety_status")
    if safety is not None and safety not in {"safe", "unsafe", "unknown"}:
        raise ValueError("safety_status must be safe, unsafe, or unknown")

    now = _now()
    te = _track_enrichment(conn, int(track["id"]))
    old_override = _json(te["override_json"], {}) if te is not None else {}
    genre_override = genre_override or bool(old_override.get("genre_override"))
    safety_override = safety_override or bool(old_override.get("safety_override"))
    current_families = []
    if te is not None:
        current_families = [f for f in (te["family"], te["family2"]) if f]
        current_genre = te["genre"]
        current_subgenre = te["subgenre"]
        current_moods = _json(te["moods_json"], [])
        current_energy = te["energy"]
        current_source = te["source"]
        current_confidence = te["confidence"] or 0.0
    else:
        current_families = [f for f in (track["genre_family"], track["genre_family2"]) if f]
        current_genre = None
        current_subgenre = track["subgenre"]
        current_moods = _json(track["moods_json"], [])
        current_energy = track["energy"]
        current_source = track["enrichment_source"]
        current_confidence = track["enrichment_confidence"] or 0.0

    if genre_override:
        new_families = families or current_families
        new_genre = genre if genre is not None else current_genre
        new_subgenre = subgenre if subgenre is not None else current_subgenre
        new_moods = moods if "moods" in data else current_moods
        new_energy = energy if "energy" in data else current_energy
    else:
        new_families = current_families
        new_genre = current_genre
        new_subgenre = current_subgenre
        new_moods = current_moods
        new_energy = current_energy
    family1 = new_families[0] if new_families else None
    family2 = new_families[1] if len(new_families) > 1 else None
    override = {
        "genre": new_genre, "subgenre": new_subgenre, "families": new_families,
        "moods": new_moods, "energy": new_energy, "safety_status": safety,
        "genre_override": genre_override, "safety_override": safety_override,
        "note": data.get("note"),
    }
    with tx(conn):
        if te is None:
            conn.execute(
                """INSERT INTO track_enrichment(
                       track_id, artist_key, status, genre, subgenre, family, family2,
                       moods_json, energy, confidence, source, evidence_json, method, version,
                       safety_status, safety_confidence, safety_source, safety_evidence_json,
                       safety_method, safety_version, safety_checked_at, manual_override,
                       override_json, file_mtime_ns, file_size, last_enriched_at,
                       last_checked_at, created_at, updated_at)
                   VALUES(?,?, 'reviewed', ?,?,?,?,?,?,?,?,?, 'manual_override',?,
                          ?,?,?,?,?,?,?,1,?,?,?,?,?,?,?)""",
                (track["id"], artist_key(track["artist"]), new_genre, new_subgenre,
                 family1, family2, json.dumps(new_moods), new_energy,
                 1.0 if genre_override else current_confidence,
                 "manual" if genre_override else current_source,
                 json.dumps({"manual": True, "genre_override": genre_override}),
                 ENRICH_VERSION, safety, 1.0 if safety else None,
                 "manual" if safety else None,
                 json.dumps({"manual": True}) if safety else "{}",
                 "manual_override" if safety else None,
                 SAFETY_VERSION if safety else 0, now if safety else None,
                 json.dumps(override, ensure_ascii=False), track["mtime_ns"], track["size"],
                 now, now, now, now),
            )
        elif genre_override:
            conn.execute(
                """UPDATE track_enrichment SET status='reviewed', genre=?, subgenre=?,
                          family=?, family2=?, moods_json=?, energy=?, confidence=1.0,
                          source='manual', evidence_json=?, method='manual_override',
                          version=?, safety_status=COALESCE(?,safety_status),
                          safety_confidence=CASE WHEN ? IS NULL THEN safety_confidence ELSE 1.0 END,
                          safety_source=CASE WHEN ? IS NULL THEN safety_source ELSE 'manual' END,
                          safety_evidence_json=CASE WHEN ? IS NULL THEN safety_evidence_json ELSE ? END,
                          safety_method=CASE WHEN ? IS NULL THEN safety_method ELSE 'manual_override' END,
                          safety_version=CASE WHEN ? IS NULL THEN safety_version ELSE ? END,
                          safety_checked_at=CASE WHEN ? IS NULL THEN safety_checked_at ELSE ? END,
                          manual_override=1, override_json=?, updated_at=?
                   WHERE track_id=?""",
                (new_genre, new_subgenre, family1, family2, json.dumps(new_moods),
                 new_energy, json.dumps({"manual": True}), ENRICH_VERSION, safety,
                 safety, safety, safety, json.dumps({"manual": True}), safety,
                 safety, safety, safety, now,
                 json.dumps(override, ensure_ascii=False), now, track["id"]),
            )
        else:
            conn.execute(
                """UPDATE track_enrichment SET status='reviewed', manual_override=1,
                          safety_status=COALESCE(?,safety_status),
                          safety_confidence=CASE WHEN ? IS NULL THEN safety_confidence ELSE 1.0 END,
                          safety_source=CASE WHEN ? IS NULL THEN safety_source ELSE 'manual' END,
                          safety_evidence_json=CASE WHEN ? IS NULL THEN safety_evidence_json ELSE ? END,
                          safety_method=CASE WHEN ? IS NULL THEN safety_method ELSE 'manual_override' END,
                          safety_version=CASE WHEN ? IS NULL THEN safety_version ELSE ? END,
                          safety_checked_at=CASE WHEN ? IS NULL THEN safety_checked_at ELSE ? END,
                          override_json=?, updated_at=? WHERE track_id=?""",
                (safety, safety, safety, safety, json.dumps({"manual": True}), safety,
                 safety, safety, safety, now,
                 json.dumps(override, ensure_ascii=False), now, track["id"]),
            )
        if genre_override:
            conn.execute(
                """UPDATE tracks SET genre_family=?, genre_family2=?, subgenre=?,
                          moods_json=?, energy=?, enrichment_source='manual',
                          enrichment_confidence=1.0, enrichment_updated_at=? WHERE id=?""",
                (family1, family2, new_subgenre, json.dumps(new_moods), new_energy,
                 now, track["id"]),
            )
        if safety:
            conn.execute(
                """UPDATE tracks SET safety_status=?, safety_reason='manual_override',
                          safety_source='manual', safety_confidence=1.0,
                          safety_checked_at=?, safety_version=? WHERE id=?""",
                (safety, now, SAFETY_VERSION, track["id"]),
            )
    return provenance(conn, uid)


def clear_track_override(conn: sqlite3.Connection, uid: str) -> dict:
    track = _track_row(conn, uid)
    if track is None:
        raise LookupError("track not found")
    te = _track_enrichment(conn, int(track["id"]))
    if te is None or not te["manual_override"]:
        return provenance(conn, uid)
    override = _json(te["override_json"], {})
    genre_override = bool(override.get("genre_override"))
    safety_override = bool(override.get("safety_override"))
    now = _now()
    with tx(conn):
        conn.execute(
            """UPDATE track_enrichment SET manual_override=0, status='stale',
                      override_json=NULL, updated_at=? WHERE track_id=?""",
            (now, track["id"]),
        )
        if genre_override:
            conn.execute(
                """UPDATE track_enrichment SET genre=NULL, subgenre=NULL, family=?,
                          family2=?, moods_json='[]', energy=NULL, confidence=0,
                          source=NULL, method=NULL, updated_at=? WHERE track_id=?""",
                (track["base_genre_family"], track["base_genre_family2"], now, track["id"]),
            )
            conn.execute(
                """UPDATE tracks SET genre_family=base_genre_family,
                          genre_family2=base_genre_family2, subgenre=NULL, moods_json='[]',
                          energy=NULL, enrichment_source=NULL, enrichment_confidence=NULL,
                          enrichment_updated_at=NULL WHERE id=?""",
                (track["id"],),
            )
        if safety_override:
            conn.execute(
                """UPDATE track_enrichment SET safety_status=NULL, safety_confidence=NULL,
                          safety_source=NULL, safety_evidence_json='{}', safety_method=NULL,
                          safety_checked_at=NULL, safety_version=0, updated_at=?
                   WHERE track_id=?""",
                (now, track["id"]),
            )
            conn.execute(
                """UPDATE tracks SET safety_status=base_safety_status,
                          safety_reason=base_safety_reason, safety_source='local_base',
                          safety_confidence=CASE base_safety_status
                              WHEN 'safe' THEN 0.75 WHEN 'unsafe' THEN 0.90 ELSE 0.0 END,
                          safety_checked_at=?, safety_version=? WHERE id=?""",
                (now, SAFETY_VERSION, track["id"]),
            )
    enqueue(conn, "track", uid, priority=80, reason="override_cleared", force=True)
    stat_inc(conn, "overrides_cleared")
    return provenance(conn, uid)


def clear_track_safety_override(conn: sqlite3.Connection, uid: str) -> dict:
    """Clear only the manual safety override, preserving genre overrides."""
    track = _track_row(conn, uid)
    if track is None:
        raise LookupError("track not found")
    te = _track_enrichment(conn, int(track["id"]))
    if te is None or not te["manual_override"]:
        return provenance(conn, uid)
    override = _json(te["override_json"], {})
    if not override.get("safety_override"):
        return provenance(conn, uid)
    genre_override = bool(override.get("genre_override"))
    override["safety_override"] = False
    now = _now()
    with tx(conn):
        conn.execute(
            """UPDATE track_enrichment SET safety_status=NULL, safety_confidence=NULL,
                      safety_source=NULL, safety_evidence_json='{}', safety_method=NULL,
                      safety_checked_at=NULL, safety_version=0,
                      manual_override=?, status=?, override_json=?, updated_at=?
               WHERE track_id=?""",
            (1 if genre_override else 0,
             "reviewed" if genre_override else "stale",
             json.dumps(override, ensure_ascii=False) if genre_override else None,
             now, track["id"]),
        )
        conn.execute(
            """UPDATE tracks SET safety_status=base_safety_status,
                      safety_reason=base_safety_reason, safety_source='local_base',
                      safety_confidence=CASE base_safety_status
                          WHEN 'safe' THEN 0.75 WHEN 'unsafe' THEN 0.90 ELSE 0.0 END,
                      safety_checked_at=?, safety_version=? WHERE id=?""",
            (now, SAFETY_VERSION, track["id"]),
        )
    stat_inc(conn, "overrides_cleared")
    return provenance(conn, uid)


def set_artist_override(conn: sqlite3.Connection, name: str, data: dict) -> dict:
    key = artist_key(name)
    genres = [str(g).strip() for g in (data.get("genres") or []) if str(g).strip()]
    families = _validate_families(data.get("families"), ", ".join(genres) if genres else None)
    moods = [str(m).strip().lower() for m in (data.get("moods") or []) if str(m).strip()]
    related = data.get("related_artists") or []
    energy = data.get("energy")
    if energy is not None:
        energy = max(0.0, min(1.0, float(energy)))
    now = _now()
    override = {
        "genres": genres, "families": families, "moods": moods,
        "energy": energy, "related_artists": related, "note": data.get("note"),
    }
    conn.execute(
        """INSERT INTO artist_enrichment(
               artist_key, artist_name, genres_json, families_json, moods_json, energy,
               related_json, confidence, source, evidence_json, method, version, status,
               manual_override, override_json, last_enriched_at, last_checked_at,
               created_at, updated_at)
           VALUES(?,?,?,?,?,?,?,1.0,'manual',?, 'manual_override',?, 'reviewed',1,?,?,?,?,?)
           ON CONFLICT(artist_key) DO UPDATE SET
               genres_json=excluded.genres_json, families_json=excluded.families_json,
               moods_json=excluded.moods_json, energy=excluded.energy,
               related_json=excluded.related_json, confidence=1.0, source='manual',
               evidence_json=excluded.evidence_json, method='manual_override',
               version=excluded.version, status='reviewed', manual_override=1,
               override_json=excluded.override_json,
               last_enriched_at=excluded.last_enriched_at,
               last_checked_at=excluded.last_checked_at, updated_at=excluded.updated_at""",
        (key, name, json.dumps(genres), json.dumps(families), json.dumps(moods),
         energy, json.dumps(related), json.dumps({"manual": True}), ENRICH_VERSION,
         json.dumps(override, ensure_ascii=False), now, now, now, now),
    )
    artist = conn.execute(
        "SELECT * FROM artist_enrichment WHERE artist_key=?", (key,)
    ).fetchone()
    apply_artist_to_tracks(conn, artist, source="manual", method="manual_artist", confidence=1.0)
    stat_inc(conn, "artist_overrides")
    return artist_provenance(conn, name)


def clear_artist_override(conn: sqlite3.Connection, name: str) -> dict:
    key = artist_key(name)
    now = _now()
    with tx(conn):
        conn.execute(
            "UPDATE artist_enrichment SET manual_override=0, status='stale', "
            "override_json=NULL, updated_at=? WHERE artist_key=?",
            (now, key),
        )
        rows = conn.execute(
            """SELECT t.id FROM tracks t JOIN track_enrichment te ON te.track_id=t.id
               WHERE t.artist COLLATE NOCASE=? AND te.manual_override=0
                 AND te.method='manual_artist'""",
            (name,),
        ).fetchall()
        for row in rows:
            conn.execute(
                """UPDATE tracks SET genre_family=base_genre_family,
                          genre_family2=base_genre_family2, subgenre=NULL, moods_json='[]',
                          energy=NULL, enrichment_source=NULL, enrichment_confidence=NULL,
                          enrichment_updated_at=NULL WHERE id=?""",
                (row["id"],),
            )
            conn.execute(
                "UPDATE track_enrichment SET status='stale', updated_at=? WHERE track_id=?",
                (now, row["id"]),
            )
    return artist_provenance(conn, name)


# ---------------------------------------------------------------------------
# Provenance / status
# ---------------------------------------------------------------------------


def provenance(conn: sqlite3.Connection, uid: str) -> dict:
    track = _track_row(conn, uid)
    if track is None:
        raise LookupError("track not found")
    te = _track_enrichment(conn, int(track["id"]))
    artist = _artist_row(conn, track["artist"] or "")
    return {
        "track": {
            "uid": track["uid"], "title": track["title"], "artist": track["artist"],
            "album": track["album"], "duration": track["duration"],
            "raw_genre": track["genre"], "explicit_tag": track["explicit_tag"],
            "base_genre_family": track["base_genre_family"],
            "base_genre_family2": track["base_genre_family2"],
            "effective_genre_family": track["genre_family"],
            "effective_genre_family2": track["genre_family2"],
            "subgenre": track["subgenre"],
            "moods": _json(track["moods_json"], []),
            "energy": track["energy"],
            "enrichment_source": track["enrichment_source"],
            "enrichment_confidence": track["enrichment_confidence"],
            "base_safety_status": track["base_safety_status"],
            "safety_status": track["safety_status"],
            "safety_reason": track["safety_reason"],
            "safety_source": track["safety_source"],
            "safety_confidence": track["safety_confidence"],
            "safety_checked_at": track["safety_checked_at"],
        },
        "enrichment": _track_payload(te),
        "artist": _artist_payload(artist) if artist is not None else None,
    }


def artist_provenance(conn: sqlite3.Connection, name: str) -> dict:
    row = _artist_row(conn, name)
    if row is None:
        return {"artist_name": name, "artist_key": artist_key(name), "status": "missing"}
    return _artist_payload(row)


def downgrade_unverified_external_safety(conn: sqlite3.Connection) -> int:
    """Downgrade clean lyrics.ovh fallback results to unknown.

    lyrics.ovh has no recording/version match. It remains useful as a source of
    possible profanity, but clean text from it cannot certify a recording as
    safe under Strict Work-safe. This is an idempotent data correction for
    previously cached safe results.
    """
    rows = conn.execute(
        """SELECT t.id, t.safety_confidence, te.safety_evidence_json
           FROM tracks t LEFT JOIN track_enrichment te ON te.track_id=t.id
           WHERE t.safety_status='safe' AND t.safety_source='lyrics_ovh'
             AND COALESCE(t.safety_source,'') <> 'manual'
             AND (te.manual_override IS NULL OR te.manual_override=0)"""
    ).fetchall()
    if not rows:
        return 0
    now = _now()
    with tx(conn):
        for row in rows:
            evidence = _json(row["safety_evidence_json"], {})
            evidence["downgraded"] = "unverified_source"
            conn.execute(
                """UPDATE tracks SET safety_status='unknown',
                          safety_reason='unverified_source',
                          safety_confidence=?, safety_checked_at=?,
                          safety_version=?
                   WHERE id=?""",
                (min(float(row["safety_confidence"] or 0.55), 0.45), now,
                 SAFETY_VERSION, int(row["id"])),
            )
            conn.execute(
                """UPDATE track_enrichment SET safety_status='unknown',
                          safety_confidence=?, safety_evidence_json=?,
                          safety_checked_at=?, safety_version=?, retry_after=?, updated_at=?
                   WHERE track_id=? AND manual_override=0""",
                (0.45, json.dumps(evidence, ensure_ascii=False), now,
                 SAFETY_VERSION, now, now, int(row["id"])),
            )
        conn.execute("DELETE FROM research_cache WHERE source='lyrics_ovh'")
    return len(rows)


def status(conn: sqlite3.Connection) -> dict:
    def group(table: str, column: str = "status") -> dict:
        return {
            row[column]: int(row["c"])
            for row in conn.execute(
                f"SELECT {column}, count(*) c FROM {table} GROUP BY {column}"
            ).fetchall()
        }
    queue = group("research_queue", "state")
    artist = group("artist_enrichment")
    track = group("track_enrichment")
    safety_sources = {
        (row["safety_source"] or "none"): int(row["c"])
        for row in conn.execute(
            "SELECT safety_source, count(*) c FROM tracks WHERE available=1 GROUP BY safety_source"
        ).fetchall()
    }
    safety_status = {
        (row["safety_status"] or "unknown"): int(row["c"])
        for row in conn.execute(
            "SELECT safety_status, count(*) c FROM tracks WHERE available=1 GROUP BY safety_status"
        ).fetchall()
    }
    hits = stat_get(conn, "cache_hits")
    misses = stat_get(conn, "cache_misses")
    cache_rows = conn.execute("SELECT count(*) FROM research_cache").fetchone()[0]
    return {
        "version": ENRICH_VERSION,
        "safety_version": SAFETY_VERSION,
        "queue": queue,
        "artist_status": artist,
        "track_status": track,
        "safety": {"status": safety_status, "sources": safety_sources},
        "cache": {
            "rows": int(cache_rows), "hits": hits, "misses": misses,
            "hit_rate": round(hits / (hits + misses), 3) if hits + misses else 0.0,
        },
        "stats": {
            key: stat_get(conn, key) for key in (
                "external_requests", "external_errors", "cache_hits", "cache_misses",
                "artists_enriched", "tracks_enriched", "safety_classified",
                "safety_candidates_enqueued", "research_errors", "overrides_cleared",
                "artist_overrides",
            )
        },
        "last_errors": [
            dict(row) for row in conn.execute(
                "SELECT kind, key, state, attempts, last_error, updated_at "
                "FROM research_queue WHERE last_error IS NOT NULL "
                "ORDER BY updated_at DESC LIMIT 8"
            ).fetchall()
        ],
    }


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------


class EnrichmentManager:
    """One bounded background worker. Playback never waits for it."""

    def __init__(self, config):
        self.config = config
        self.gate = Gate(config)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.last_run: str | None = None
        self.last_activity: str | None = None
        self.last_result: str | None = None
        self.last_error: str | None = None
        self.enabled = bool(getattr(config, "enrich_enabled", False))

    def start(self) -> None:
        if not self.enabled:
            return
        conn = connect(self.config.db_path)
        try:
            conn.execute("UPDATE research_queue SET state='queued' WHERE state='running'")
        finally:
            conn.close()
        self._thread = threading.Thread(target=self._run, name="djt-enrichment", daemon=True)
        self._thread.start()
        logger.info("enrichment_worker_started")

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def _run(self) -> None:
        conn = connect(self.config.db_path)
        last_sweep = 0.0
        try:
            while not self._stop.is_set():
                try:
                    if time.monotonic() - last_sweep > 120:
                        if not lyrics.coverage_paused(conn):
                            enqueue_stale(
                                conn, limit=8,
                                queue_max=int(getattr(self.config, "enrich_queue_max", 200)),
                            )
                            lyrics.enqueue_coverage(
                                conn,
                                limit=int(getattr(self.config, "enrich_coverage_batch", 8)),
                                queue_max=int(getattr(self.config, "enrich_queue_max", 200)),
                            )
                        last_sweep = time.monotonic()
                    result = self.process_pending(conn, limit=1)
                    self.last_run = _now()
                    if result is not None:
                        self.last_activity = self.last_run
                        self.last_result = result
                        if result not in {"deferred", "error", "budget"}:
                            self.last_error = None
                    if result is None:
                        time.sleep(4.0)
                    else:
                        time.sleep(0.3)
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    logger.exception("enrichment_worker_error")
                    time.sleep(5.0)
        finally:
            conn.close()
            logger.info("enrichment_worker_stopped")

    def process_pending(self, conn: sqlite3.Connection, limit: int = 1) -> str | None:
        result = None
        for _ in range(max(1, min(10, int(limit)))):
            item = _queue_next(conn)
            if item is None:
                return result
            track_before = None
            if item["kind"] == "track":
                jobs.track_started(conn, item["key"])
                track_before = _track_snapshot(conn, item["key"])
            ctx = ResearchContext(conn=conn, config=self.config, gate=self.gate)
            try:
                force = bool(item["force"])
                if item["kind"] == "artist":
                    name = item["key"]
                    row = conn.execute(
                        "SELECT artist_name FROM artist_enrichment WHERE artist_key=?",
                        (name,),
                    ).fetchone()
                    if row is not None:
                        name = row["artist_name"]
                    result = enrich_artist(conn, name, ctx, force=force)
                else:
                    reason = str(item["reason"] or "")
                    if reason == "lyrics":
                        lyrics.fetch_external(conn, item["key"], ctx, force=force)
                        result = "lyrics_done"
                    elif reason == "lyrics_local":
                        lyrics.import_local(conn, item["key"], force=force)
                        result = "lyrics_done"
                    else:
                        result = enrich_track(conn, item["key"], ctx, force=force)
                if result == "deferred":
                    retry_at = ctx.gate.retry_after_iso("musicbrainz")
                    _queue_retry_until(conn, item, "provider temporarily unavailable", retry_at)
                    self.last_error = "MusicBrainz temporarily unavailable; retry scheduled"
                    if item["kind"] == "track":
                        jobs.track_finished(conn, item["key"], failed=True, error="deferred")
                        _record_track_activity(conn, item["key"], track_before, result, failed=True)
                elif result in {"error", "missing"}:
                    _queue_retry(conn, item, result, minutes=int(getattr(self.config, "enrich_retry_minutes", 60)))
                    if item["kind"] == "track":
                        jobs.track_finished(conn, item["key"], failed=True, error=result)
                        _record_track_activity(conn, item["key"], track_before, result, failed=True)
                else:
                    _queue_done(conn, item["id"])
                    if item["kind"] == "track":
                        jobs.track_finished(conn, item["key"])
                        _record_track_activity(conn, item["key"], track_before, result)
            except ResearchBudgetError as exc:
                _queue_retry(conn, item, str(exc), minutes=60)
                if item["kind"] == "track":
                    jobs.track_finished(conn, item["key"], failed=True, error=str(exc))
                    _record_track_activity(conn, item["key"], track_before, "error", failed=True)
                return "budget"
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("enrichment_item_failed kind=%s key=%s", item["kind"], item["key"])
                _queue_retry(conn, item, str(exc), minutes=int(getattr(self.config, "enrich_retry_minutes", 60)))
                if item["kind"] == "track":
                    jobs.track_finished(conn, item["key"], failed=True, error=str(exc))
                    _record_track_activity(conn, item["key"], track_before, "error", failed=True)
                return "error"
        return result
