from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.db import connect


def _set_session(conn, session_id: int, *, state: str, minutes_ago: int = 0):
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    conn.execute(
        "UPDATE sessions SET state=?, updated_at=? WHERE id=?",
        (state, stamp, session_id),
    )


def test_repeated_create_reuses_stable_client_name(station_client, station_library):
    first = station_client.post("/api/sessions", json={"name": "iPhone-review"})
    second = station_client.post("/api/sessions", json={"name": "iPhone-review"})
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    assert first.json()["token"] == second.json()["token"]


def test_paused_sessions_do_not_consume_stream_slots(station_client, station_library):
    conn = connect(station_library.db_path)
    try:
        for index in range(4):
            response = station_client.post("/api/sessions", json={"name": f"paused-{index}"})
            assert response.status_code == 201
            _set_session(conn, response.json()["id"], state="paused")
        response = station_client.post("/api/sessions", json={"name": "new-phone"})
        assert response.status_code == 201
    finally:
        conn.close()


def test_stale_playback_sessions_are_reclaimed(station_client, station_library):
    conn = connect(station_library.db_path)
    try:
        old = station_client.post("/api/sessions", json={"name": "old-phone"})
        assert old.status_code == 201
        _set_session(conn, old.json()["id"], state="paused", minutes_ago=120)
        new = station_client.post("/api/sessions", json={"name": "fresh-phone"})
        assert new.status_code == 201
        row = conn.execute(
            "SELECT state FROM sessions WHERE id=?", (old.json()["id"],)
        ).fetchone()
        assert row["state"] == "idle"
    finally:
        conn.close()


def test_active_stream_limit_has_actionable_error(station_client, station_library):
    conn = connect(station_library.db_path)
    try:
        for index in range(4):
            response = station_client.post("/api/sessions", json={"name": f"playing-{index}"})
            assert response.status_code == 201
            _set_session(conn, response.json()["id"], state="playing")
        response = station_client.post("/api/sessions", json={"name": "fifth-phone"})
        assert response.status_code == 429
        assert "playback streams" in response.json()["detail"].lower()
        assert "stop an active stream" in response.json()["detail"].lower()
    finally:
        conn.close()


def test_weather_location_survives_reconnect_and_is_account_scoped(
    station_client, station_library
):
    first = station_client.post("/api/sessions", json={"name": "iPhone-admin"}).json()
    updated = station_client.patch(
        f"/api/sessions/{first['id']}/dj", json={"weather_zip": "90210"},
    )
    assert updated.status_code == 200
    assert updated.json()["prefs"]["weather_zip"] == "90210"

    # Logout/release then reconnect with the same per-account client name.
    stopped = station_client.post(f"/api/sessions/{first['id']}/stop")
    assert stopped.status_code == 200
    second = station_client.post("/api/sessions", json={"name": "iPhone-admin"}).json()
    assert second["id"] == first["id"]
    restored = station_client.get(f"/api/sessions/{second['id']}/dj").json()
    assert restored["prefs"]["weather_zip"] == "90210"

    # A different account name must not inherit another account's location.
    other = station_client.post("/api/sessions", json={"name": "iPhone-listener"}).json()
    other_prefs = station_client.get(f"/api/sessions/{other['id']}/dj").json()
    assert other["id"] != first["id"]
    assert other_prefs["prefs"]["weather_zip"] == ""
