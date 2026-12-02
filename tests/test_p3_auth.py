from __future__ import annotations

import stat
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from app import setup
from app.accounts import COOKIE_NAME, CSRF_COOKIE_NAME
from app.config import Config
from app.db import connect
from app.main import create_app

ADMIN = "Admin"
ADMIN_PASSWORD = "correct-horse-9"


def _token(client) -> str:
    token = getattr(client.app.state, "setup_token", None)
    assert token, "fresh app should expose a setup token to the test harness only"
    return token


def _bootstrap(client, username=ADMIN, password=ADMIN_PASSWORD):
    response = client.post("/api/setup/complete", json={
        "token": _token(client), "username": username, "password": password,
        "start_scan": False,
    })
    assert response.status_code == 200, response.text
    return response


def _login(client, username, password):
    response = client.post("/api/auth/login", json={
        "username": username, "password": password,
    })
    assert response.status_code == 200, response.text
    return response


def _add_listener(admin, username, password):
    response = admin.post("/api/admin/users", json={
        "username": username, "password": password, "is_admin": False,
    })
    assert response.status_code == 201, response.text
    return response.json()


def test_fresh_setup_token_file_and_one_time_completion(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    token = app.state.setup_token
    assert token and len(token) >= 24
    token_path = Path(cfg.data_dir) / setup.TOKEN_FILE
    assert token_path.is_file()
    assert token_path.stat().st_mode & 0o077 == 0

    client = TestClient(app)
    status = client.get("/api/auth/status").json()
    assert status["needs_bootstrap"] is True
    assert status["setup_required"] is True
    assert status["token_required"] is True
    assert client.get("/api/tracks").status_code == 401
    before = client.get("/api/setup/status").json()
    assert before["setup_required"] is True
    assert before["music_exists"] is True
    assert before["tracks"] > 0

    invalid = client.post("/api/setup/complete", json={
        "token": "not-the-token", "username": ADMIN, "password": ADMIN_PASSWORD,
        "start_scan": False,
    })
    assert invalid.status_code == 403
    completed = client.post("/api/setup/complete", json={
        "token": token, "username": ADMIN, "password": ADMIN_PASSWORD,
        "start_scan": False,
    })
    assert completed.status_code == 200, completed.text
    assert completed.json()["setup_required"] is False
    assert client.cookies.get(COOKIE_NAME)
    assert client.cookies.get(CSRF_COOKIE_NAME)
    assert token_path.exists() is False

    after = client.get("/api/auth/status").json()
    assert after["authenticated"] is True
    assert after["needs_bootstrap"] is False
    assert after["setup_required"] is False
    assert client.get("/api/tracks").status_code == 200

    # A restart after completion must not expose provisioning again.
    restarted = create_app(cfg)
    assert restarted.state.setup_token is None
    restarted_client = TestClient(restarted)
    assert restarted_client.get("/api/auth/status").json()["setup_required"] is False
    reuse = restarted_client.post("/api/setup/complete", json={
        "token": token, "username": "Other", "password": "other-password-9",
        "start_scan": False,
    })
    assert reuse.status_code == 409
    assert restarted_client.post("/api/auth/bootstrap", json={
        "token": token, "username": "Other", "password": "other-password-9",
    }).status_code == 409


def test_setup_token_is_available_in_logs_without_api_exposure(station_library, caplog):
    import logging
    cfg = replace(station_library, auth_required=True)
    caplog.set_level(logging.INFO, logger="djt.setup")
    app = create_app(cfg)
    token = app.state.setup_token
    assert token
    assert f"initial_setup_token={token}" in caplog.text
    client = TestClient(app)
    status = client.get("/api/setup/status")
    assert status.status_code == 200
    assert token not in status.text
    assert token not in client.get("/api/auth/status").text


def test_restart_during_setup_reuses_the_same_token(station_library):
    cfg = replace(station_library, auth_required=True)
    first = create_app(cfg)
    token = first.state.setup_token
    second = create_app(cfg)
    assert second.state.setup_token == token
    client = TestClient(second)
    assert client.get("/api/setup/status").json()["setup_required"] is True
    response = client.post("/api/setup/complete", json={
        "token": token, "username": ADMIN, "password": ADMIN_PASSWORD,
        "start_scan": False,
    })
    assert response.status_code == 200, response.text
    third = create_app(cfg)
    assert third.state.setup_token is None


def test_existing_administrator_installation_bypasses_setup(station_library):
    cfg = replace(station_library, auth_required=True)
    first = TestClient(create_app(cfg))
    _bootstrap(first)
    restarted = create_app(cfg)
    assert restarted.state.setup_token is None
    client = TestClient(restarted)
    status = client.get("/api/auth/status").json()
    assert status["needs_bootstrap"] is False
    assert status["setup_required"] is False
    assert not (Path(cfg.data_dir) / setup.TOKEN_FILE).exists()


def test_invalid_setup_tokens_are_rate_limited(station_library):
    cfg = replace(
        station_library, auth_required=True,
        bootstrap_max_attempts=2, bootstrap_window_seconds=120,
    )
    client = TestClient(create_app(cfg))
    for _ in range(2):
        response = client.post("/api/setup/complete", json={
            "token": "wrong", "username": ADMIN, "password": ADMIN_PASSWORD,
            "start_scan": False,
        })
        assert response.status_code == 403
    limited = client.post("/api/setup/complete", json={
        "token": "wrong", "username": ADMIN, "password": ADMIN_PASSWORD,
        "start_scan": False,
    })
    assert limited.status_code == 429
    assert limited.headers.get("retry-after")


def test_login_rate_limit_does_not_affect_playback(station_library):
    cfg = replace(
        station_library, auth_required=True,
        login_max_attempts=2, login_window_seconds=120,
    )
    app = create_app(cfg)
    admin = TestClient(app)
    _bootstrap(admin)
    attacker = TestClient(app)
    for _ in range(2):
        assert attacker.post("/api/auth/login", json={
            "username": ADMIN, "password": "wrong-password",
        }).status_code == 401
    blocked = attacker.post("/api/auth/login", json={
        "username": ADMIN, "password": "wrong-password",
    })
    assert blocked.status_code == 429
    # The already-authenticated playback client is untouched.
    assert admin.get("/api/tracks").status_code == 200
    assert admin.get("/api/health").status_code == 200


def test_browser_csrf_header_and_origin_checks(station_library):
    cfg = replace(station_library, auth_required=True)
    client = TestClient(create_app(cfg))
    _bootstrap(client)
    csrf = client.cookies.get(CSRF_COOKIE_NAME)
    assert csrf
    headers = {"Origin": "http://testserver"}

    missing = client.post("/api/stations", headers=headers, json={
        "name": "CSRF Rock", "description": "80s rock",
    })
    assert missing.status_code == 403
    assert "CSRF" in missing.json()["detail"]
    cross = client.post("/api/stations", headers={
        "Origin": "https://evil.example",
        "X-CSRF-Token": csrf,
    }, json={"name": "Evil", "description": "rock"})
    assert cross.status_code == 403
    allowed = client.post("/api/stations", headers={
        **headers, "X-CSRF-Token": csrf,
    }, json={"name": "CSRF Rock", "description": "80s rock"})
    assert allowed.status_code == 201, allowed.text
    # Native clients do not send browser Origin/Referer headers.
    native = client.post("/api/stations", json={
        "name": "Native Rock", "description": "90s rock",
    })
    assert native.status_code == 201, native.text

    logout = client.post("/api/auth/logout", headers=headers)
    assert logout.status_code == 403
    assert client.post("/api/auth/logout", headers={
        **headers, "X-CSRF-Token": csrf,
    }).status_code == 200


def test_per_user_session_ownership_and_admin_monitoring(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    admin = TestClient(app)
    _bootstrap(admin)
    _add_listener(admin, "ListenerOne", "listener-one-9")
    _add_listener(admin, "ListenerTwo", "listener-two-9")
    tracks = admin.get("/api/tracks", params={"limit": 2}).json()["items"]
    assert len(tracks) >= 2

    one = TestClient(app)
    two = TestClient(app)
    _login(one, "ListenerOne", "listener-one-9")
    _login(two, "ListenerTwo", "listener-two-9")
    session_one = one.post("/api/sessions", json={
        "name": "DJ-T iOS · ListenerOne · iPad · vendor",
    })
    assert session_one.status_code == 201, session_one.text
    sid = session_one.json()["id"]
    token = session_one.json()["token"]
    assert token

    other = two.get(f"/api/sessions/{sid}")
    assert other.status_code == 403
    assert two.post(f"/api/sessions/{sid}/queue", json={
        "track_uid": tracks[0]["uid"], "replace": True,
    }).status_code == 403
    assert two.post(f"/api/sessions/{sid}/complete", json={"item_id": 1}).status_code == 403

    # Same stable name does not let another account reclaim the session.
    second = two.post("/api/sessions", json={
        "name": "DJ-T iOS · ListenerOne · iPad · vendor",
    }).json()
    assert second["id"] != sid

    own = one.get(f"/api/sessions/{sid}").json()
    assert own["token"] == token
    queued = one.post(f"/api/sessions/{sid}/queue", json={
        "track_uid": tracks[0]["uid"], "replace": True,
    })
    assert queued.status_code == 200, queued.text
    first_claim = one.post(f"/api/sessions/{sid}/claim").json()
    second_claim = one.post(f"/api/sessions/{sid}/claim").json()
    assert first_claim["current"]["item_id"] == second_claim["current"]["item_id"]
    item_id = first_claim["current"]["item_id"]
    assert one.post(f"/api/sessions/{sid}/complete", json={
        "item_id": item_id,
    }).status_code == 200
    assert one.post(f"/api/sessions/{sid}/complete", json={
        "item_id": item_id,
    }).status_code == 200

    admin_view = admin.get(f"/api/sessions/{sid}")
    assert admin_view.status_code == 200
    assert "token" not in admin_view.json()
    monitor = admin.get("/api/admin/streamers")
    assert monitor.status_code == 200
    assert "token" not in monitor.text

    # The station itself remains shared and usable by a different account.
    station = admin.post("/api/stations", json={
        "name": "Shared Session Station", "description": "90s rock",
    })
    assert station.status_code == 201, station.text
    station_id = station.json()["id"]
    sid_two = second["id"]
    assert two.post(f"/api/sessions/{sid_two}/station", json={
        "station_id": station_id,
    }).status_code == 200


def test_legacy_unowned_session_is_adopted_on_first_authenticated_access(station_library):
    legacy_cfg = replace(station_library, auth_required=False)
    legacy_app = create_app(legacy_cfg)
    with TestClient(legacy_app) as legacy:
        legacy_id = legacy.post("/api/sessions", json={
            "name": "DJ-T iOS · LegacyListener · iPad · vendor",
        }).json()["id"]

    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    admin = TestClient(app)
    _bootstrap(admin)
    _add_listener(admin, "LegacyListener", "legacy-listener-9")
    listener = TestClient(app)
    _login(listener, "LegacyListener", "legacy-listener-9")
    preserved = listener.get(f"/api/sessions/{legacy_id}")
    assert preserved.status_code == 200
    assert preserved.json()["name"] == "DJ-T iOS · LegacyListener · iPad · vendor"
    assert preserved.json().get("token")
    conn = connect(cfg.db_path)
    try:
        owner = conn.execute("SELECT user_id FROM sessions WHERE id=?", (legacy_id,)).fetchone()[0]
        assert owner is not None
    finally:
        conn.close()
    # A second account cannot take it after adoption.
    _add_listener(admin, "SecondListener", "second-listener-9")
    other = TestClient(app)
    _login(other, "SecondListener", "second-listener-9")
    assert other.get(f"/api/sessions/{legacy_id}").status_code == 403


def test_env_managed_ai_fields_are_identified_and_saves_are_not_misleading(
    station_library, monkeypatch,
):
    monkeypatch.setenv("DJT_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("DJT_LLM_KEY_FILE", str(station_library.data_dir / "llm.key"))
    cfg = replace(station_library, auth_required=True)
    client = TestClient(create_app(cfg))
    _bootstrap(client)
    state = client.get("/api/admin/ai/settings").json()
    assert "llm.provider" in state["managed"]
    assert "llm.key_file" in state["managed"]
    rejected = client.put("/api/admin/ai/settings", json={
        "llm": {"provider": "openai_compatible"},
    })
    assert rejected.status_code == 409
    assert "environment" in rejected.json()["detail"].lower()
    accepted = client.put("/api/admin/ai/settings", json={
        "llm": {"provider": "ollama"},
        "persona": {"dj_name": "Night Shift"},
    })
    assert accepted.status_code == 200, accepted.text
    credential = client.post("/api/admin/ai/credential", json={
        "target": "llm", "api_key": "not-allowed-here",
    })
    assert credential.status_code == 409


def test_setup_and_csrf_assets_are_present(station_client):
    page = station_client.get("/")
    assert page.status_code == 200
    assert 'id="setup-token"' in page.text
    assert 'id="setup-library"' in page.text
    js = station_client.get("/static/app.js")
    assert js.status_code == 200
    assert "/api/setup/complete" in js.text
    assert "X-CSRF-Token" in js.text
    assert "markAIManaged" in js.text


def test_setup_can_start_background_indexing(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    calls = []
    app.state.scans.start = lambda **kwargs: calls.append(kwargs) or {"running": True}
    client = TestClient(app)
    response = client.post("/api/setup/complete", json={
        "token": _token(client), "username": ADMIN, "password": ADMIN_PASSWORD,
        "start_scan": True,
    })
    assert response.status_code == 200, response.text
    assert response.json()["scan_started"] is True
    assert calls and calls[0].get("full") is False


def test_two_authenticated_users_have_independent_playback(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    admin = TestClient(app)
    _bootstrap(admin)
    _add_listener(admin, "FirstUser", "first-user-pass-9")
    _add_listener(admin, "SecondUser", "second-user-pass-9")
    tracks = admin.get("/api/tracks", params={"limit": 2}).json()["items"]
    first = TestClient(app)
    second = TestClient(app)
    _login(first, "FirstUser", "first-user-pass-9")
    _login(second, "SecondUser", "second-user-pass-9")
    first_session = first.post("/api/sessions", json={
        "name": "DJ-T iOS · FirstUser · iPhone · vendor",
    }).json()
    second_session = second.post("/api/sessions", json={
        "name": "DJ-T iOS · SecondUser · iPad · vendor",
    }).json()
    assert first_session["id"] != second_session["id"]
    assert first.post(f"/api/sessions/{first_session['id']}/queue", json={
        "track_uid": tracks[0]["uid"], "replace": True,
    }).status_code == 200
    assert second.post(f"/api/sessions/{second_session['id']}/queue", json={
        "track_uid": tracks[1]["uid"], "replace": True,
    }).status_code == 200
    first_claim = first.post(f"/api/sessions/{first_session['id']}/claim").json()
    second_claim = second.post(f"/api/sessions/{second_session['id']}/claim").json()
    assert first_claim["current"]["item_id"] != second_claim["current"]["item_id"]
    assert first_claim["current"]["title"] != second_claim["current"]["title"]
    # Repeating a claim recovers the same in-flight item instead of advancing.
    repeated = first.post(f"/api/sessions/{first_session['id']}/claim").json()
    assert repeated["current"]["item_id"] == first_claim["current"]["item_id"]
    # Completing the first user's item does not move the second user's session.
    first.post(f"/api/sessions/{first_session['id']}/complete", json={
        "item_id": first_claim["current"]["item_id"],
    })
    second_state = second.get(f"/api/sessions/{second_session['id']}").json()
    assert second_state["current"]["item_id"] == second_claim["current"]["item_id"]


def test_native_style_stable_name_reuses_owner_session_without_origin(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    admin = TestClient(app)
    _bootstrap(admin)
    name = "DJ-T iOS · Admin · iPhone · vendor"
    first = admin.post("/api/sessions", json={"name": name})
    assert first.status_code == 201, first.text
    first_payload = first.json()
    assert admin.post(f"/api/sessions/{first_payload['id']}/stop").status_code == 200
    second = admin.post("/api/sessions", json={"name": name})
    assert second.status_code == 201
    assert second.json()["id"] == first_payload["id"]
    assert second.json()["token"] == first_payload["token"]
    # No Origin/Referer headers: native login and playback remain compatible.
    assert admin.get(f"/api/sessions/{first_payload['id']}").status_code == 200


def test_schema_12_upgrade_keeps_admin_and_existing_session(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    admin = TestClient(app)
    _bootstrap(admin)
    created = admin.post("/api/sessions", json={"name": "Upgrade kitchen"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    conn = connect(cfg.db_path)
    try:
        conn.execute("DROP INDEX IF EXISTS idx_sessions_user")
        conn.execute("ALTER TABLE sessions DROP COLUMN user_id")
        conn.execute("UPDATE meta SET value='12' WHERE key='schema_version'")
    finally:
        conn.close()
    from app.db import init_db
    init_db(cfg.db_path)
    upgraded = create_app(cfg)
    assert upgraded.state.setup_token is None
    client = TestClient(upgraded)
    assert client.post("/api/auth/login", json={
        "username": ADMIN, "password": ADMIN_PASSWORD,
    }).status_code == 200
    preserved = client.get(f"/api/sessions/{session_id}")
    assert preserved.status_code == 200
    assert preserved.json()["name"] == "Upgrade kitchen"
    assert client.get("/api/auth/status").json()["needs_bootstrap"] is False
