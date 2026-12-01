"""Read-only admin view of playback sessions.

The iOS app already sends its account and device in the stable session name:
``DJ-T iOS · <username> · <device> · <vendor>``. Keep the vendor suffix out of
the response. Older/other clients may not provide an account at all, in which
case the listener is shown as unlinked rather than guessed.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

LIVE_GRACE_SECONDS = 20
DISPLAY_HOURS = 24
STALE_DISPLAY_DAYS = 7
MAX_SESSIONS = 100


def _utc(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _seconds(delta: timedelta | None) -> int | None:
    if delta is None:
        return None
    return max(0, int(delta.total_seconds()))


def _identity(name: str | None) -> dict:
    raw = str(name or "").strip()
    if raw.startswith("DJ-T iOS"):
        parts = [part.strip() for part in raw.split(" · ")]
        if len(parts) >= 4:
            username = parts[1] or None
            device = parts[2] or None
        else:
            username = None
            device = parts[1] if len(parts) >= 2 else "iOS device"
        return {
            "username": username,
            "device_name": device or "iOS device",
            "device_type": "iOS",
        }
    if raw.lower() in {"player", "web", "web player"}:
        return {
            "username": None,
            "device_name": "Web player",
            "device_type": "Web",
        }
    return {
        "username": None,
        "device_name": raw or None,
        "device_type": None,
    }


def _current(row) -> dict:
    if row["item_kind"] == "commentary":
        try:
            source = json.loads(row["commentary_source"] or "{}")
        except (TypeError, ValueError):
            source = {}
        if row["commentary_kind"] == "weather":
            artist, title = "Weather", "Weather update"
        elif source.get("sponsor"):
            artist = "Sponsor"
            title = source.get("sponsor_name") or "Sponsor break"
        else:
            artist, title = "DJ-T", "Commentary"
        return {
            "kind": "commentary",
            "artist": artist,
            "title": title,
            "album": None,
            "duration_seconds": row["commentary_duration"],
        }
    if row["track_title"]:
        return {
            "kind": "music",
            "artist": row["track_artist"],
            "title": row["track_title"],
            "album": row["track_album"],
            "duration_seconds": row["track_duration"],
        }
    return None


def _status(state: str, age_seconds: int | None, progress_age: int | None,
            position: float, current: dict | None, stale_seconds: int) -> str:
    if age_seconds is None or age_seconds > stale_seconds:
        return "disconnected"
    if state == "paused":
        return "paused"
    if state == "playing":
        if current is None:
            return "unknown"
        if progress_age is not None and progress_age <= LIVE_GRACE_SECONDS and position > 0:
            return "playing"
        if progress_age is not None and progress_age <= LIVE_GRACE_SECONDS:
            return "recently_active"
        if progress_age is None and age_seconds <= LIVE_GRACE_SECONDS:
            # Playback was requested, but the client has not reported a
            # playback offset yet. Do not call that confirmed playing.
            return "recently_active"
        # The server still thinks playback is active, but the client's progress
        # cadence stopped. This is real missing-progress telemetry, not proof
        # that a file was downloaded.
        return "buffering"
    if state in {"idle", "stopped"}:
        return "recently_active"
    return "unknown"


def _connection(status: str) -> str:
    return {
        "playing": "live",
        "paused": "client paused",
        "buffering": "no recent progress",
        "recently_active": "playback unconfirmed",
        "disconnected": "stale",
        "unknown": "insufficient evidence",
    }.get(status, "unknown")


def dashboard(conn: sqlite3.Connection, cfg, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    stale_seconds = max(60, int(getattr(cfg, "session_stale_minutes", 30)) * 60)
    display_cutoff = now - timedelta(hours=DISPLAY_HOURS)
    stale_cutoff = now - timedelta(days=STALE_DISPLAY_DAYS)
    rows = conn.execute(
        """SELECT s.id, s.name, s.state, s.current_item_id, s.position_seconds,
                  s.station_id, s.created_at, s.updated_at, s.last_progress_at,
                  st.name AS station_name,
                  qi.kind AS item_kind, qi.started_at AS item_started_at,
                  t.artist AS track_artist, t.title AS track_title,
                  t.album AS track_album, t.duration AS track_duration,
                  cs.kind AS commentary_kind,
                  cs.duration AS commentary_duration,
                  cs.source_json AS commentary_source
           FROM sessions s
           LEFT JOIN stations st ON st.id=s.station_id
           LEFT JOIN queue_items qi ON qi.id=s.current_item_id
           LEFT JOIN tracks t ON t.id=qi.track_id
           LEFT JOIN commentary_segments cs ON cs.id=qi.segment_id
           WHERE s.updated_at >= ?
              OR (s.state IN ('playing', 'paused') AND s.updated_at >= ?)
           ORDER BY s.updated_at DESC, s.id DESC
           LIMIT ?""",
        (display_cutoff.isoformat(timespec="seconds"),
         stale_cutoff.isoformat(timespec="seconds"), MAX_SESSIONS),
    ).fetchall()

    items = []
    for row in rows:
        updated = _utc(row["updated_at"])
        created = _utc(row["created_at"])
        progress_at = _utc(row["last_progress_at"])
        age = _seconds(now - updated) if updated is not None else None
        progress_age = _seconds(now - progress_at) if progress_at is not None else None
        current = _current(row)
        position = max(0.0, float(row["position_seconds"] or 0))
        status = _status(
            str(row["state"] or ""), age, progress_age, position, current, stale_seconds,
        )
        identity = _identity(row["name"])
        duration = None
        if current is not None and current.get("duration_seconds") is not None:
            try:
                duration = max(0.0, float(current["duration_seconds"]))
            except (TypeError, ValueError):
                duration = None
        reliable_position = (
            current is not None
            and status in {"playing", "paused", "buffering"}
            and position >= 0
        )
        item = {
            "session_id": int(row["id"]),
            "username": identity["username"],
            "device_name": identity["device_name"],
            "device_type": identity["device_type"],
            "station": row["station_name"],
            "current": current,
            "status": status,
            "status_label": {
                "playing": "Playing",
                "paused": "Paused",
                "buffering": "Buffering / stalled",
                "recently_active": "Recently active",
                "disconnected": "Disconnected",
                "unknown": "Unknown",
            }[status],
            "connection": _connection(status),
            "position_seconds": round(position, 1) if reliable_position else None,
            "duration_seconds": round(duration, 1) if duration is not None else None,
            "session_seconds": _seconds(now - created) if created is not None else None,
            "last_activity": row["updated_at"],
            "last_activity_seconds": age,
            "last_progress_at": row["last_progress_at"],
            "progress_age_seconds": progress_age,
            "problem": status == "buffering",
        }
        items.append(item)

    items.sort(key=lambda item: (
        {"playing": 0, "paused": 1, "buffering": 2, "unknown": 3,
         "recently_active": 4, "disconnected": 5}.get(item["status"], 6),
        (item["last_activity_seconds"] if item["last_activity_seconds"] is not None else 10 ** 9),
    ))
    # A session existing is not evidence of listening. Only confirmed playback
    # states count as active listeners; idle/recent sessions are reported
    # separately as "recently active".
    active = [
        item for item in items
        if item["status"] in {"playing", "paused", "buffering"}
    ]
    summary = {
        "active_listeners": len(active),
        "currently_streaming": sum(item["status"] == "playing" for item in active),
        "recently_active": sum(item["status"] == "recently_active" for item in items),
        "suspected_problems": sum(item["status"] == "buffering" for item in active),
        "disconnected": sum(item["status"] == "disconnected" for item in items),
    }
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "thresholds": {
            "live_grace_seconds": LIVE_GRACE_SECONDS,
            "stale_minutes": max(1, int(getattr(cfg, "session_stale_minutes", 30))),
        },
        "summary": summary,
        "items": items,
    }
