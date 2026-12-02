"""Server-owned queue and session state.

The client never advances a track. The playout engine claims items, and every
state change is written to SQLite so a restart can recover the queue.
"""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3

from .catalog import track_payload
from .db import now_iso, tx

MAX_FILL = 8
logger = logging.getLogger("djt.sessions")


def create_session(conn: sqlite3.Connection, name: str | None = None,
                   user_id: int | None = None) -> dict:
    token = secrets.token_urlsafe(32)
    now = now_iso()
    cur = conn.execute(
        "INSERT INTO sessions(token, name, user_id, state, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?)",
        (token, name, int(user_id) if user_id is not None else None, "idle", now, now),
    )
    return {"id": int(cur.lastrowid), "token": token, "name": name, "state": "idle"}


def session_row(conn, session_id: int):
    return conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()


def session_brief(row) -> dict:
    if row is None:
        return {}
    result = {
        "id": int(row["id"]),
        "token": row["token"],
        "name": row["name"],
        "state": row["state"],
    }
    return result


def reusable_session(conn, name: str | None, user_id: int | None = None):
    """Return the most recent session with the same stable client name.

    Authenticated clients only reclaim their own sessions. The unowned clause
    is migration compatibility for sessions created before ownership existed;
    the caller adopts such a session on first access.
    """
    if not name:
        return None
    if user_id is None:
        return conn.execute(
            "SELECT * FROM sessions WHERE name=? "
            "ORDER BY updated_at DESC, id DESC LIMIT 1",
            (name,),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM sessions WHERE name=? AND (user_id=? OR user_id IS NULL) "
        "ORDER BY updated_at DESC, id DESC LIMIT 1",
        (name, int(user_id)),
    ).fetchone()


def legacy_name_matches_user(name: str | None, username: str) -> bool:
    raw = str(name or "").strip()
    user = str(username or "").strip().casefold()
    if not raw or not user:
        return False
    if raw.casefold() == user:
        return True
    if raw.startswith("DJ-T iOS"):
        parts = [part.strip() for part in raw.split(" · ")]
        if len(parts) >= 2 and parts[1].casefold() == user:
            return True
    return False


def adopt_legacy_session(conn, session_id: int, user_id: int) -> bool:
    """Assign an unowned pre-upgrade session to the first authenticated client."""
    with tx(conn):
        cur = conn.execute(
            "UPDATE sessions SET user_id=?, updated_at=? "
            "WHERE id=? AND user_id IS NULL",
            (int(user_id), now_iso(), int(session_id)),
        )
    return bool(cur.rowcount)


def reclaim_stale_sessions(conn, *, minutes: int = 30) -> list[int]:
    """Stop abandoned playback sessions so they stop consuming stream slots.

    Paused and playing sessions with no progress/state activity for the
    configured window are considered abandoned. Their queue/history rows stay
    in place for diagnostics and possible resume, but the session becomes idle.
    """
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max(1, int(minutes)))).isoformat()
    rows = conn.execute(
        "SELECT id, updated_at FROM sessions WHERE state IN ('playing','paused') "
        "AND updated_at < ? ORDER BY id", (cutoff,)
    ).fetchall()
    reclaimed = []
    for row in rows:
        sid = int(row["id"])
        previous_activity = row["updated_at"]
        stop_session(conn, sid)
        # Reclaiming must not make an abandoned session look freshly active in
        # the admin view. The cleanup is a server action, not client activity.
        with tx(conn):
            conn.execute(
                "UPDATE sessions SET updated_at=? WHERE id=?",
                (previous_activity, sid),
            )
        reclaimed.append(sid)
    return reclaimed


def session_by_token(conn, token: str):
    return conn.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()


def _item_with_track(conn, item_id: int):
    return conn.execute(
        """SELECT qi.id AS item_id, qi.status, qi.position, qi.station_id,
                  qi.kind AS item_kind, qi.segment_id AS queue_segment_id,
                  qi.started_at AS started_at, t.*,
                  cs.text AS commentary_text,
                  cs.kind AS commentary_kind,
                  cs.source_json AS commentary_source,
                  cs.audio_path AS commentary_audio_path,
                  cs.duration AS commentary_duration,
                  cs.content_type AS commentary_content_type
           FROM queue_items qi
           LEFT JOIN tracks t ON t.id=qi.track_id
           LEFT JOIN commentary_segments cs ON cs.id=qi.segment_id
           WHERE qi.id=?""",
        (item_id,),
    ).fetchone()


