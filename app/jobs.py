"""Persisted manual metadata/enrichment jobs for the admin control center.

Automatic coverage is intentionally not represented here. These rows exist only
for administrator-requested album/artist/library/track work so the UI can show
accepted, queued, processing, completed, partial, or failed status with progress.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from .db import now_iso

STATUSES = ("queued", "processing", "completed", "partially_completed", "failed")


def _now() -> str:
    return now_iso()


def _json(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def find_open(conn, *, mode: str, scope: str, artist: str | None = None,
              album: str | None = None, track_uid: str | None = None):
    clauses = ["mode=?", "scope=?", "status IN ('queued','processing')"]
    params: list = [mode, scope]
    if artist is not None:
        clauses.append("COALESCE(artist,'')=?")
        params.append(artist)
    if album is not None:
        clauses.append("COALESCE(album,'')=?")
        params.append(album)
    if track_uid is not None:
        clauses.append("COALESCE(track_uid,'')=?")
        params.append(track_uid)
    return conn.execute(
        "SELECT * FROM metadata_jobs WHERE " + " AND ".join(clauses) +
        " ORDER BY id DESC LIMIT 1",
        params,
    ).fetchone()


def create_job(conn, *, mode: str, scope: str, artist: str | None = None,
               album: str | None = None, track_uid: str | None = None,
               rows: list[dict], reason: str = "manual") -> int:
    now = _now()
    cur = conn.execute(
        """INSERT INTO metadata_jobs(
               mode, scope, artist, album, track_uid, status, reason,
               requested_tracks, created_at, updated_at, details_json)
           VALUES(?,?,?,?,?, 'queued', ?, ?, ?, ?, '{}')""",
        (mode, scope, artist, album, track_uid, reason, len(rows), now, now),
    )
    job_id = int(cur.lastrowid)
    for row in rows:
        conn.execute(
            """INSERT INTO metadata_job_tracks(
                   job_id, track_id, uid, initial_lyrics_status,
                   initial_enriched, state, updated_at)
               VALUES(?,?,?,?,?,?,?)""",
            (job_id, int(row["track_id"]), row["uid"],
             row.get("lyrics_status"), 1 if row.get("enriched") else 0,
             row.get("state", "queued"), now),
        )
    refresh(conn, job_id)
    return job_id


def mark_items_skipped(conn, job_id: int, uids: list[str], reason: str = "already complete") -> None:
    for uid in uids:
        conn.execute(
            """UPDATE metadata_job_tracks SET state='skipped', error=?, updated_at=?
               WHERE job_id=? AND uid=? AND state='queued'""",
            (reason[:300], _now(), job_id, uid),
        )
    refresh(conn, job_id)


def mark_items_failed(conn, job_id: int, uids: list[str], error: str) -> None:
    for uid in uids:
        conn.execute(
            """UPDATE metadata_job_tracks SET state='failed', error=?, updated_at=?
               WHERE job_id=? AND uid=? AND state='queued'""",
            (error[:300], _now(), job_id, uid),
        )
    refresh(conn, job_id)


def track_started(conn, uid: str) -> None:
    rows = conn.execute(
        "SELECT DISTINCT job_id FROM metadata_job_tracks "
        "WHERE uid=? AND state='queued'",
        (uid,),
    ).fetchall()
    for row in rows:
        conn.execute(
            """UPDATE metadata_job_tracks SET state='processing', updated_at=?
               WHERE job_id=? AND uid=? AND state='queued'""",
            (_now(), int(row["job_id"]), uid),
        )
        refresh(conn, int(row["job_id"]))


def track_finished(conn, uid: str, *, failed: bool = False,
                   error: str | None = None) -> None:
    rows = conn.execute(
        "SELECT DISTINCT job_id FROM metadata_job_tracks "
        "WHERE uid=? AND state IN ('queued','processing')",
        (uid,),
    ).fetchall()
    for row in rows:
        conn.execute(
            """UPDATE metadata_job_tracks SET state=?, error=?, updated_at=?
               WHERE job_id=? AND uid=? AND state IN ('queued','processing')""",
            ("failed" if failed else "completed", (error or "")[:300] or None,
             _now(), int(row["job_id"]), uid),
        )
        refresh(conn, int(row["job_id"]))


def track_rows_for_scope(conn, *, scope: str, artist: str | None = None,
                         album: str | None = None, after_id: int = 0,
                         limit: int = 50) -> list[sqlite3.Row]:
    clauses = ["t.available=1"]
    params: list = []
    if scope == "artist" and artist:
        clauses.append("t.artist = ? COLLATE NOCASE")
        params.append(artist)
    elif scope == "album" and artist and album:
        clauses.append("t.artist = ? COLLATE NOCASE")
        params.append(artist)
        clauses.append("t.album = ? COLLATE NOCASE")
        params.append(album)
    elif scope == "track" and album:
        clauses.append("t.uid = ?")
        params.append(album)
    else:
        clauses.append("t.id > ?")
        params.append(int(after_id))
    params.append(max(1, min(100, int(limit))))
    return conn.execute(
        """SELECT t.id AS track_id, t.uid, t.artist, t.album,
                  l.status AS lyrics_status,
                  CASE WHEN (t.enrichment_source IS NOT NULL
                             OR te.status IN ('enriched','reviewed')) THEN 1 ELSE 0 END AS enriched
           FROM tracks t
           LEFT JOIN track_lyrics l ON l.track_id=t.id
           LEFT JOIN track_enrichment te ON te.track_id=t.id
           WHERE """ + " AND ".join(clauses) + """
           ORDER BY t.id LIMIT ?""",
        params,
    ).fetchall()


def refresh(conn, job_id: int) -> dict | None:
    job = conn.execute("SELECT * FROM metadata_jobs WHERE id=?", (job_id,)).fetchone()
    if job is None:
        return None
    items = conn.execute(
        """SELECT mit.state, mit.track_id, t.enrichment_source,
                  l.status AS lyrics_status
           FROM metadata_job_tracks mit
           JOIN tracks t ON t.id=mit.track_id
           LEFT JOIN track_lyrics l ON l.track_id=mit.track_id
           LEFT JOIN track_enrichment te ON te.track_id=mit.track_id
           WHERE mit.job_id=?""",
        (job_id,),
    ).fetchall()
    total = len(items)
    states = [row["state"] for row in items]
    completed = states.count("completed")
    skipped = states.count("skipped")
    failed = states.count("failed")
    processing = states.count("processing")
    queued = states.count("queued")
    processed = completed + skipped + failed
    lyrics_found = sum(
        1 for row in items
        if (row["lyrics_status"] or "") in {"complete", "partial", "instrumental"}
    )
    missing_lyrics = sum(
        1 for row in items
        if (row["lyrics_status"] or "") not in {"complete", "instrumental"}
    )
    metadata_updated = sum(
        1 for row in items
        if row["enrichment_source"] not in (None, "")
    )
    missing_metadata = total - metadata_updated

    if processing or (queued and processed):
        status = "processing"
    elif queued:
        status = "queued"
    elif failed and completed == 0 and skipped == 0:
        status = "failed"
    elif failed or missing_lyrics or missing_metadata:
        status = "partially_completed"
    else:
        status = "completed"
    if job["status"] in {"completed", "partially_completed", "failed"} and status in {
        "queued", "processing",
    }:
        # Never move a terminal job backward if an old queue item is observed.
        status = job["status"]
    message = {
        "queued": f"Queued {total - skipped} track(s) for enrichment.",
        "processing": f"Processing {processed} of {total} track(s).",
        "completed": f"Completed: {total} track(s) processed.",
        "partially_completed": (
            f"Completed with gaps: {processed} of {total} processed, "
            f"{missing_lyrics} track(s) still missing/ambiguous lyrics, "
            f"{missing_metadata} still missing metadata, {failed} failed."
        ),
        "failed": f"Failed: {failed} of {total} track(s) failed.",
    }[status]
    if status in {"completed", "partially_completed", "failed"} and skipped:
        message += f" {skipped} already complete and skipped."
    now = _now()
    conn.execute(
        """UPDATE metadata_jobs SET status=?, processed_tracks=?,
                  lyrics_found=?, metadata_updated=?, skipped_tracks=?,
                  failed_tracks=?, updated_at=?,
                  finished_at=CASE WHEN ? IN ('completed','partially_completed','failed')
                                   THEN COALESCE(finished_at, ?) ELSE NULL END,
                  details_json=?
           WHERE id=?""",
        (status, processed, lyrics_found, metadata_updated, skipped, failed,
         now, status, now,
         json.dumps({
             "message": message,
             "missing_lyrics": missing_lyrics,
             "missing_metadata": missing_metadata,
             "total": total,
         }, ensure_ascii=False),
         job_id),
    )
    return conn.execute("SELECT * FROM metadata_jobs WHERE id=?", (job_id,)).fetchone()


def serialize(conn, job_id: int) -> dict:
    refresh(conn, job_id)
    job = conn.execute("SELECT * FROM metadata_jobs WHERE id=?", (job_id,)).fetchone()
    if job is None:
        return {}
    items = conn.execute(
        """SELECT track_id, uid, state, error, updated_at
           FROM metadata_job_tracks WHERE job_id=? ORDER BY track_id""",
        (job_id,),
    ).fetchall()
    payload = {
        "id": int(job["id"]),
        "mode": job["mode"],
        "scope": job["scope"],
        "artist": job["artist"],
        "album": job["album"],
        "track_uid": job["track_uid"],
        "status": job["status"],
        "reason": job["reason"],
        "requested_tracks": int(job["requested_tracks"] or 0),
        "processed_tracks": int(job["processed_tracks"] or 0),
        "lyrics_found": int(job["lyrics_found"] or 0),
        "metadata_updated": int(job["metadata_updated"] or 0),
        "skipped_tracks": int(job["skipped_tracks"] or 0),
        "failed_tracks": int(job["failed_tracks"] or 0),
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "finished_at": job["finished_at"],
        "message": _json(job["details_json"], {}).get("message", ""),
        "details": _json(job["details_json"], {}),
        "items": [
            {
                "track_id": int(row["track_id"]),
                "uid": row["uid"],
                "state": row["state"],
                "error": row["error"],
                "updated_at": row["updated_at"],
            }
            for row in items
        ],
    }
    return payload


def list_jobs(conn, *, scope: str | None = None, artist: str | None = None,
              album: str | None = None, limit: int = 20) -> list[dict]:
    clauses = ["1=1"]
    params: list = []
    if scope:
        clauses.append("scope=?")
        params.append(scope)
    if artist is not None:
        clauses.append("COALESCE(artist,'')=?")
        params.append(artist)
    if album is not None:
        clauses.append("COALESCE(album,'')=?")
        params.append(album)
    params.append(max(1, min(100, int(limit))))
    rows = conn.execute(
        "SELECT id FROM metadata_jobs WHERE " + " AND ".join(clauses) +
        " ORDER BY id DESC LIMIT ?",
        params,
    ).fetchall()
    return [serialize(conn, int(row["id"])) for row in rows]
