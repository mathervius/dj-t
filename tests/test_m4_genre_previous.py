from __future__ import annotations

from app import sessions, stations
from app.db import connect


def _saved_ids(client):
    return {item["id"] for item in client.get("/api/stations").json()["items"]}


def _start_station(client, sid, description, **kwargs):
    station = client.post(
        "/api/stations", json={"description": description, **kwargs},
    )
    assert station.status_code == 201, station.text
    body = station.json()
    started = client.post(
        f"/api/sessions/{sid}/station", json={"station_id": body["id"]},
    )
    assert started.status_code == 200, started.text
    return body, started.json()


def test_play_genre_replaces_only_that_sessions_active_station(station_client):
    client = station_client
    first = client.post("/api/sessions", json={"name": "first"}).json()
    second = client.post("/api/sessions", json={"name": "second"}).json()
    saved, started = _start_station(client, first["id"], "90s punk rock")
    before = _saved_ids(client)
    assert started["station"]["id"] == saved["id"]
    assert started["queue"]

    # Starting a genre replaces the first listener's active queue...
    genre = client.post(
        f"/api/sessions/{first['id']}/genre",
        json={"genre": "Pop", "discovery": 0, "work_safe": "off"},
    )
    assert genre.status_code == 200, genre.text
    state = genre.json()
    assert state["station"]["description"] == "Pop"
    assert state["station"]["id"] != saved["id"]
    assert state["station"]["ephemeral"] is True
    assert state["queue"]
    assert all(item["artist"] == "Gamma Pop" for item in state["queue"])
    assert all((item.get("genre") or "").lower() == "pop" for item in state["queue"])
    assert state["current"] is None

    # ...without adding to saved stations or touching another session.
    assert _saved_ids(client) == before
    other = client.get(f"/api/sessions/{second['id']}").json()
    assert other["station"] is None
    first_state = client.get(f"/api/sessions/{first['id']}").json()
    assert first_state["station"]["id"] == state["station"]["id"]

    claimed = client.post(f"/api/sessions/{first['id']}/claim").json()
    assert claimed["current"]["artist"] == "Gamma Pop"
    assert claimed["station"]["id"] == state["station"]["id"]
    completed = client.post(
        f"/api/sessions/{first['id']}/complete",
        json={"item_id": claimed["current"]["item_id"]},
    )
    assert completed.status_code == 200
    next_state = client.post(f"/api/sessions/{first['id']}/claim").json()
    assert next_state["current"]["artist"] == "Gamma Pop"
    assert next_state["station"]["id"] == state["station"]["id"]


def test_play_genre_inherits_current_policy_and_reuses_hidden_station(station_client):
    client = station_client
    session = client.post("/api/sessions", json={"name": "policy"}).json()
    saved = client.post(
        "/api/stations",
        json={"description": "rock", "discovery": 2, "work_safe": "strict"},
    ).json()
    started = client.post(
        f"/api/sessions/{session['id']}/station", json={"station_id": saved["id"]},
    )
    assert started.status_code == 200
    before = _saved_ids(client)

    first = client.post(
        f"/api/sessions/{session['id']}/genre", json={"genre": "Pop"},
    )
    assert first.status_code == 200, first.text
    first_state = first.json()
    assert first_state["station"]["discovery"] == 2
    assert first_state["station"]["work_safe"] == "strict"
    station_id = first_state["station"]["id"]

    second = client.post(
        f"/api/sessions/{session['id']}/genre", json={"genre": "Pop"},
    )
    assert second.status_code == 200, second.text
    assert second.json()["station"]["id"] == station_id
    assert _saved_ids(client) == before