def _commentary_payload(row) -> dict:
    try:
        source = json.loads(row["commentary_source"] or "{}")
    except (TypeError, ValueError):
        source = {}
    sponsor = bool(source.get("sponsor"))
    return {
        "uid": f"commentary:{int(row['queue_segment_id'])}",
        "kind": "commentary",
        "segment_id": int(row["queue_segment_id"]),
        "title": (source.get("sponsor_name") or "Sponsor break") if sponsor else "DJ-T",
        "artist": ("Weather" if row["commentary_kind"] == "weather" else
                   "Sponsor" if sponsor else "Commentary"),
        "album": "",
        "duration": row["commentary_duration"],
        "text": row["commentary_text"] or "",
        "audio_url": f"/api/commentary/{int(row['queue_segment_id'])}/audio",
        "content_type": row["commentary_content_type"] or "audio/mpeg",
        "available": True,
    }


def item_payload(row) -> dict:
    if row is None:
        return {}
    if row["item_kind"] == "commentary":
        return _commentary_payload(row)
    item = track_payload(row)
    item["kind"] = "music"
    item["segment_id"] = None
    return item


def current_item(conn, session_id: int):
    row = session_row(conn, session_id)
    if row is None or row["current_item_id"] is None:
        return None
    return _item_with_track(conn, int(row["current_item_id"]))


def _recent_track_ids(conn, session_id: int, limit: int = 40) -> set[int]:
    ids = {
        int(r["track_id"])
        for r in conn.execute(
            "SELECT track_id FROM play_history WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        )
    }
    ids.update(
        int(r["track_id"])
        for r in conn.execute(
            "SELECT track_id FROM queue_items WHERE session_id=? "
            "AND track_id IS NOT NULL AND status IN ('queued','playing','skipped') "
            "ORDER BY id DESC LIMIT 40",
            (session_id,),
        )
    )
    return ids


def _seed_track(conn, session_id: int, seed_uid: str | None = None):
    if seed_uid:
        row = conn.execute("SELECT * FROM tracks WHERE uid=?", (seed_uid,)).fetchone()
        if row:
            return row
    current = current_item(conn, session_id)
    if current is not None:
        return current
    row = conn.execute(
        """SELECT t.* FROM play_history h JOIN tracks t ON t.id=h.track_id
           WHERE h.session_id=? ORDER BY h.id DESC LIMIT 1""",
        (session_id,),
    ).fetchone()
    return row


def _insert_candidates(conn, session_id: int, sql: str, params: list, limit: int,
                       excluded: set[int], picked: set[int]) -> int:
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        return 0
    added = 0
    with tx(conn):
        for row in rows:
            track_id = int(row["id"])
            if track_id in excluded or track_id in picked:
                continue
            position = conn.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 FROM queue_items WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO queue_items(session_id, position, track_id, status) VALUES(?,?,?, 'queued')",
                (session_id, position, track_id),
            )
            picked.add(track_id)
            added += 1
            if added >= limit:
                break
    return added


def fill_queue(conn, session_id: int, count: int = 5, seed_uid: str | None = None) -> int:
    """Add tracks. Station sessions use the station selector; manual sessions
    keep the M1 similar-genre fill."""
    session = session_row(conn, session_id)
    if session is not None and session["station_id"] is not None:
        from . import stations
        return stations.fill_station_queue(conn, session_id, max(8, int(count)))
    count = max(1, min(MAX_FILL, int(count)))
    queued = conn.execute(
        "SELECT count(*) FROM queue_items WHERE session_id=? AND status IN ('queued','playing')",
        (session_id,),
    ).fetchone()[0]
    needed = count - int(queued)
    if needed <= 0:
        return 0
    excluded = _recent_track_ids(conn, session_id)
    picked: set[int] = set()
    seed = _seed_track(conn, session_id, seed_uid)
    added = 0
    base_exclusion = ""
    if excluded:
        base_exclusion = " AND t.id NOT IN (" + ",".join("?" for _ in excluded) + ")"
    excl_params = list(excluded)

    if seed is not None:
        genre = seed["genre"]
        artist = seed["artist"]
        if genre and added < needed:
            added += _insert_candidates(
                conn, session_id,
                f"""SELECT t.* FROM tracks t
                    WHERE t.available=1 AND t.genre = ? COLLATE NOCASE{base_exclusion}
                    ORDER BY RANDOM() LIMIT ?""",
                [genre, *excl_params, (needed - added) * 4],
                needed - added,
                excluded, picked,
            )
        if artist and added < needed:
            added += _insert_candidates(
                conn, session_id,
                f"""SELECT t.* FROM tracks t
                    WHERE t.available=1 AND t.artist = ? COLLATE NOCASE{base_exclusion}
                    ORDER BY RANDOM() LIMIT ?""",
                [artist, *excl_params, (needed - added) * 4],
                needed - added,
                excluded, picked,
            )
    if added < needed:
        added += _insert_candidates(
            conn, session_id,
            f"""SELECT t.* FROM tracks t
                WHERE t.available=1{base_exclusion}
                ORDER BY RANDOM() LIMIT ?""",
            [*excl_params, (needed - added) * 4],
            needed - added,
            excluded, picked,
        )
    return added


