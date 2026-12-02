from __future__ import annotations

from dataclasses import replace

from fastapi.testclient import TestClient

from app import stations
from app.db import connect
from app.main import create_app

ADMIN = "Admin"
ADMIN_PASSWORD = "correct-horse-9"
LISTENER = "Listener"
LISTENER_PASSWORD = "family-radio-9"


def _admin_client(station_library):
    app = create_app(replace(station_library, auth_required=True))
    client = TestClient(app)
    response = client.post("/api/auth/bootstrap", json={
        "username": ADMIN, "password": ADMIN_PASSWORD,
        "token": client.app.state.setup_token,
    })
    assert response.status_code == 200, response.text
    return app, client


def _create_station(client, name: str, description: str) -> dict:
    response = client.post("/api/stations", json={
        "name": name, "description": description,
    })
    assert response.status_code == 201, response.text
    return response.json()


def _start_and_claim(client, name: str, station_id: int) -> tuple[int, int]:
    session = client.post("/api/sessions", json={"name": name})
    assert session.status_code == 201, session.text
    session_id = session.json()["id"]
    started = client.post(
        f"/api/sessions/{session_id}/station", json={"station_id": station_id},
    )
    assert started.status_code == 200, started.text
    claimed = client.post(f"/api/sessions/{session_id}/claim")
    assert claimed.status_code == 200, claimed.text
    return session_id, claimed.json()["current"]["item_id"]


def test_admin_station_delete_cleans_active_and_stale_queues(station_library):
    app, admin = _admin_client(station_library)
    with admin:
        target = _create_station(admin, "Delete Me", "punk rock")
        keep = _create_station(admin, "Keep Me", "heavy metal")
        target_id = target["id"]
        keep_id = keep["id"]

        active_session, target_item = _start_and_claim(
            admin, "active-target", target_id,
        )
        assert admin.post(
            f"/api/sessions/{active_session}/complete",
            json={"item_id": target_item},
        ).status_code == 200
        # Start the target again so it is actively selected at deletion time.
        assert admin.post(
            f"/api/sessions/{active_session}/station",
            json={"station_id": target_id},
        ).status_code == 200
        assert admin.post(
            f"/api/sessions/{active_session}/claim"
        ).status_code == 200

        keep_session, keep_item = _start_and_claim(
            admin, "keep-target", keep_id,
        )
        keep_before = admin.get(f"/api/sessions/{keep_session}").json()

        # Simulate a stale row from the deleted station in an unrelated session.
        stale_session, _ = _start_and_claim(admin, "stale-target", keep_id)
        conn = connect(station_library.db_path)
        try:
            target_track_id = conn.execute(
                "SELECT track_id FROM queue_items WHERE id=?", (target_item,)
            ).fetchone()["track_id"]
            conn.execute(
                "INSERT INTO queue_items(session_id, position, track_id, status, station_id) "
                "VALUES(?,?,?,'queued',?)",
                (stale_session, -50, target_track_id, target_id),
            )
            conn.commit()
        finally:
            conn.close()

        conn = connect(station_library.db_path)
        try:
            tracks_before = conn.execute("SELECT count(*) FROM tracks").fetchone()[0]
            enrichment_before = conn.execute(
                "SELECT count(*) FROM track_enrichment"
            ).fetchone()[0]
            users_before = conn.execute("SELECT count(*) FROM users").fetchone()[0]
            history_before = conn.execute(
                "SELECT count(*) FROM play_history WHERE session_id=?",
                (active_session,),
            ).fetchone()[0]
        finally:
            conn.close()

        response = admin.delete(f"/api/stations/{target_id}")
        assert response.status_code == 204, response.text

        assert admin.get(f"/api/stations/{target_id}").status_code == 404
        assert admin.get(f"/api/stations/{keep_id}").status_code == 200

        active_state = admin.get(f"/api/sessions/{active_session}").json()
        assert active_state["state"] == "idle"
        assert active_state["station"] is None
        assert active_state["current"] is None
        assert active_state["queue"] == []

        keep_after = admin.get(f"/api/sessions/{keep_session}").json()
        assert keep_after["station"]["id"] == keep_id
        assert keep_after["current"]["item_id"] == keep_item
        assert keep_after["queue"] == keep_before["queue"]

        stale_state = admin.get(f"/api/sessions/{stale_session}").json()
        assert stale_state["station"]["id"] == keep_id
        assert all(item["item_id"] != target_item for item in stale_state["queue"])

        conn = connect(station_library.db_path)
        try:
            assert conn.execute(
                "SELECT count(*) FROM queue_items WHERE station_id=?", (target_id,)
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT count(*) FROM queue_items WHERE station_id=?", (keep_id,)
            ).fetchone()[0] > 0
            assert conn.execute(
                "SELECT count(*) FROM play_history WHERE session_id=?", (active_session,)
            ).fetchone()[0] == history_before
            assert conn.execute("SELECT count(*) FROM tracks").fetchone()[0] == tracks_before
            assert conn.execute(
                "SELECT count(*) FROM track_enrichment"
            ).fetchone()[0] == enrichment_before
            assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == users_before
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            conn.close()

        # A stale-session operation can only return the surviving station.
        stale_claimed = admin.post(f"/api/sessions/{stale_session}/claim")
        assert stale_claimed.status_code == 200, stale_claimed.text
        assert stale_claimed.json()["current"]["item_id"] != target_item


def test_station_delete_requires_admin(station_library):
    app, admin = _admin_client(station_library)
    with admin:
        created = admin.post("/api/admin/users", json={
            "username": LISTENER, "password": LISTENER_PASSWORD,
        })
        assert created.status_code == 201, created.text
        station = _create_station(admin, "Admin Only", "90s rock")

        listener = TestClient(app)
        login = listener.post("/api/auth/login", json={
            "username": LISTENER, "password": LISTENER_PASSWORD,
        })
        assert login.status_code == 200, login.text
        rejected = listener.delete(f"/api/stations/{station['id']}")
        assert rejected.status_code == 403

        anonymous = TestClient(app)
        assert anonymous.delete(
            f"/api/stations/{station['id']}"
        ).status_code == 401
        assert admin.get(f"/api/stations/{station['id']}").status_code == 200

        js = admin.get("/static/app.js").text
        assert "AUTH.user && AUTH.user.is_admin" in js
        assert "Permanently delete station" in js


def test_no_separate_persisted_playlist_objects(station_library):
    app, admin = _admin_client(station_library)
    with admin:
        station = _create_station(admin, "Playlist Check", "rock")
        conn = connect(station_library.db_path)
        try:
            names = {
                row["name"] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert "playlists" not in names
        finally:
            conn.close()
        playlist = admin.get(f"/api/stations/{station['id']}/playlist")
        assert playlist.status_code == 200
