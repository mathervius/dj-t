from __future__ import annotations

from dataclasses import replace

from fastapi.testclient import TestClient

from app.accounts import COOKIE_NAME
from app.main import create_app

ADMIN = "Admin"
PASSWORD = "correct-horse-9"


def test_player_first_shell_has_stations_profile_and_up_next(station_library):
    client = TestClient(create_app(station_library))
    response = client.get("/")
    assert response.status_code == 200
    html = response.text

    # Catalog browsing was removed from the primary UI; its APIs remain.
    assert 'data-view="tracks"' not in html
    assert 'data-view="artists"' not in html
    assert 'id="scan"' not in html
    assert 'id="stats"' not in html

    # Player-first shells expose the station drawer, profile menu and queue.
    assert 'id="station-list"' in html
    assert 'id="station-search"' in html
    assert 'id="station-surprise"' in html
    assert 'id="station-prompt"' in html
    assert 'id="station-create-play"' in html
    assert 'id="station-advanced"' in html
    assert 'id="station-refine"' in html
    assert 'id="station-criteria"' in html
    assert 'id="profile-menu"' in html
    assert 'id="account-modal"' in html
    assert 'id="upnext-panel"' in html
    assert 'id="player-card"' in html
    assert 'id="audio"' in html
    assert 'id="weather-enabled"' in html
    assert 'id="sponsors-enabled"' not in html

    # The versioned shell assets exist and carry the new UI.
    css = client.get("/static/style.css", params={"v": "m6.10.0"})
    assert css.status_code == 200
    assert "(max-width: 800px)" in css.text
    js = client.get("/static/app.js", params={"v": "m6.10.0"})
    assert js.status_code == 200
    assert "/api/stations" in js.text
    assert "renderStationList" in js.text
    assert "/station/create" in js.text
    assert "/refine" in js.text


def test_shared_station_can_be_renamed_then_edited(station_library):
    cfg = replace(station_library, auth_required=True)
    client = TestClient(create_app(cfg))
    resp = client.post("/api/auth/bootstrap", json={
        "username": ADMIN, "password": PASSWORD,
        "token": client.app.state.setup_token,
    })
    assert resp.status_code == 200, resp.text
    created = client.post("/api/stations", json={
        "name": "Kitchen Radio", "description": "90s rock",
    })
    assert created.status_code == 201, created.text
    station_id = created.json()["id"]

    renamed = client.patch(f"/api/stations/{station_id}", json={"name": "Kitchen Rock"})
    assert renamed.status_code == 200, renamed.text
    listed = client.get("/api/stations").json()["items"]
    assert [item["name"] for item in listed] == ["Kitchen Rock"]

    edited = client.patch(f"/api/stations/{station_id}", json={
        "name": "Kitchen Rock", "description": "90s alternative rock",
        "discovery": 2, "work_safe": "exclude_unsafe",
    })
    assert edited.status_code == 200, edited.text
    payload = client.get(f"/api/stations/{station_id}").json()
    assert payload["description"] == "90s alternative rock"
    assert payload["discovery"] == 2
    assert payload["work_safe"] == "exclude_unsafe"


def test_authenticated_user_can_change_own_password(station_library):
    cfg = replace(station_library, auth_required=True)
    app = create_app(cfg)
    client = TestClient(app)
    assert client.post("/api/auth/bootstrap", json={
        "username": ADMIN, "password": PASSWORD,
        "token": client.app.state.setup_token,
    }).status_code == 200

    changed = client.post("/api/auth/password", json={
        "current_password": PASSWORD,
        "new_password": "new-family-password-9",
    })
    assert changed.status_code == 200, changed.text
    # The current device receives a fresh cookie instead of being signed out.
    assert client.cookies.get(COOKIE_NAME)
    assert client.get("/api/auth/status").json()["authenticated"] is True

    fresh = TestClient(app)
    assert fresh.post("/api/auth/login", json={
        "username": ADMIN, "password": PASSWORD,
    }).status_code == 401
    assert fresh.post("/api/auth/login", json={
        "username": ADMIN, "password": "new-family-password-9",
    }).status_code == 200


def test_password_change_rejects_wrong_current_password(station_library):
    cfg = replace(station_library, auth_required=True)
    client = TestClient(create_app(cfg))
    assert client.post("/api/auth/bootstrap", json={
        "username": ADMIN, "password": PASSWORD,
        "token": client.app.state.setup_token,
    }).status_code == 200
    response = client.post("/api/auth/password", json={
        "current_password": "not-the-password",
        "new_password": "new-family-password-9",
    })
    assert response.status_code == 400
    assert client.get("/api/auth/status").json()["authenticated"] is True