def enqueue(conn, session_id: int, track_uid: str, *, replace: bool = True) -> dict:
    track = conn.execute(
        "SELECT * FROM tracks WHERE uid=? AND available=1", (track_uid,)
    ).fetchone()
    if track is None:
        raise LookupError("track not found or unavailable")
    now = now_iso()
    session = session_row(conn, session_id)
    station_id = session["station_id"] if session is not None else None
    with tx(conn):
        if replace:
            playing = current_item(conn, session_id)
            if playing is not None and playing["item_kind"] == "music":
                conn.execute(
                    "INSERT INTO play_history(session_id, track_id, station_id, started_at, ended_at, completed) "
                    "VALUES(?,?,?,?,?,0)",
                    (session_id, playing["id"], station_id, playing["started_at"], now),
                )
            conn.execute(
                """UPDATE queue_items SET status='skipped', reason='replaced', ended_at=?
                   WHERE session_id=? AND status IN ('queued','playing')""",
                (now, session_id),
            )
            conn.execute(
                "UPDATE sessions SET current_item_id=NULL, position_seconds=0, "
                "last_progress_at=NULL, state='playing', updated_at=? WHERE id=?",
                (now, session_id),
            )
            conn.execute("DELETE FROM commentary_pending WHERE session_id=?", (session_id,))
        position = conn.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 FROM queue_items WHERE session_id=?",
            (session_id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO queue_items(session_id, position, track_id, status, station_id) "
            "VALUES(?,?,?, 'queued', ?)",
            (session_id, position, track["id"], station_id),
        )
        conn.execute(
            "UPDATE sessions SET state='playing', updated_at=? WHERE id=?",
            (now, session_id),
        )
    fill_queue(conn, session_id, count=5, seed_uid=track_uid)
    return state(conn, session_id)


