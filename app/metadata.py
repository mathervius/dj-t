"""Admin metadata control-center queries and bounded actions.

This module intentionally reuses the existing catalog, enrichment queue, manual
override functions, lyrics store, and deterministic safety classifier. It adds
no separate metadata service and never writes to the music files.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone

from . import catalog, enrichment, jobs, lyrics, stations
from .research import stat_get
from .config import Config
from .research import ResearchContext


def _json(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def _lyrics_map(conn, track_ids: list[int]) -> dict[int, dict]:
    if not track_ids:
        return {}
    placeholders = ",".join("?" for _ in track_ids)
    rows = conn.execute(
        f"SELECT * FROM track_lyrics WHERE track_id IN ({placeholders})",
        track_ids,
    ).fetchall()
    return {int(row["track_id"]): lyrics.serialize(row) for row in rows}


def artists(conn, *, q: str | None = None, limit: int = 100, offset: int = 0) -> dict:
    limit = max(1, min(200, int(limit)))
    offset = max(0, int(offset))
    clause = "t.available=1 AND t.artist IS NOT NULL AND trim(t.artist) <> ''"
    params: list = []
    if q:
        clause += " AND t.artist LIKE ? COLLATE NOCASE"
        params.append(f"%{q}%")
    total = conn.execute(
        f"SELECT count(DISTINCT t.artist) FROM tracks t WHERE {clause}", params,
    ).fetchone()[0]
    rows = conn.execute(
        f"""SELECT t.artist AS name, count(*) AS tracks,
                   count(DISTINCT t.album) AS albums, min(t.artwork_id) AS artwork_id,
                   sum(CASE WHEN l.status IN ('complete','instrumental') THEN 1 ELSE 0 END) AS lyrics_ready,
                   sum(CASE WHEN l.track_id IS NULL OR l.status NOT IN ('complete','instrumental') THEN 1 ELSE 0 END) AS lyrics_missing,
                   sum(CASE WHEN te.track_id IS NULL THEN 1 ELSE 0 END) AS unenriched,
                   sum(CASE WHEN COALESCE(t.safety_status,'unknown')='unknown' THEN 1 ELSE 0 END) AS unknown_safety
            FROM tracks t
            LEFT JOIN track_lyrics l ON l.track_id=t.id
            LEFT JOIN track_enrichment te ON te.track_id=t.id
            WHERE {clause}
            GROUP BY t.artist
            ORDER BY t.artist COLLATE NOCASE LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()
    return {"total": int(total), "limit": limit, "offset": offset,
            "items": [dict(row) for row in rows]}