def test_individual_track_keeps_station_and_up_next_context(station_client):
    client = station_client
    session = client.post("/api/sessions", json={"name": "preview"}).json()
    saved, _ = _start_station(client, session["id"], "Pop")
    claimed = client.post(f"/api/sessions/{session['id']}/claim").json()
    assert claimed["current"]["artist"] == "Gamma Pop"

    track = client.get(
        "/api/tracks", params={"artist": "Alpha Rock"},
    ).json()["items"][0]
    state = client.post(
        f"/api/sessions/{session['id']}/queue",
        json={"track_uid": track["uid"], "replace": True},
    ).json()
    assert state["station"]["id"] == saved["id"]
    current = client.post(f"/api/sessions/{session['id']}/claim").json()
    assert current["current"]["title"] == track["title"]
    assert current["station"]["id"] == saved["id"]
    assert current["queue"]
    assert all(item.get("station_id") in (None, saved["id"]) for item in current["queue"])


def test_previous_track_uses_history_and_keeps_queue(station_client):
    client = station_client
    session = client.post("/api/sessions", json={"name": "previous"}).json()
    tracks = client.get("/api/tracks", params={"q": "Alpha Rock Track"}).json()["items"]
    first, second = tracks[0], tracks[1]
    client.post(
        f"/api/sessions/{session['id']}/queue",
        json={"track_uid": first["uid"], "replace": True},
    )
    claimed = client.post(f"/api/sessions/{session['id']}/claim").json()["current"]
    assert claimed["title"] == first["title"]
    client.post(
        f"/api/sessions/{session['id']}/complete",
        json={"item_id": claimed["item_id"]},
    )
    client.post(
        f"/api/sessions/{session['id']}/queue",
        json={"track_uid": second["uid"], "replace": True},
    )
    current = client.post(f"/api/sessions/{session['id']}/claim").json()["current"]
    assert current["title"] == second["title"]

    previous = client.post(f"/api/sessions/{session['id']}/previous")
    assert previous.status_code == 200, previous.text
    body = previous.json()
    assert body["previous"] is True
    assert body["current"]["title"] == first["title"]
    assert any(item["title"] == first["title"] or item["status"] == "queued"
               for item in body["queue"])


def test_previous_without_history_is_a_safe_noop(station_client):
    client = station_client
    session = client.post("/api/sessions", json={"name": "no-history"}).json()
    track = client.get(
        "/api/tracks", params={"artist": "Alpha Rock"},
    ).json()["items"][0]
    client.post(
        f"/api/sessions/{session['id']}/queue",
        json={"track_uid": track["uid"], "replace": True},
    )
    claimed = client.post(f"/api/sessions/{session['id']}/claim").json()["current"]
    before = client.get(f"/api/sessions/{session['id']}").json()
    result = client.post(f"/api/sessions/{session['id']}/previous")
    assert result.status_code == 200
    assert result.json()["previous"] is False
    assert result.json()["current"]["item_id"] == claimed["item_id"]
    assert result.json()["position_seconds"] == before["position_seconds"]


def test_genre_api_rejects_unknown_genre(station_client):
    client = station_client
    session = client.post("/api/sessions", json={"name": "bad-genre"}).json()
    before = _saved_ids(client)
    result = client.post(
        f"/api/sessions/{session['id']}/genre", json={"genre": "Not A Genre"},
    )
    assert result.status_code == 400
    assert _saved_ids(client) == before
    assert client.get("/api/sessions/999999").status_code == 404


def test_genre_session_survives_recovery(station_library):
    conn = connect(station_library.db_path)
    try:
        sid = sessions.create_session(conn, "genre-recovery")["id"]
        station = stations.start_genre_station(conn, sid, "Pop")
        claimed = sessions.claim_next(conn, sid)
        assert claimed is not None
        conn.execute("UPDATE sessions SET state='playing' WHERE id=?", (sid,))
        sessions.recover_sessions(conn)
        state = sessions.state(conn, sid)
        assert state["state"] == "paused"
        assert state["station"]["id"] == station["id"]
        assert state["station"]["ephemeral"] is True
        assert state["current"]["item_id"] == claimed["item_id"]
        assert all((item.get("genre_family") or "") == "pop" for item in state["queue"])
    finally:
        conn.close()