def claim_next(conn, session_id: int) -> dict | None:
    """Return the next item to play and mark it playing."""
    now = now_iso()
    # Safety can change while a track is parked in the queue. Revalidate strict
    # queues before claiming so an unverified row cannot reach playout.
    try:
        session = session_row(conn, session_id)
        if session is not None and session["station_id"] is not None:
            from . import stations
            station = stations.station_row(conn, int(session["station_id"]))
            if station is not None and station["work_safe"] == "strict":
                stations.revalidate_work_safe_queues(
                    conn, session_id=session_id, count=8,
                )
    except Exception:
        logger.exception("work_safe_claim_revalidation_failed session=%s", session_id)
    # A ready commentary clip is inserted before otherwise selecting music. This
    # is a local SQLite-only operation; TTS/AI never runs on the playback path.
    try:
        from . import commentary
        commentary.maybe_insert_ready(conn, session_id)
    except Exception:
        logger.exception("commentary_insert_failed session=%s", session_id)
    for _ in range(2):
        current = current_item(conn, session_id)
        if current is not None:
            if current["item_kind"] == "commentary" or current["available"]:
                return {"item_id": int(current["item_id"]), **item_payload(current)}
            with tx(conn):
                conn.execute(
                    "UPDATE queue_items SET status='rejected', reason='file unavailable', ended_at=? WHERE id=?",
                    (now, current["item_id"]),
                )
                conn.execute(
                    "UPDATE sessions SET current_item_id=NULL, updated_at=? WHERE id=?",
                    (now, session_id),
                )
        row = conn.execute(
            """SELECT qi.id AS item_id, qi.kind AS item_kind,
                      qi.segment_id AS queue_segment_id, qi.status, qi.position,
                      qi.station_id, qi.started_at AS started_at, t.*,
                      cs.text AS commentary_text, cs.kind AS commentary_kind,
                      cs.source_json AS commentary_source,
                      cs.audio_path AS commentary_audio_path,
                      cs.duration AS commentary_duration,
                      cs.content_type AS commentary_content_type
               FROM queue_items qi
               LEFT JOIN tracks t ON t.id=qi.track_id
               LEFT JOIN commentary_segments cs ON cs.id=qi.segment_id
               LEFT JOIN sessions s ON s.id=qi.session_id
               LEFT JOIN stations st ON st.id=s.station_id
               WHERE qi.session_id=? AND qi.status='queued'
                 AND (s.station_id IS NULL OR qi.station_id IS NULL
                      OR qi.station_id=s.station_id)
                 AND (qi.kind='commentary' OR t.available=1)
                 AND (qi.kind='commentary' OR st.work_safe IS NULL
                      OR st.work_safe <> 'strict'
                      OR COALESCE(t.safety_status,'unknown')='safe')
               ORDER BY qi.position LIMIT 1""",
            (session_id,),
        ).fetchone()
        if row is None:
            # A stopped/idle session must not auto-fill. This matters after
            # leaving a station or pressing Stop: the stream stays open with
            # silence until the listener explicitly queues something.
            session = session_row(conn, session_id)
            if session is None or session["state"] in {"idle", "stopped"}:
                return None
            # Do not invent a random station before the listener has chosen
            # anything. Only refill once there is a seed (current or history).
            if _seed_track(conn, session_id) is not None:
                fill_queue(conn, session_id, count=5)
                row = conn.execute(
                    """SELECT qi.id AS item_id, qi.kind AS item_kind,
                              qi.segment_id AS queue_segment_id, qi.status, qi.position,
                              qi.station_id, qi.started_at AS started_at, t.*,
                              cs.text AS commentary_text, cs.kind AS commentary_kind,
                      cs.source_json AS commentary_source,
                              cs.audio_path AS commentary_audio_path,
                              cs.duration AS commentary_duration,
                              cs.content_type AS commentary_content_type
                       FROM queue_items qi
                       LEFT JOIN tracks t ON t.id=qi.track_id
                       LEFT JOIN commentary_segments cs ON cs.id=qi.segment_id
                       LEFT JOIN sessions s ON s.id=qi.session_id
                       LEFT JOIN stations st ON st.id=s.station_id
                       WHERE qi.session_id=? AND qi.status='queued'
                         AND (s.station_id IS NULL OR qi.station_id IS NULL
                              OR qi.station_id=s.station_id)
                         AND (qi.kind='commentary' OR t.available=1)
                         AND (qi.kind='commentary' OR st.work_safe IS NULL
                              OR st.work_safe <> 'strict'
                              OR COALESCE(t.safety_status,'unknown')='safe')
                       ORDER BY qi.position LIMIT 1""",
                    (session_id,),
                ).fetchone()
        if row is None:
            return None
        with tx(conn):
            conn.execute(
                "UPDATE queue_items SET status='playing', started_at=?, ended_at=NULL WHERE id=?",
                (now, row["item_id"]),
            )
            conn.execute(
                "UPDATE sessions SET current_item_id=?, position_seconds=0, "
                "last_progress_at=NULL, state='playing', updated_at=? WHERE id=?",
                (row["item_id"], now, session_id),
            )
        # Keep a small buffer ahead of playout so station tracks do not wait
        # for a refill at the end of the queue. Failures never stop playback.
        try:
            fill_queue(conn, session_id, count=8)
        except Exception:
            logger.exception("queue_top_up_failed session=%s", session_id)
        return {"item_id": int(row["item_id"]), **item_payload(row)}
    return None


