"""Persistent lyrics evidence and deterministic Work Safe classification.

Lyrics may come from local files, an explicit administrator edit, or the
existing LRCLIB/lyrics.ovh research path. The original audio files are never
modified. This module only stores text and classification evidence in SQLite.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import mutagen

from .db import now_iso, tx
from .research import MIN_LYRICS_CHARS, ResearchContext, research_lyrics
from .safety import SAFETY_VERSION, classify_track, contains_prohibited
from .scanner import _read_lyrics, _read_text_file, _strip_lrc

logger = logging.getLogger("djt.lyrics")

LYRICS_VERSION = 1
COMPLETE_STATUSES = {"complete", "instrumental"}
MISSING_STATUSES = {"missing", "partial", "ambiguous", "unverified_source", "error"}


def _retry_iso(days: int = 0, hours: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days, hours=hours)).isoformat(
        timespec="seconds"
    )


def _json(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def _track(conn, uid: str):
    return conn.execute(
        """SELECT id, uid, title, artist, album, duration, explicit_tag,
                  path, available
           FROM tracks WHERE uid=?""",
        (uid,),
    ).fetchone()


def _row(conn, track_id: int):
    return conn.execute(
        "SELECT * FROM track_lyrics WHERE track_id=?", (track_id,)
    ).fetchone()


def serialize(row, *, include_text: bool = False) -> dict:
    if row is None:
        return {}
    payload = {
        "track_id": int(row["track_id"]),
        "source": row["source"],
        "source_url": row["source_url"],
        "status": row["status"],
        "match_score": row["match_score"],
        "is_synced": bool(row["is_synced"]),
        "manual_override": bool(row["manual_override"]),
        "lyrics_hash": row["lyrics_hash"],
        "chars": int(row["chars"] or 0),
        "version": int(row["version"] or 0),
        "evidence": _json(row["evidence_json"], {}),
        "safety_status": row["safety_status"],
        "safety_reason": row["safety_reason"],
        "safety_confidence": row["safety_confidence"],
        "safety_source": row["safety_source"],
        "safety_evidence": _json(row["safety_evidence_json"], {}),
        "safety_version": int(row["safety_version"] or 0),
        "safety_checked_at": row["safety_checked_at"],
        "retry_after": row["retry_after"],
        "last_error": row["last_error"],
        "fetched_at": row["fetched_at"],
        "updated_at": row["updated_at"],
        "text_available": bool((row["lyrics_text"] or "").strip()),
    }
    if include_text:
        payload["text"] = row["lyrics_text"] or ""
    return payload


def _computed_safety(track, row) -> dict:
    status = row["status"]
    text = row["lyrics_text"] or ""
    source = row["source"] or "none"
    if status == "instrumental":
        return {
            "status": "safe", "reason": "instrumental", "confidence": 0.90,
            "source": f"lyrics:{source}",
            "evidence": {"instrumental": True, "lyrics_status": status},
        }
    if status in {"missing", "ambiguous", "error"} or not text.strip():
        return {
            "status": "unknown", "reason": status or "no_lyrics",
            "confidence": 0.0, "source": f"lyrics:{source}",
            "evidence": {"lyrics_status": status},
        }
    computed, reason, _available = classify_track(
        track["title"], track["artist"], track["album"], text,
        track["explicit_tag"],
    )
    if computed == "unsafe":
        return {
            "status": "unsafe", "reason": reason, "confidence": 0.9,
            "source": f"lyrics:{source}",
            "evidence": {"lyrics_status": status, "match_score": row["match_score"]},
        }
    if status != "complete":
        return {
            "status": "unknown", "reason": "lyrics_incomplete",
            "confidence": 0.3, "source": f"lyrics:{source}",
            "evidence": {"lyrics_status": status, "chars": len(text)},
        }
    if source == "lyrics_ovh":
        return {
            "status": "unknown", "reason": "unverified_source",
            "confidence": 0.35, "source": f"lyrics:{source}",
            "evidence": {"lyrics_status": status, "match_score": row["match_score"]},
        }
    if computed == "safe":
        return {
            "status": "safe", "reason": reason or "lyrics_clean",
            "confidence": 0.85, "source": f"lyrics:{source}",
            "evidence": {"lyrics_status": status, "match_score": row["match_score"]},
        }
    return {
        "status": "unknown", "reason": reason or "insufficient_evidence",
        "confidence": 0.25, "source": f"lyrics:{source}",
        "evidence": {"lyrics_status": status},
    }


def _is_manual_safety(conn, track_id: int) -> bool:
    track = conn.execute(
        "SELECT safety_source FROM tracks WHERE id=?", (track_id,)
    ).fetchone()
    if track is not None and track["safety_source"] == "manual":
        return True
    te = conn.execute(
        "SELECT manual_override, override_json FROM track_enrichment WHERE track_id=?",
        (track_id,),
    ).fetchone()
    if te is None or not te["manual_override"]:
        return False
    override = _json(te["override_json"], {})
    return bool(override.get("safety_override"))


def _apply_effective(conn, track, result: dict, *, force: bool) -> bool:
    if _is_manual_safety(conn, int(track["id"])):
        return False
    current = conn.execute(
        "SELECT safety_status, safety_source, safety_confidence FROM tracks WHERE id=?",
        (int(track["id"]),),
    ).fetchone()
    if current is None:
        return False
    current_status = current["safety_status"] or "unknown"
    current_conf = float(current["safety_confidence"] or 0.0)
    status = result["status"]
    # Background work must not erase stronger existing safety evidence just
    # because a later lyrics lookup found nothing. An explicit admin recheck
    # uses force=True and may downgrade to Unknown.
    if (
        not force
        and status == "unknown"
        and current_status != "unknown"
        and current_conf > 0
    ):
        return False
    now = now_iso()
    conn.execute(
        """UPDATE tracks SET safety_status=?, safety_reason=?, safety_source=?,
                  safety_confidence=?, safety_checked_at=?, safety_version=?
           WHERE id=?""",
        (status, result["reason"], result["source"],
         round(float(result["confidence"]), 3), now, SAFETY_VERSION,
         int(track["id"])),
    )
    te = conn.execute(
        "SELECT manual_override, override_json FROM track_enrichment WHERE track_id=?",
        (int(track["id"]),),
    ).fetchone()
    if te is not None and not _is_manual_safety(conn, int(track["id"])):
        conn.execute(
            """UPDATE track_enrichment SET safety_status=?, safety_confidence=?,
                      safety_source=?, safety_evidence_json=?, safety_method=?,
                      safety_version=?, safety_checked_at=?, updated_at=?
               WHERE track_id=?""",
            (status, round(float(result["confidence"]), 3), result["source"],
             json.dumps(result.get("evidence") or {}, ensure_ascii=False),
             "lyrics_v1", SAFETY_VERSION, now, now, int(track["id"])),
        )
    return True


def _revalidate_if_active(conn, track_id: int) -> None:
    """Run queue revalidation after the lyrics transaction has committed."""
    active = conn.execute(
        """SELECT 1 FROM queue_items q
           JOIN sessions s ON s.id=q.session_id
           JOIN stations st ON st.id=s.station_id
           WHERE q.track_id=? AND q.status IN ('queued','playing')
             AND st.work_safe='strict' LIMIT 1""",
        (int(track_id),),
    ).fetchone()
    if active is None:
        return
    try:
        from . import stations
        stations.revalidate_work_safe_queues(conn)
    except Exception:
        logger.exception("lyrics_queue_revalidation_failed track=%s", track_id)


def _store(
    conn,
    uid: str,
    *,
    text: str | None,
    source: str,
    status: str,
    match_score: float | None = None,
    synced: bool = False,
    evidence: dict | None = None,
    retry_after: str | None = None,
    last_error: str | None = None,
    manual: bool = False,
    apply_effective: bool = True,
    force: bool = False,
) -> dict:
    track = _track(conn, uid)
    if track is None:
        raise LookupError("track not found")
    text = (text or "").strip()
    if text and len(text) > 100_000:
        text = text[:100_000]
    now = now_iso()
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest() if text else None
    with tx(conn):
        conn.execute(
            """INSERT INTO track_lyrics(
                   track_id, lyrics_text, source, source_url, status, match_score,
                   is_synced, manual_override, lyrics_hash, chars, version,
                   evidence_json, retry_after, last_error, fetched_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(track_id) DO UPDATE SET
                   lyrics_text=excluded.lyrics_text, source=excluded.source,
                   source_url=excluded.source_url, status=excluded.status,
                   match_score=excluded.match_score, is_synced=excluded.is_synced,
                   manual_override=excluded.manual_override,
                   lyrics_hash=excluded.lyrics_hash, chars=excluded.chars,
                   version=excluded.version, evidence_json=excluded.evidence_json,
                   retry_after=excluded.retry_after, last_error=excluded.last_error,
                   fetched_at=excluded.fetched_at, updated_at=excluded.updated_at""",
            (int(track["id"]), text or None, source,
             (evidence or {}).get("url"), status, match_score,
             1 if synced else 0, 1 if manual else 0, digest, len(text),
             LYRICS_VERSION, json.dumps(evidence or {}, ensure_ascii=False),
             retry_after, last_error, now, now),
        )
        row = _row(conn, int(track["id"]))
        result = _computed_safety(track, row)
        conn.execute(
            """UPDATE track_lyrics SET safety_status=?, safety_reason=?,
                      safety_confidence=?, safety_source=?, safety_evidence_json=?,
                      safety_version=?, safety_checked_at=? WHERE track_id=?""",
            (result["status"], result["reason"], result["confidence"],
             result["source"], json.dumps(result.get("evidence") or {}, ensure_ascii=False),
             SAFETY_VERSION, now, int(track["id"])),
        )
        applied = _apply_effective(conn, track, result, force=force) if apply_effective else False
    if applied:
        _revalidate_if_active(conn, int(track["id"]))
    return get(conn, uid)


def get(conn, uid: str, *, include_text: bool = True) -> dict:
    track = _track(conn, uid)
    if track is None:
        raise LookupError("track not found")
    row = _row(conn, int(track["id"]))
    if row is None:
        return {
            "track_id": int(track["id"]), "source": "none", "status": "missing",
            "text_available": False, "text": "" if include_text else None,
            "safety_status": None, "safety_reason": None,
        }
    return serialize(row, include_text=include_text)


def read_local_lyrics(path: str) -> tuple[str | None, str]:
    base = Path(path)
    for suffix in (".lrc", ".LRC", ".txt", ".TXT"):
        sidecar = base.with_suffix(suffix)
        if sidecar.is_file():
            raw = _read_text_file(sidecar)
            if raw and raw.strip():
                text = _strip_lrc(raw) if suffix.lower() == ".lrc" else raw.strip()
                if text:
                    return text[:100_000], "local_sidecar"
    try:
        audio = mutagen.File(path)
    except Exception:
        audio = None
    if audio is not None:
        try:
            text = _read_lyrics(audio, getattr(audio, "tags", None), path)
        except Exception:
            text = None
        if text and text.strip():
            return text.strip()[:100_000], "local_embedded"
    return None, "local"


def import_local(conn, uid: str, *, force: bool = False) -> dict:
    track = _track(conn, uid)
    if track is None:
        raise LookupError("track not found")
    existing = _row(conn, int(track["id"]))
    if existing is not None and existing["manual_override"] and not force:
        return serialize(existing)
    text, source = read_local_lyrics(track["path"])
    if not text:
        return _store(
            conn, uid, text=None, source=source, status="missing",
            retry_after=_retry_iso(days=30), last_error="no_local_lyrics",
            apply_effective=False,
        )
    status = "complete" if len(text) >= MIN_LYRICS_CHARS else "partial"
    retry = None if status == "complete" else _retry_iso(days=30)
    return _store(
        conn, uid, text=text, source=source, status=status,
        retry_after=retry, apply_effective=True, force=force,
    )


def set_manual(
    conn, uid: str, text: str, *, complete: bool = True,
    note: str | None = None,
) -> dict:
    text = (text or "").strip()
    if not text:
        return clear(conn, uid)
    status = "complete" if complete else "partial"
    evidence = {"manual": True, "note": note} if note else {"manual": True}
    return _store(
        conn, uid, text=text, source="manual", status=status,
        evidence=evidence, manual=True, apply_effective=True, force=True,
    )


def clear(conn, uid: str) -> dict:
    track = _track(conn, uid)
    if track is None:
        raise LookupError("track not found")
    with tx(conn):
        conn.execute("DELETE FROM track_lyrics WHERE track_id=?", (int(track["id"]),))
        result = {
            "status": "unknown", "reason": "lyrics_cleared", "confidence": 0.0,
            "source": "lyrics:none", "evidence": {"cleared": True},
        }
        applied = _apply_effective(conn, track, result, force=True)
    if applied:
        _revalidate_if_active(conn, int(track["id"]))
    return get(conn, uid)


def reclassify(conn, uid: str, *, force: bool = True) -> dict:
    track = _track(conn, uid)
    if track is None:
        raise LookupError("track not found")
    row = _row(conn, int(track["id"]))
    if row is None:
        return clear(conn, uid)
    result = _computed_safety(track, row)
    with tx(conn):
        conn.execute(
            """UPDATE track_lyrics SET safety_status=?, safety_reason=?,
                      safety_confidence=?, safety_source=?, safety_evidence_json=?,
                      safety_version=?, safety_checked_at=? WHERE track_id=?""",
            (result["status"], result["reason"], result["confidence"],
             result["source"], json.dumps(result.get("evidence") or {}, ensure_ascii=False),
             SAFETY_VERSION, now_iso(), int(track["id"])),
        )
        applied = _apply_effective(conn, track, result, force=force)
    if applied:
        _revalidate_if_active(conn, int(track["id"]))
    return get(conn, uid)


def store_research_result(
    conn, track_id: int, result: dict, *, apply_effective: bool = False,
) -> dict | None:
    """Store lyrics returned by the existing enrichment research path."""
    track = conn.execute(
        "SELECT id, uid, title, artist, album, duration, explicit_tag, path, available "
        "FROM tracks WHERE id=?",
        (int(track_id),),
    ).fetchone()
    if track is None:
        return None
    existing = _row(conn, int(track["id"]))
    if existing is not None and existing["manual_override"]:
        return serialize(existing, include_text=True)
    if (
        existing is not None
        and existing["status"] in {"complete", "instrumental"}
        and not (result.get("lyrics_text") or result.get("instrumental"))
    ):
        return serialize(existing, include_text=True)
    text = (result.get("lyrics_text") or "").strip()
    source = result.get("source") or "lrclib"
    evidence = result.get("evidence") or {}
    if result.get("instrumental"):
        status, retry = "instrumental", None
    elif not text:
        status = "ambiguous" if result.get("reason") == "ambiguous_match" else "missing"
        retry = _retry_iso(days=7)
    else:
        status = "complete" if len(text) >= MIN_LYRICS_CHARS else "partial"
        retry = None if status == "complete" else _retry_iso(days=7)
    return _store(
        conn, track["uid"], text=text or None, source=source, status=status,
        match_score=evidence.get("match_score"), evidence=evidence,
        retry_after=retry, last_error=result.get("reason"),
        apply_effective=apply_effective,
    )


def fetch_external(
    conn, uid: str, ctx: ResearchContext, *, force: bool = False,
) -> dict:
    track = _track(conn, uid)
    if track is None:
        raise LookupError("track not found")
    existing = _row(conn, int(track["id"]))
    if existing is not None and existing["manual_override"] and not force:
        return serialize(existing, include_text=True)
    if existing is not None and not force and existing["status"] in COMPLETE_STATUSES:
        return serialize(existing, include_text=True)
    if (
        existing is not None and not force and existing["retry_after"]
        and existing["retry_after"] > now_iso()
    ):
        return serialize(existing, include_text=True)
    # Automatic/explicit retrieval checks local files first. Provider lookup is
    # only used when embedded or sidecar lyrics are unavailable.
    if existing is None or existing["status"] in MISSING_STATUSES:
        local_text, local_source = read_local_lyrics(track["path"])
        if local_text:
            local_status = (
                "complete" if len(local_text) >= MIN_LYRICS_CHARS else "partial"
            )
            return _store(
                conn, uid, text=local_text, source=local_source,
                status=local_status,
                retry_after=None if local_status == "complete" else _retry_iso(days=30),
                apply_effective=True, force=force,
            )
    try:
        result = research_lyrics(
            ctx, dict(track), force=True, include_text=True,
        )
    except Exception as exc:
        logger.exception("external_lyrics_failed uid=%s", uid)
        return _store(
            conn, uid, text=None, source="lrclib", status="error",
            retry_after=_retry_iso(hours=int(getattr(ctx.config, "enrich_retry_minutes", 60))),
            last_error=f"{type(exc).__name__}: {exc}", apply_effective=False,
        )
    text = (result.get("lyrics_text") or "").strip()
    source = result.get("source") or "lrclib"
    evidence = result.get("evidence") or {}
    if result.get("instrumental"):
        status, retry = "instrumental", None
    elif result.get("reason") == "ambiguous_match" or not text:
        status = "ambiguous" if result.get("reason") == "ambiguous_match" else "missing"
        retry = _retry_iso(days=7)
    else:
        status = "complete" if len(text) >= MIN_LYRICS_CHARS else "partial"
        retry = None if status == "complete" else _retry_iso(days=7)
    return _store(
        conn, uid, text=text or None, source=source, status=status,
        match_score=evidence.get("match_score"), evidence=evidence,
        retry_after=retry, last_error=result.get("reason"),
        apply_effective=True, force=force,
    )


def status(conn) -> dict:
    rows = conn.execute(
        "SELECT status, count(*) n FROM track_lyrics GROUP BY status"
    ).fetchall()
    by_status = {row["status"]: int(row["n"]) for row in rows}
    by_source = {
        row["source"]: int(row["n"])
        for row in conn.execute(
            "SELECT source, count(*) n FROM track_lyrics GROUP BY source"
        ).fetchall()
    }
    total = int(conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1"
    ).fetchone()[0])
    with_lyrics = int(conn.execute(
        "SELECT count(*) FROM track_lyrics WHERE status IN ('complete','partial','instrumental')"
    ).fetchone()[0])
    complete = int(by_status.get("complete", 0))
    return {
        "total_tracks": total,
        "with_lyrics": with_lyrics,
        "complete": complete,
        "by_status": by_status,
        "by_source": by_source,
        "missing": max(0, total - with_lyrics),
        "coverage": round(with_lyrics / total, 4) if total else 0.0,
        "retry_queue": int(conn.execute(
            "SELECT count(*) FROM track_lyrics WHERE retry_after IS NOT NULL "
            "AND retry_after > ?", (now_iso(),),
        ).fetchone()[0]),
    }


def _missing_query(
    conn, *, artist: str | None = None, album: str | None = None,
    after_id: int = 0, limit: int = 20,
) -> list:
    clauses = [
        "t.available=1",
        "t.id>?",
        "(l.track_id IS NULL OR l.status IN ('missing','partial','ambiguous','unverified_source','error'))",
        "(l.retry_after IS NULL OR l.retry_after<=?)",
    ]
    params: list = [int(after_id), now_iso()]
    if artist:
        clauses.append("t.artist = ? COLLATE NOCASE")
        params.append(artist)
    if album:
        clauses.append("t.album = ? COLLATE NOCASE")
        params.append(album)
    params.append(max(1, min(200, int(limit))))
    return conn.execute(
        """SELECT t.id, t.uid, t.artist, t.album, t.title
           FROM tracks t LEFT JOIN track_lyrics l ON l.track_id=t.id
           WHERE """ + " AND ".join(clauses) + """
           ORDER BY CASE WHEN EXISTS (
               SELECT 1 FROM queue_items q
               JOIN sessions s ON s.id=q.session_id
               WHERE q.track_id=t.id AND q.status IN ('queued','playing')
                 AND s.station_id IS NOT NULL
           ) THEN 0 ELSE 1 END, t.id
           LIMIT ?""",
        params,
    ).fetchall()


def enqueue_missing(
    conn, *, artist: str | None = None, album: str | None = None,
    after_id: int = 0, limit: int = 20, force: bool = False,
    queue_max: int = 200, reason: str = "lyrics",
) -> dict:
    from . import enrichment
    rows = _missing_query(
        conn, artist=artist, album=album, after_id=after_id, limit=limit,
    )
    added = 0
    for row in rows:
        if enrichment.enqueue_track_only(
            conn, row["uid"], priority=85, reason=reason,
            force=force, queue_max=queue_max,
        ):
            added += 1
    return {
        "enqueued": added,
        "next_after_id": int(rows[-1]["id"]) if rows else int(after_id),
        "remaining_scan": len(rows),
    }


def enqueue_coverage(conn, *, limit: int = 8, queue_max: int = 200) -> int:
    """Enqueue a bounded mixed batch for the automatic coverage worker.

    A persisted cursor prevents a batch of already-finished tracks at the front
    of the catalog from blocking every later track. Active-station tracks are
    always eligible regardless of the cursor.
    """
    from . import enrichment
    cursor_row = conn.execute(
        "SELECT value FROM settings WHERE key='enrich_coverage_after_id'"
    ).fetchone()
    after_id = int(cursor_row["value"]) if cursor_row is not None else 0
    limit = max(1, min(100, int(limit)))
    rows = conn.execute(
        """SELECT t.id, t.uid, te.track_id AS enriched_id, l.status AS lyrics_status,
                  CASE WHEN EXISTS (
                      SELECT 1 FROM queue_items q JOIN sessions s ON s.id=q.session_id
                      WHERE q.track_id=t.id AND q.status IN ('queued','playing')
                        AND s.station_id IS NOT NULL
                  ) THEN 0 ELSE 1 END AS active_rank
           FROM tracks t
           LEFT JOIN track_enrichment te ON te.track_id=t.id
           LEFT JOIN track_lyrics l ON l.track_id=t.id
           WHERE t.available=1
             AND (
               te.track_id IS NULL
               OR l.track_id IS NULL
               OR (l.status IN ('missing','partial','ambiguous','unverified_source','error')
                   AND (l.retry_after IS NULL OR l.retry_after<=?))
             )
             AND (
               EXISTS (
                   SELECT 1 FROM queue_items q JOIN sessions s ON s.id=q.session_id
                   WHERE q.track_id=t.id AND q.status IN ('queued','playing')
                     AND s.station_id IS NOT NULL
               )
               OR t.id > ?
             )
           ORDER BY active_rank, t.id
           LIMIT ?""",
        (now_iso(), after_id, limit),
    ).fetchall()
    if not rows and after_id:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('enrich_coverage_after_id', '0') "
            "ON CONFLICT(key) DO UPDATE SET value='0'"
        )
        after_id = 0
    added = 0
    for row in rows:
        if row["enriched_id"] is None:
            added += int(enrichment.enqueue_track(
                conn, row["uid"], priority=70, reason="auto",
                force=True, queue_max=queue_max,
            ))
        else:
            if enrichment.enqueue_track_only(
                conn, row["uid"], priority=70, reason="lyrics",
                force=True, queue_max=queue_max,
            ):
                added += 1
    non_active_ids = [
        int(row["id"]) for row in rows if int(row["active_rank"] or 0) == 1
    ]
    if non_active_ids:
        new_cursor = max(after_id, max(non_active_ids))
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('enrich_coverage_after_id', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(new_cursor),),
        )
    return added


def coverage_paused(conn) -> bool:
    row = conn.execute(
        "SELECT value FROM settings WHERE key='enrich_coverage_paused'"
    ).fetchone()
    return row is None or str(row["value"]) == "1"


def set_coverage_paused(conn, paused: bool) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES('enrich_coverage_paused', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        ("1" if paused else "0",),
    )


def retry_failed(conn) -> int:
    now = now_iso()
    changed = conn.execute(
        """UPDATE research_queue SET state='queued', not_before=NULL,
                  updated_at=?, last_error=NULL
           WHERE state IN ('failed','skipped')""",
        (now,),
    ).rowcount
    conn.execute(
        """UPDATE track_lyrics SET retry_after=NULL, updated_at=?
           WHERE status IN ('missing','partial','ambiguous','unverified_source','error')""",
        (now,),
    )
    return int(changed or 0)