def albums(conn, *, artist: str | None = None, q: str | None = None,
           limit: int = 100, offset: int = 0) -> dict:
    limit = max(1, min(200, int(limit)))
    offset = max(0, int(offset))
    clause = "t.available=1 AND t.album IS NOT NULL AND trim(t.album) <> ''"
    params: list = []
    if artist:
        clause += " AND t.artist = ? COLLATE NOCASE"
        params.append(artist)
    if q:
        clause += " AND t.album LIKE ? COLLATE NOCASE"
        params.append(f"%{q}%")
    total = conn.execute(
        f"SELECT count(*) FROM (SELECT 1 FROM tracks t WHERE {clause} GROUP BY t.artist, t.album)",
        params,
    ).fetchone()[0]
    rows = conn.execute(
        f"""SELECT t.artist, t.album AS name, min(t.year) AS year,
                   count(*) AS tracks, min(t.artwork_id) AS artwork_id,
                   sum(CASE WHEN l.status IN ('complete','instrumental') THEN 1 ELSE 0 END) AS lyrics_ready,
                   sum(CASE WHEN l.track_id IS NULL OR l.status NOT IN ('complete','instrumental') THEN 1 ELSE 0 END) AS lyrics_missing,
                   sum(CASE WHEN te.track_id IS NULL THEN 1 ELSE 0 END) AS unenriched
            FROM tracks t
            LEFT JOIN track_lyrics l ON l.track_id=t.id
            LEFT JOIN track_enrichment te ON te.track_id=t.id
            WHERE {clause}
            GROUP BY t.artist, t.album
            ORDER BY t.artist COLLATE NOCASE, t.album COLLATE NOCASE
            LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()
    return {"total": int(total), "limit": limit, "offset": offset,
            "items": [dict(row) for row in rows]}


def tracks(conn, *, artist: str | None = None, album: str | None = None,
           q: str | None = None, limit: int = 100, offset: int = 0,
           sort: str = "artist") -> dict:
    result = catalog.search_tracks(
        conn, q=q, artist=artist, album=album, limit=limit, offset=offset, sort=sort,
    )
    ids = []
    for item in result.get("items", []):
        row = conn.execute("SELECT id FROM tracks WHERE uid=?", (item["uid"],)).fetchone()
        if row is not None:
            ids.append(int(row["id"]))
    lyric_map = _lyrics_map(conn, ids)
    for item in result.get("items", []):
        row = conn.execute("SELECT id FROM tracks WHERE uid=?", (item["uid"],)).fetchone()
        item["lyrics"] = lyric_map.get(int(row["id"])) if row is not None else {}
    return result


def track_detail(conn, uid: str) -> dict:
    provenance = enrichment.provenance(conn, uid)
    item = provenance["track"]
    raw = conn.execute(
        """SELECT title, artist, album, album_artist, year, genre
           FROM tracks WHERE uid=?""",
        (uid,),
    ).fetchone()
    lyric_row = lyrics.get(conn, uid, include_text=True)
    original = dict(raw) if raw is not None else {}
    missing = [
        field for field in ("year", "genre", "artist", "album")
        if original.get(field) in (None, "")
    ]
    return {
        **provenance,
        "original": original,
        "lyrics": lyric_row,
        "missing": missing,
        "effective": {
            "genre_family": item.get("effective_genre_family"),
            "genre_family2": item.get("effective_genre_family2"),
            "subgenre": item.get("subgenre"),
            "moods": item.get("moods"),
            "energy": item.get("energy"),
            "safety_status": item.get("safety_status"),
            "safety_reason": item.get("safety_reason"),
        },
    }


def artist_detail(conn, name: str) -> dict:
    result = enrichment.artist_provenance(conn, name)
    row = conn.execute(
        """SELECT count(*) tracks, count(DISTINCT album) albums,
                  sum(CASE WHEN l.status IN ('complete','instrumental') THEN 1 ELSE 0 END) lyrics_ready,
                  sum(CASE WHEN l.track_id IS NULL OR l.status NOT IN ('complete','instrumental') THEN 1 ELSE 0 END) lyrics_missing
           FROM tracks t LEFT JOIN track_lyrics l ON l.track_id=t.id
           WHERE t.available=1 AND t.artist=? COLLATE NOCASE""",
        (name,),
    ).fetchone()
    result["catalog"] = dict(row) if row else {}
    return result


def save_track_metadata(conn, uid: str, data: dict) -> dict:
    result = enrichment.set_track_override(conn, uid, data)
    if "safety_status" in data and data.get("safety_status") is not None:
        _revalidate_track(conn, uid)
    return result


def clear_track_metadata(conn, uid: str) -> dict:
    result = enrichment.clear_track_override(conn, uid)
    try:
        lyrics.reclassify(conn, uid, force=True)
    except Exception:
        pass
    _revalidate_track(conn, uid)
    return result


def set_safety_override(conn, uid: str, status: str | None) -> dict:
    if status is None:
        result = enrichment.clear_track_safety_override(conn, uid)
        lyrics.reclassify(conn, uid, force=True)
    else:
        result = enrichment.set_track_override(conn, uid, {"safety_status": status})
    _revalidate_track(conn, uid)
    return result


def save_artist_metadata(conn, name: str, data: dict) -> dict:
    return enrichment.set_artist_override(conn, name, data)


def clear_artist_metadata(conn, name: str) -> dict:
    return enrichment.clear_artist_override(conn, name)


def save_lyrics(conn, uid: str, text: str, *, complete: bool = True,
                note: str | None = None) -> dict:
    return lyrics.set_manual(conn, uid, text, complete=complete, note=note)


def clear_lyrics(conn, uid: str) -> dict:
    return lyrics.clear(conn, uid)


def import_local_lyrics(conn, uid: str, *, force: bool = False) -> dict:
    return lyrics.import_local(conn, uid, force=force)


def fetch_lyrics(conn, uid: str, cfg: Config, gate, *, force: bool = False) -> dict:
    ctx = ResearchContext(conn=conn, config=cfg, gate=gate)
    return lyrics.fetch_external(conn, uid, ctx, force=force)


def reclassify(conn, uid: str) -> dict:
    return lyrics.reclassify(conn, uid, force=True)


def _revalidate_track(conn, uid: str) -> None:
    row = conn.execute("SELECT id FROM tracks WHERE uid=?", (uid,)).fetchone()
    if row is None:
        return
    active = conn.execute(
        """SELECT 1 FROM queue_items q
           JOIN sessions s ON s.id=q.session_id
           JOIN stations st ON st.id=s.station_id
           WHERE q.track_id=? AND q.status IN ('queued','playing')
             AND st.work_safe='strict' LIMIT 1""",
        (int(row["id"]),),
    ).fetchone()
    if active is not None:
        stations.revalidate_work_safe_queues(conn)


def status(conn) -> dict:
    total = int(conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1"
    ).fetchone()[0])
    enriched = int(conn.execute(
        "SELECT count(*) FROM track_enrichment WHERE status IN ('enriched','reviewed')"
    ).fetchone()[0])
    lyrics_status = lyrics.status(conn)
    enrichment_status = enrichment.status(conn)
    safe = int(conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1 AND safety_status='safe'"
    ).fetchone()[0])
    unsafe = int(conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1 AND safety_status='unsafe'"
    ).fetchone()[0])
    unknown = max(0, total - safe - unsafe)
    return {
        "tracks": total,
        "metadata_enriched": enriched,
        "metadata_coverage": round(enriched / total, 4) if total else 0.0,
        "lyrics": lyrics_status,
        "safety": {"safe": safe, "unsafe": unsafe, "unknown": unknown},
        "coverage_paused": lyrics.coverage_paused(conn),
        "coverage_batch": enrichment_status,
    }


def _coverage(conn) -> dict:
    total = int(conn.execute(
        "SELECT count(*) FROM tracks WHERE available=1"
    ).fetchone()[0])
    enriched = int(conn.execute(
        "SELECT count(*) FROM track_enrichment WHERE status IN ('enriched','reviewed')"
    ).fetchone()[0])
    lyrics_counts = {
        row["status"]: int(row["n"])
        for row in conn.execute(
            "SELECT status, count(*) n FROM track_lyrics GROUP BY status"
        ).fetchall()
    }
    safety = {
        row["status"]: int(row["n"])
        for row in conn.execute(
            "SELECT COALESCE(safety_status,'unknown') status, count(*) n "
            "FROM tracks WHERE available=1 GROUP BY COALESCE(safety_status,'unknown')"
        ).fetchall()
    }
    with_lyrics = sum(
        lyrics_counts.get(key, 0)
        for key in ("complete", "partial", "instrumental")
    )
    return {
        "tracks": total,
        "metadata_enriched": enriched,
        "metadata_coverage": round(enriched / total, 4) if total else 0.0,
        "lyrics": {
            "total_tracks": total,
            "with_lyrics": with_lyrics,
            "complete": lyrics_counts.get("complete", 0),
            "missing": max(0, total - with_lyrics),
            "by_status": lyrics_counts,
            "coverage": round(with_lyrics / total, 4) if total else 0.0,
        },
        "safety": {
            "safe": safety.get("safe", 0),
            "unsafe": safety.get("unsafe", 0),
            "unknown": safety.get("unknown", 0),
        },
    }


def _daily_stats(conn) -> dict:
    today = datetime.now(timezone.utc).date().isoformat()
    return {
        "tracks_processed": int(conn.execute(
            "SELECT count(*) FROM research_queue WHERE kind='track' "
            "AND state='done' AND updated_at>=?", (today,),
        ).fetchone()[0]),
        "lyrics_found": int(conn.execute(
            "SELECT count(*) FROM track_lyrics WHERE updated_at>=? "
            "AND status IN ('complete','partial','instrumental')", (today,),
        ).fetchone()[0]),
        "metadata_updated": int(conn.execute(
            "SELECT count(*) FROM track_enrichment WHERE updated_at>=?", (today,),
        ).fetchone()[0]),
        "failures": int(conn.execute(
            "SELECT count(*) FROM research_queue WHERE kind='track' "
            "AND last_error IS NOT NULL AND updated_at>=?", (today,),
        ).fetchone()[0]),
    }


def _recent(value: str | None, seconds: int = 120) -> bool:
    if not value:
        return False
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - stamp).total_seconds() <= seconds
    except (TypeError, ValueError):
        return False


def _recent_activity(conn, limit: int = 12) -> list[dict]:
    rows = conn.execute(
        """SELECT q.updated_at, q.state, q.reason, q.last_error,
                  t.artist, t.album, t.title,
                  l.status AS lyrics_status, l.source AS lyrics_source,
                  te.status AS enrichment_status
           FROM research_queue q
           LEFT JOIN tracks t ON t.uid=q.key AND q.kind='track'
           LEFT JOIN track_lyrics l ON l.track_id=t.id
           LEFT JOIN track_enrichment te ON te.track_id=t.id
           WHERE q.kind='track'
           ORDER BY q.updated_at DESC LIMIT ?""",
        (max(1, min(30, int(limit))),),
    ).fetchall()
    out = []
    for row in rows:
        if row["state"] in {"failed", "skipped"} and row["last_error"]:
            result = "failed"
            detail = row["last_error"]
        elif row["lyrics_status"] in {"complete", "partial", "instrumental"}:
            result = "lyrics found"
            detail = row["lyrics_status"]
        elif row["enrichment_status"] in {"enriched", "reviewed"}:
            result = "metadata enriched"
            detail = row["enrichment_status"]
        elif row["state"] == "done":
            result = "processed"
            detail = row["reason"] or "done"
        elif row["state"] == "running":
            result = "processing"
            detail = row["reason"] or "running"
        else:
            result = row["state"] or "queued"
            detail = row["last_error"] or row["reason"] or ""
        out.append({
            "at": row["updated_at"],
            "result": result,
            "detail": detail,
            "artist": row["artist"],
            "album": row["album"],
            "title": row["title"],
        })
    return out


def _current_worker(conn):
    row = conn.execute(
        "SELECT * FROM research_queue WHERE state='running' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    if row["kind"] == "track":
        track = conn.execute(
            "SELECT artist, album, title FROM tracks WHERE uid=?", (row["key"],)
        ).fetchone()
        return {
            "kind": "track",
            "artist": track["artist"] if track else None,
            "album": track["album"] if track else None,
            "title": track["title"] if track else row["key"],
            "reason": row["reason"],
        }
    return {
        "kind": "artist",
        "artist": row["key"],
        "album": None,
        "title": None,
        "reason": row["reason"],
    }


def dashboard(conn, cfg, manager, cache: dict | None = None) -> dict:
    now = time.monotonic()
    coverage = None
    today = None
    if cache is not None and cache.get("coverage") and now - cache.get("at", 0) < 30:
        coverage = cache["coverage"]
        today = cache.get("today")
    else:
        coverage = _coverage(conn)
        today = _daily_stats(conn)
        if cache is not None:
            cache["coverage"] = coverage
            cache["today"] = today
            cache["at"] = now
    if today is None:
        today = _daily_stats(conn)

    queue = {
        row["state"]: int(row["n"])
        for row in conn.execute(
            "SELECT state, count(*) n FROM research_queue GROUP BY state"
        ).fetchall()
    }
    used = int(stat_get(conn, f"requests:{datetime.now(timezone.utc).date().isoformat()}") or 0)
    limit = int(getattr(cfg, "enrich_daily_requests", 1000))
    current = _current_worker(conn)
    paused = lyrics.coverage_paused(conn)
    last_activity = manager.last_activity if manager is not None else None
    recent_track = conn.execute(
        "SELECT max(updated_at) AS at FROM research_queue"
    ).fetchone()
    if recent_track and recent_track["at"]:
        last_activity = max(filter(None, [last_activity, recent_track["at"]]))
    last_error = manager.last_error if manager is not None else None
    last_result = manager.last_result if manager is not None else None
    gate_snapshot = manager.gate.snapshot() if manager is not None else {"backoff": {}}
    provider_wait = gate_snapshot.get("backoff", {}).get("musicbrainz")
    next_retry = conn.execute(
        "SELECT min(not_before) AS at FROM research_queue "
        "WHERE state='queued' AND not_before IS NOT NULL AND not_before>? "
        "AND (last_error LIKE '%provider%' OR last_error LIKE '%musicbrainz%')",
        (datetime.now(timezone.utc).isoformat(timespec="seconds"),),
    ).fetchone()
    next_retry_at = next_retry["at"] if next_retry else None
    if paused:
        state = "paused"
    elif used >= limit or last_result == "budget" or provider_wait or next_retry_at:
        state = "waiting_for_rate_limit"
    elif last_error and current is None:
        state = "error"
    elif current is not None or _recent(last_activity, 120):
        state = "running"
    else:
        state = "idle"

    open_jobs = jobs.list_jobs(conn, limit=6)
    return {
        "worker": {
            "state": state,
            "enabled": bool(getattr(manager, "enabled", False)),
            "online": bool(getattr(cfg, "enrich_online", False)),
            "thread_alive": bool(manager is not None and manager._thread is not None
                                 and manager._thread.is_alive()),
            "current": current,
            "last_activity": last_activity,
            "last_run": getattr(manager, "last_run", None),
            "last_result": last_result,
            "last_error": last_error,
            "provider_wait": provider_wait,
            "next_retry_at": next_retry_at,
        },
        "today": today,
        "coverage": coverage,
        "api": {"used": used, "limit": limit, "remaining": max(0, limit - used)},
        "queue": queue,
        "manual_jobs": open_jobs,
        "recent": _recent_activity(conn),
    }


def batch(conn, *, scope: str, mode: str = "metadata",
          artist: str | None = None, album: str | None = None,
          after_id: int = 0, limit: int = 20, force: bool = False,
          queue_max: int = 200) -> dict:
    """Queue a bounded, resumable admin batch with persisted job feedback."""
    limit = max(1, min(100, int(limit)))
    scope = scope if scope in {"artist", "album", "library", "track"} else "library"
    mode = mode if mode in {"metadata", "lyrics", "local_lyrics"} else "metadata"
    existing = jobs.find_open(
        conn, mode=mode, scope=scope, artist=artist, album=album,
        track_uid=album if scope == "track" else None,
    )
    if existing is not None:
        return {
            "enqueued": 0, "deduplicated": True,
            "job": jobs.serialize(conn, int(existing["id"])),
            "next_after_id": int(after_id), "artist": artist,
            "album": album, "mode": mode, "scope": scope,
        }

    rows = jobs.track_rows_for_scope(
        conn, scope=scope, artist=artist, album=album,
        after_id=int(after_id), limit=limit,
    )
    row_dicts: list[dict] = []
    for row in rows:
        item = dict(row)
        if mode in {"lyrics", "local_lyrics"}:
            complete = item.get("lyrics_status") in {"complete", "instrumental"}
            item["state"] = "skipped" if complete else "queued"
        else:
            item["state"] = "skipped" if item.get("enriched") else "queued"
        row_dicts.append(item)
    job_id = jobs.create_job(
        conn, mode=mode, scope=scope, artist=artist, album=album,
        track_uid=album if scope == "track" else None,
        rows=row_dicts, reason="manual",
    )
    if scope in {"artist", "album"} and artist and scope == "artist":
        enrichment.enqueue(
            conn, "artist", enrichment.artist_key(artist),
            priority=95, reason="admin_artist", force=force, queue_max=queue_max,
        )
    added = 0
    for row in row_dicts:
        if row["state"] != "queued":
            continue
        if mode in {"lyrics", "local_lyrics"}:
            queued = enrichment.enqueue_track_only(
                conn, row["uid"], priority=95,
                reason="lyrics_local" if mode == "local_lyrics" else "lyrics",
                force=True, queue_max=queue_max,
            )
        else:
            queued = enrichment.enqueue_track_only(
                conn, row["uid"], priority=95, reason="manual",
                force=True, queue_max=queue_max,
            )
        if queued:
            added += 1
    next_after = int(row_dicts[-1]["track_id"]) if row_dicts else int(after_id)
    if rows:
        jobs.refresh(conn, job_id)
    return {
        "enqueued": added,
        "next_after_id": next_after,
        "artist": artist, "album": album, "mode": mode, "scope": scope,
        "job": jobs.serialize(conn, job_id),
    }


def enqueue_track_job(conn, uid: str, *, queue_max: int = 200) -> dict:
    existing = jobs.find_open(
        conn, mode="metadata", scope="track", track_uid=uid,
    )
    if existing is not None:
        return {"deduplicated": True, "job": jobs.serialize(conn, int(existing["id"]))}
    row = conn.execute(
        """SELECT t.id AS track_id, t.uid, l.status AS lyrics_status,
                  CASE WHEN (t.enrichment_source IS NOT NULL
                             OR te.status IN ('enriched','reviewed')) THEN 1 ELSE 0 END AS enriched
           FROM tracks t
           LEFT JOIN track_lyrics l ON l.track_id=t.id
           LEFT JOIN track_enrichment te ON te.track_id=t.id
           WHERE t.uid=?""",
        (uid,),
    ).fetchone()
    if row is None:
        raise LookupError("track not found")
    job_id = jobs.create_job(
        conn, mode="metadata", scope="track", track_uid=uid,
        rows=[{**dict(row), "state": "skipped" if row["enriched"] else "queued"}],
        reason="manual",
    )
    queued = enrichment.enqueue_track_only(
        conn, uid, priority=100, reason="manual", force=True,
        queue_max=queue_max,
    )
    jobs.refresh(conn, job_id)
    return {"queued": bool(queued), "job": jobs.serialize(conn, job_id)}


def pause_coverage(conn) -> None:
    lyrics.set_coverage_paused(conn, True)


def resume_coverage(conn) -> None:
    lyrics.set_coverage_paused(conn, False)


def retry_failed(conn) -> dict:
    return {
        "queue_reset": lyrics.retry_failed(conn),
        "coverage_paused": lyrics.coverage_paused(conn),
    }