def complete(conn, session_id: int, item_id: int, status: str, reason: str | None = None) -> None:
    if status not in {"played", "skipped", "rejected"}:
        raise ValueError("invalid item status")
    now = now_iso()
    with tx(conn):
        item = conn.execute(
            "SELECT * FROM queue_items WHERE id=? AND session_id=?", (item_id, session_id)
        ).fetchone()
        if item is None:
            return
        if status == "played" and item["status"] != "playing":
            return
        if status in {"skipped", "rejected"} and item["status"] not in {"playing", "queued"}:
            return
        conn.execute(
            "UPDATE queue_items SET status=?, reason=?, ended_at=? WHERE id=?",
            (status, reason, now, item_id),
        )
        if item["kind"] == "commentary":
            seg = conn.execute(
                "SELECT kind, hour_key, source_json FROM commentary_segments WHERE id=?",
                (item["segment_id"],),
            ).fetchone()
            seg_kind = seg["kind"] if seg else "dj"
            if seg is not None:
                try:
                    source = json.loads(seg["source_json"] or "{}")
                except (TypeError, ValueError):
                    source = {}
                if source.get("sponsor"):
                    seg_kind = "sponsor"
            conn.execute(
                "INSERT INTO commentary_history(session_id, segment_id, kind, station_id, "
                "hour_key, status, started_at, ended_at, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (session_id, item["segment_id"], seg_kind,
                 item["station_id"], seg["hour_key"] if seg else None, status,
                 item["started_at"], now, now),
            )
        elif status in {"played", "skipped"}:
            conn.execute(
                "INSERT INTO play_history(session_id, track_id, station_id, started_at, ended_at, completed) "
                "VALUES(?,?,?,?,?,?)",
                (session_id, item["track_id"], item["station_id"], item["started_at"],
                 now, 1 if status == "played" else 0),
            )
        conn.execute(
            "UPDATE sessions SET current_item_id=NULL, position_seconds=0, "
            "last_progress_at=NULL, updated_at=? WHERE id=? AND current_item_id=?",
            (now, session_id, item_id),
        )


