from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import sessions, streamers
from app.db import SCHEMA, connect, init_db
from app.main import create_app

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


def _iso(delta_seconds: int) -> str:
    return (NOW + timedelta(seconds=delta_seconds)).isoformat(timespec="seconds")


def _session(conn, session_id, name, state, *, updated, created=-3600,
             station_id=None, position=0.0, track_id=None, progress=None):
    conn.execute(
        """INSERT INTO sessions(id,token,name,state,current_item_id,position_seconds,
                                  last_progress_at,station_id,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (session_id, f"token-{session_id}", name, state, track_id, position,
         _iso(progress) if progress is not None else None,
         station_id, _iso(created), _iso(updated)),
    )


def test_active_streamers_reports_multiple_devices_and_truthful_states(station_library):
    conn = connect(station_library.db_path)
    try:
        tracks = conn.execute(
            "SELECT id, artist, title FROM tracks WHERE available=1 ORDER BY id LIMIT 4"
        ).fetchall()
        assert len(tracks) == 4
        now = _iso(0)
        conn.execute(
            "INSERT INTO stations(id,name,description,created_at,updated_at) "
            "VALUES(1,'Rock','rock',?,?)", (now, now),
        )
        conn.execute(
            "INSERT INTO stations(id,name,description,created_at,updated_at) "
            "VALUES(2,'Pop','pop',?,?)", (now, now),
        )
        _session(conn, 1, "DJ-T iOS · Alice · Alice's iPhone · ABCD1234", "playing",
                 updated=-5, station_id=1, position=93.4, track_id=tracks[0]["id"],
                 progress=-5)
        _session(conn, 2, "DJ-T iOS · Bob · Bob's iPad · EFGH5678", "paused",
                 updated=-60, station_id=2, position=20.0, track_id=tracks[1]["id"],
                 progress=-60)
        _session(conn, 3, "DJ-T iOS · Cara · Cara's iPhone · IJKL9012", "playing",
                 updated=-120, station_id=1, position=45.0, track_id=tracks[2]["id"],
                 progress=-120)
        _session(conn, 4, "Player", "idle", updated=-90, created=-1800)
        _session(conn, 5, "DJ-T iOS · Dana · Dana's iPad · MNOP3456", "paused",
                 updated=-2 * 3600, station_id=2, position=10.0, track_id=tracks[3]["id"])
        _session(conn, 6, "DJ-T iOS · Evan · Evan's iPhone · QRST7890", "playing",
                 updated=-10, station_id=1, position=0.0)
        for sid, track in ((1, tracks[0]), (2, tracks[1]), (3, tracks[2]),
                           (5, tracks[3])):
            item_id = conn.execute(
                "INSERT INTO queue_items(session_id,position,track_id,status,station_id,started_at) "
                "VALUES(?,1,?, 'playing', ?, ?)",
                (sid, track["id"], 1 if sid in {1, 3} else 2, _iso(-300)),
            ).lastrowid
            conn.execute("UPDATE sessions SET current_item_id=? WHERE id=?", (item_id, sid))
        conn.commit()

        data = streamers.dashboard(conn, station_library, now=NOW)
        assert data["summary"] == {
            "active_listeners": 3,
            "currently_streaming": 1,
            "recently_active": 1,
            "suspected_problems": 1,
            "disconnected": 1,
        }
        by_id = {item["session_id"]: item for item in data["items"]}
        alice = by_id[1]
        assert alice["username"] == "Alice"
        assert alice["device_name"] == "Alice's iPhone"
        assert alice["device_type"] == "iOS"
        assert alice["station"] == "Rock"
        assert alice["current"]["artist"] == tracks[0]["artist"]
        assert alice["current"]["title"] == tracks[0]["title"]
        assert alice["status"] == "playing"
        assert alice["position_seconds"] == 93.4

        assert by_id[2]["status"] == "paused"
        assert by_id[2]["station"] == "Pop"
        assert by_id[3]["status"] == "buffering"
        assert by_id[3]["problem"] is True
        assert by_id[4]["status"] == "recently_active"
        assert by_id[4]["username"] is None
        assert by_id[4]["device_type"] == "Web"
        assert by_id[5]["status"] == "disconnected"
        assert by_id[5]["last_activity_seconds"] == 2 * 3600
        assert by_id[6]["status"] == "unknown"

        serialized = str(data)
        assert "token-1" not in serialized
        assert "ABCD1234" not in serialized
        assert "name" not in by_id[1]
        assert "ip" not in by_id[1]
        assert by_id[1]["session_seconds"] == 3600
    finally:
        conn.close()


def test_active_streamers_endpoint_is_admin_only(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    admin = TestClient(app)
    assert admin.post("/api/auth/bootstrap", json={
        "username": "Admin", "password": "correct-horse-9",
        "token": admin.app.state.setup_token,
    }).status_code == 200
    assert admin.post("/api/admin/users", json={
        "username": "Listener", "password": "listener-pass-9", "is_admin": False,
    }).status_code == 201
    listener = TestClient(app)
    assert listener.post("/api/auth/login", json={
        "username": "Listener", "password": "listener-pass-9",
    }).status_code == 200
    anonymous = TestClient(app)

    response = admin.get("/api/admin/streamers")
    assert response.status_code == 200
    assert "summary" in response.json()
    assert "items" in response.json()
    assert listener.get("/api/admin/streamers").status_code == 403
    assert anonymous.get("/api/admin/streamers").status_code == 401


def test_active_streamers_assets_and_empty_state(station_client):
    page = station_client.get("/")
    assert page.status_code == 200
    assert 'id="streamers-menu"' in page.text
    assert 'id="streamers-screen"' in page.text
    assert "Active Streamers" in page.text
    js = station_client.get("/static/app.js")
    assert js.status_code == 200
    assert "/api/admin/streamers" in js.text
    assert "5000" in js.text

def test_progress_update_records_playback_evidence(station_library):
    conn = connect(station_library.db_path)
    try:
        track_id = conn.execute(
            "SELECT id FROM tracks WHERE available=1 ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        session = sessions.create_session(conn, "progress-check")
        item_id = conn.execute(
            "INSERT INTO queue_items(session_id,position,track_id,status) "
            "VALUES(?,1,?, 'playing')",
            (session["id"], track_id),
        ).lastrowid
        conn.execute(
            "UPDATE sessions SET current_item_id=?, state='playing' WHERE id=?",
            (item_id, session["id"]),
        )
        assert sessions.update_progress(conn, session["id"], item_id, 12.5) is True
        row = conn.execute(
            "SELECT position_seconds,last_progress_at FROM sessions WHERE id=?",
            (session["id"],),
        ).fetchone()
        assert row["position_seconds"] == 12.5
        assert row["last_progress_at"]
    finally:
        conn.close()

def test_schema_11_migrates_last_progress_at(tmp_path):
    path = tmp_path / "m9.sqlite3"
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.execute("ALTER TABLE sessions DROP COLUMN last_progress_at")
        conn.execute("INSERT INTO meta(key,value) VALUES('schema_version','11')")
        conn.commit()
    finally:
        conn.close()
    init_db(path)
    conn = connect(path)
    try:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
        assert "last_progress_at" in columns
        assert conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0] == "13"
    finally:
        conn.close()

def test_stale_reclaim_is_not_reported_as_recent_activity(station_library):
    conn = connect(station_library.db_path)
    try:
        _session(conn, 44, "DJ-T iOS · Zoe · iPhone · ZZZZ0000", "paused",
                 updated=-2 * 3600)
        conn.commit()
        old = conn.execute(
            "SELECT updated_at FROM sessions WHERE id=44"
        ).fetchone()["updated_at"]
        assert sessions.reclaim_stale_sessions(conn, minutes=30) == [44]
        row = conn.execute(
            "SELECT state,updated_at FROM sessions WHERE id=44"
        ).fetchone()
        assert row["state"] == "idle"
        assert row["updated_at"] == old
        data = streamers.dashboard(conn, station_library, now=NOW)
        item = next(item for item in data["items"] if item["session_id"] == 44)
        assert item["status"] == "disconnected"
        assert data["summary"]["active_listeners"] == 0
        assert data["summary"]["recently_active"] == 0
    finally:
        conn.close()
