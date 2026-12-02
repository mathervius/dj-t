from __future__ import annotations

from dataclasses import replace

from fastapi.testclient import TestClient

from app.accounts import COOKIE_NAME
from app.db import SCHEMA_VERSION, connect, init_db
from app.main import create_app


ADMIN = "Admin"
ADMIN_PASSWORD = "correct-horse-9"
LISTENER = "Listener"
LISTENER_PASSWORD = "listener-radio-9"


def _client(cfg):
    return TestClient(create_app(cfg))


def _bootstrap(client, username=ADMIN, password=ADMIN_PASSWORD):
    token = getattr(client.app.state, "setup_token", None)
    response = client.post(
        "/api/auth/bootstrap",
        json={"username": username, "password": password, "token": token},
    )
    assert response.status_code == 200, response.text
    return response


def _login(client, username, password):
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return response


def test_bootstrap_login_cookie_and_auth_gate(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    client = TestClient(app)
    status = client.get("/api/auth/status").json()
    assert status["auth_required"] is True
    assert status["needs_bootstrap"] is True
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/tracks").status_code == 401

    _bootstrap(client)
    assert client.get("/api/tracks").status_code == 200
    track = client.get("/api/tracks", params={"limit": 1}).json()["items"][0]
    audio = client.get(
        f"/api/tracks/{track['uid']}/audio", headers={"Range": "bytes=0-1023"}
    )
    assert audio.status_code == 206
    assert audio.headers["content-range"].startswith("bytes 0-1023/")
    token = client.cookies.get(COOKIE_NAME)
    assert token
    # A cookie-only request can restore the server-side login session.
    restored = client.get("/api/auth/status", cookies={COOKIE_NAME: token}).json()
    assert restored["authenticated"] is True
    assert restored["user"]["username"] == ADMIN
    # The login session is server-side and survives a fresh app/client instance.
    restarted = TestClient(create_app(cfg))
    assert restarted.get("/api/auth/status", cookies={COOKIE_NAME: token}).json()["authenticated"] is True

    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/tracks").status_code == 401
    _login(client, ADMIN, ADMIN_PASSWORD)
    assert client.get("/api/tracks").status_code == 200


def test_admin_manages_users_reset_revoke_enable_and_delete(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    admin = TestClient(app)
    _bootstrap(admin)
    created = admin.post("/api/admin/users", json={
        "username": LISTENER, "password": LISTENER_PASSWORD, "is_admin": False,
    })
    assert created.status_code == 201, created.text
    listener_id = created.json()["id"]
    users = admin.get("/api/admin/users").json()["items"]
    assert [u["username"] for u in users] == ["Admin", "Listener"]
    assert admin.delete("/api/admin/users/1").status_code == 400
    assert admin.post("/api/admin/users/1/enabled", json={"enabled": False}).status_code == 400

    listener = TestClient(app)
    _login(listener, LISTENER, LISTENER_PASSWORD)
    assert listener.get("/api/tracks").status_code == 200
    assert listener.get("/api/admin/users").status_code == 403

    reset = admin.post(f"/api/admin/users/{listener_id}/password", json={
        "password": "new-listener-password-9",
    })
    assert reset.status_code == 200
    # Password reset revokes existing login sessions, not playback sessions.
    assert listener.get("/api/tracks").status_code == 401

    listener = TestClient(app)
    _login(listener, LISTENER, "new-listener-password-9")
    disabled = admin.post(f"/api/admin/users/{listener_id}/enabled", json={"enabled": False})
    assert disabled.status_code == 200
    assert listener.get("/api/tracks").status_code == 401
    assert admin.post(f"/api/admin/users/{listener_id}/enabled", json={"enabled": True}).status_code == 200

    assert admin.post(f"/api/admin/users/{listener_id}/revoke-sessions").status_code == 200
    assert listener.get("/api/tracks").status_code == 401
    deleted = admin.delete(f"/api/admin/users/{listener_id}")
    assert deleted.status_code == 200
    assert [u["username"] for u in admin.get("/api/admin/users").json()["items"]] == ["Admin"]
    assert admin.post("/api/auth/bootstrap", json={
        "username": "Other", "password": "other-password-9",
        "token": getattr(admin.app.state, "setup_token", None),
    }).status_code == 409


def test_stations_are_shared_and_editable_by_listener(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    admin = TestClient(app)
    _bootstrap(admin)
    listener_id = admin.post("/api/admin/users", json={
        "username": LISTENER, "password": LISTENER_PASSWORD,
    }).json()["id"]
    station = admin.post("/api/stations", json={
        "name": "Shared Rock", "description": "80s rock",
    })
    assert station.status_code == 201, station.text
    sid = station.json()["id"]

    listener = TestClient(app)
    _login(listener, LISTENER, LISTENER_PASSWORD)
    listed = listener.get("/api/stations").json()["items"]
    assert any(item["id"] == sid for item in listed)
    edited = listener.patch(f"/api/stations/{sid}", json={"discovery": 2})
    assert edited.status_code == 200
    assert admin.get(f"/api/stations/{sid}").json()["discovery"] == 2
    assert listener_id


def test_two_devices_same_account_have_independent_playback(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    admin = TestClient(app)
    _bootstrap(admin)
    tracks = admin.get("/api/tracks", params={"limit": 2}).json()["items"]
    assert len(tracks) == 2

    office_device = TestClient(app)
    _login(office_device, ADMIN, ADMIN_PASSWORD)
    kitchen = admin.post("/api/sessions", json={"name": "Kitchen"}).json()
    office = office_device.post("/api/sessions", json={"name": "Office"}).json()
    assert kitchen["id"] != office["id"]
    admin.post(f"/api/sessions/{kitchen['id']}/queue", json={
        "track_uid": tracks[0]["uid"], "replace": True,
    })
    office_device.post(f"/api/sessions/{office['id']}/queue", json={
        "track_uid": tracks[1]["uid"], "replace": True,
    })
    k1 = admin.post(f"/api/sessions/{kitchen['id']}/claim").json()
    o1 = office_device.post(f"/api/sessions/{office['id']}/claim").json()
    assert k1["current"]["item_id"] != o1["current"]["item_id"]
    assert k1["current"]["title"] != o1["current"]["title"]
    admin.post(f"/api/sessions/{kitchen['id']}/complete", json={"item_id": k1["current"]["item_id"]})
    office_state = office_device.get(f"/api/sessions/{office['id']}").json()
    assert office_state["current"]["item_id"] == o1["current"]["item_id"]
    assert office_state["state"] == "playing"


def test_station_edit_does_not_replace_other_device_queue(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    client = TestClient(app)
    _bootstrap(client)
    station = client.post("/api/stations", json={
        "name": "Shared Edit", "description": "90s rock",
    }).json()
    sid = station["id"]
    first = client.post("/api/sessions", json={"name": "Kitchen"}).json()["id"]
    second = client.post("/api/sessions", json={"name": "Office"}).json()["id"]
    for session_id in (first, second):
        assert client.post(
            f"/api/sessions/{session_id}/station", json={"station_id": sid}
        ).status_code == 200
        assert client.post(f"/api/sessions/{session_id}/claim").status_code == 200
    before_first = client.get(f"/api/sessions/{first}").json()["current"]["item_id"]
    before_second = client.get(f"/api/sessions/{second}").json()["current"]["item_id"]
    assert client.patch(f"/api/stations/{sid}", json={"discovery": 2}).status_code == 200
    assert client.get(f"/api/sessions/{first}").json()["current"]["item_id"] == before_first
    assert client.get(f"/api/sessions/{second}").json()["current"]["item_id"] == before_second


def test_legacy_anonymous_playback_survives_auth_migration(station_library):
    legacy_cfg = replace(station_library, auth_required=False)
    legacy_app = create_app(legacy_cfg)
    with TestClient(legacy_app) as legacy:
        created = legacy.post("/api/sessions", json={"name": "Legacy kitchen"})
        assert created.status_code == 201
        legacy_sid = created.json()["id"]
        assert legacy.get(f"/api/sessions/{legacy_sid}").status_code == 200

    auth_cfg = replace(station_library, auth_required=True)
    auth_app = create_app(auth_cfg)
    with TestClient(auth_app) as client:
        _bootstrap(client)
        preserved = client.get(f"/api/sessions/{legacy_sid}")
        assert preserved.status_code == 200
        assert preserved.json()["name"] == "Legacy kitchen"


def test_migration_creates_accounts_tables_without_touching_data(station_library):
    cfg = station_library
    conn = connect(cfg.db_path)
    try:
        before = {
            name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for name in (
                "sessions", "stations", "tracks", "queue_items", "play_history",
                "session_dj_prefs", "commentary_segments", "commentary_history",
                "artist_enrichment", "track_enrichment",
            )
        }
        conn.execute("UPDATE meta SET value='6' WHERE key='schema_version'")
        conn.execute("DROP TABLE IF EXISTS auth_sessions")
        conn.execute("DROP TABLE IF EXISTS users")
        conn.close()
        init_db(cfg.db_path)
        conn = connect(cfg.db_path)
        after = {
            name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for name in before
        }
        assert before == after
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == str(SCHEMA_VERSION)
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone() is not None
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='auth_sessions'"
        ).fetchone() is not None
    finally:
        try: conn.close()
        except Exception: pass