def previous_track(conn, session_id: int) -> dict | None:
    """Return the last played track to the front of this session's queue.

    The caller decides whether the client is inside the first three seconds;
    this function only changes server state. It preserves the station and the
    rest of Up Next, so playback continues normally after the previous track.
    """
    session = session_row(conn, session_id)
    if session is None:
        return None
    current = current_item(conn, session_id)
    sql = """SELECT t.* FROM play_history h JOIN tracks t ON t.id=h.track_id
             WHERE h.session_id=?"""
    params: list = [session_id]
    if current is not None and current["item_kind"] == "music":
        sql += " AND t.id != ?"
        params.append(current["id"])
    sql += " ORDER BY h.id DESC LIMIT 1"
    previous = conn.execute(sql, params).fetchone()
    if previous is None:
        return None

    now = now_iso()
    if current is not None:
        complete(conn, session_id, int(current["item_id"]), "skipped", "previous")
    with tx(conn):
        position = conn.execute(
            "SELECT COALESCE(MIN(position), 1) - 1 FROM queue_items "
            "WHERE session_id=?",
            (session_id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO queue_items(session_id, position, kind, track_id, status, station_id) "
            "VALUES(?,?, 'music', ?, 'queued', ?)",
            (session_id, position, previous["id"], session["station_id"]),
        )
        conn.execute(
            "UPDATE sessions SET state='playing', updated_at=? WHERE id=?",
            (now, session_id),
        )
    return track_payload(previous)


def skip_current(conn, session_id: int) -> bool:
    item = current_item(conn, session_id)
    if item is not None:
        complete(conn, session_id, int(item["item_id"]), "skipped", "user")
        return True
    # A skip can arrive while the next item is still queued (for example during
    # stream startup). Drop that item too, so the user's action is not lost.
    row = conn.execute(
        "SELECT qi.id FROM queue_items qi JOIN sessions s ON s.id=qi.session_id "
        "WHERE qi.session_id=? AND qi.status='queued' "
        "AND (s.station_id IS NULL OR qi.station_id IS NULL OR qi.station_id=s.station_id) "
        "ORDER BY qi.position LIMIT 1",
        (session_id,),
    ).fetchone()
    if row is None:
        return False
    complete(conn, session_id, int(row["id"]), "skipped", "user")
    return True


def update_progress(conn, session_id: int, item_id: int | None, position: float) -> bool:
    """Persist the client's playback offset for the current item."""
    row = session_row(conn, session_id)
    if row is None:
        return False
    current = row["current_item_id"]
    if current is None:
        return False
    if item_id is not None and int(item_id) != int(current):
        return False
    try:
        seconds = max(0.0, min(86400.0, float(position)))
    except (TypeError, ValueError):
        return False
    with tx(conn):
        now = now_iso()
        conn.execute(
            "UPDATE sessions SET position_seconds=?, last_progress_at=?, updated_at=? "
            "WHERE id=? AND current_item_id=?",
            (seconds, now, now, session_id, current),
        )
    return True


def set_state(conn, session_id: int, state: str) -> None:
    if state not in {"idle", "playing", "paused", "stopped"}:
        raise ValueError("invalid session state")
    with tx(conn):
        conn.execute(
            "UPDATE sessions SET state=?, updated_at=? WHERE id=?", (state, now_iso(), session_id)
        )


def stop_session(conn, session_id: int) -> None:
    item = current_item(conn, session_id)
    if item is not None:
        complete(conn, session_id, int(item["item_id"]), "skipped", "stopped")
    set_state(conn, session_id, "idle")


def _queue_rows(conn, session_id: int, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        """SELECT qi.id AS item_id, qi.position, qi.status,
                  qi.kind AS item_kind, qi.segment_id AS queue_segment_id,
                  qi.station_id, qi.started_at AS started_at, t.*,
                  cs.text AS commentary_text, cs.kind AS commentary_kind,
                      cs.source_json AS commentary_source,
                  cs.audio_path AS commentary_audio_path,
                  cs.duration AS commentary_duration,
                  cs.content_type AS commentary_content_type
           FROM queue_items qi
           LEFT JOIN tracks t ON t.id=qi.track_id
           LEFT JOIN commentary_segments cs ON cs.id=qi.segment_id
           LEFT JOIN sessions s ON s.id=qi.session_id
           WHERE qi.session_id=? AND qi.status IN ('queued','playing')
             AND (s.station_id IS NULL OR qi.station_id IS NULL OR qi.station_id=s.station_id)
           ORDER BY qi.position LIMIT ?""",
        (session_id, limit),
    ).fetchall()
    out = []
    for row in rows:
        item = item_payload(row)
        item["item_id"] = int(row["item_id"])
        item["position"] = int(row["position"])
        item["status"] = row["status"]
        out.append(item)
    return out


def _history_rows(conn, session_id: int, limit: int = 10) -> list[dict]:
    rows = conn.execute(
        """SELECT h.id AS history_id, h.completed, t.*
           FROM play_history h JOIN tracks t ON t.id=h.track_id
           WHERE h.session_id=? ORDER BY h.id DESC LIMIT ?""",
        (session_id, limit),
    ).fetchall()
    out = []
    for row in rows:
        item = track_payload(row)
        item["completed"] = bool(row["completed"])
        out.append(item)
    return out


def state(conn, session_id: int, *, include_token: bool = True) -> dict | None:
    row = session_row(conn, session_id)
    if row is None:
        return None
    current = current_item(conn, session_id)
    payload = item_payload(current) if current is not None else None
    if payload is not None:
        payload["item_id"] = int(current["item_id"])
        payload["status"] = current["status"]
    from . import commentary
    station = None
    if row["station_id"] is not None:
        from . import stations
        station = stations.station_brief(
            stations.station_row(conn, int(row["station_id"]))
        )
    result = {
        "id": int(row["id"]),
        "name": row["name"],
        "state": row["state"],
        "station_id": row["station_id"],
        "station": station,
        "current": payload,
        "position_seconds": float(row["position_seconds"] or 0),
        "queue": _queue_rows(conn, session_id),
        "history": _history_rows(conn, session_id),
        "dj": commentary.prefs(conn, session_id),
        "updated_at": row["updated_at"],
    }
    if include_token:
        result["token"] = row["token"]
    return result


def recover_sessions(conn) -> int:
    """Pause interrupted sessions while preserving the current recording and offset.

    The client-paced path can resume the same item at its stored position. Orphan
    playing items (not referenced by a session current) are returned to the queue.
    """
    now = now_iso()
    with tx(conn):
        conn.execute(
            "UPDATE queue_items SET status='queued', started_at=NULL, ended_at=? "
            "WHERE status='playing' AND id NOT IN "
            "(SELECT current_item_id FROM sessions WHERE current_item_id IS NOT NULL)",
            (now,),
        )
        cur = conn.execute(
            "UPDATE sessions SET state='paused', updated_at=? WHERE state='playing'",
            (now,),
        )
        conn.execute(
            "UPDATE sessions SET state='idle' WHERE state='paused' AND current_item_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM queue_items qi WHERE qi.session_id=sessions.id "
            "AND qi.status IN ('queued','playing'))"
        )
        return cur.rowcount or 0
