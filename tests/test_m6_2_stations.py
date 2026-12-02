from __future__ import annotations

from dataclasses import replace

from fastapi.testclient import TestClient

from app import commentary, sessions, stations
from app.db import connect
from app.main import create_app


def _station(conn, description, **kwargs):
    return stations.create_station(conn, description=description, **kwargs)


def test_multi_decade_pop_keeps_all_three_decades_and_names_them(station_library):
    conn = connect(station_library.db_path)
    try:
        parsed = stations.parse_profile(conn, description="70s, 80s and 90s pop")
        assert parsed["profile"]["year_ranges"] == [
            [1970, 1979], [1980, 1989], [1990, 1999],
        ]
        assert parsed["name"] == "70s, 80s & 90s Pop"
        assert parsed["profile"]["families"] == ["pop"]
    finally:
        conn.close()


def test_create_and_play_uses_the_interpreted_station(station_library):
    client = TestClient(create_app(station_library))
    session = client.post("/api/sessions", json={"name": "Create & Play"}).json()
    response = client.post(
        f"/api/sessions/{session['id']}/station/create",
        json={"description": "90s, 2000s and 2010s pop", "discovery": 0},
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    station = payload["station"]
    assert station["name"] == "90s, 2000s & 2010s Pop"
    assert station["year_ranges"] == [[1990, 1999], [2000, 2009], [2010, 2019]]
    assert station["criteria"]["discovery"] == 0
    assert station["criteria"]["genres"] == ["Pop"]
    assert payload["session"]["station"]["id"] == station["id"]
    assert len(payload["session"]["queue"]) > 0

    claimed = client.post(f"/api/sessions/{session['id']}/claim").json()
    assert claimed["current"]["kind"] == "music"
    assert claimed["current"]["genre_family"] in {"pop", "soul", "rnb"}


def test_natural_language_edit_changes_future_selection_without_replacing_queue(
    station_library,
):
    conn = connect(station_library.db_path)
    try:
        # Give the test catalog an 80s selection while keeping the station's
        # original 90s queue intact.
        conn.execute("UPDATE tracks SET year=1985 WHERE artist='Beta Rock'")
        conn.commit()
        station = _station(conn, "90s rock", discovery=0)
        sid = sessions.create_session(conn, "edit-device")["id"]
        stations.start_station(conn, sid, station["id"])
        current = sessions.claim_next(conn, sid)
        assert current is not None
        before_current = current["item_id"]
        before_queue = [
            row["id"] for row in conn.execute(
                "SELECT id FROM queue_items WHERE session_id=? AND status='queued' ORDER BY position",
                (sid,),
            ).fetchall()
        ]

        refined = stations.refine_station(
            conn, station["id"], "more 80s, less 90s", discovery=0,
        )
        assert refined["year_ranges"] == [[1980, 1989]]
        assert refined["intent"]["exclude_years"] == [[1990, 1999]]
        playlist = stations.playlist(conn, stations.station_row(conn, station["id"]), 64)
        assert playlist["count"] > 0
        assert all(item["year"] is None or 1980 <= item["year"] <= 1989
                   for item in playlist["items"])

        after = sessions.state(conn, sid)
        assert after["current"]["item_id"] == before_current
        assert [
            item["item_id"] for item in after["queue"] if item["status"] == "queued"
        ] == before_queue
    finally:
        conn.close()


def test_artist_relationships_and_explicit_exclusions(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "Music like Alpha Rock without Beta Rock")
        assert station["criteria"]["artists"] == ["Alpha Rock"]
        assert "Beta Rock" not in station["criteria"]["related_artists"]
        assert "Beta Rock" in station["criteria"]["exclude_artists"]
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 64)
        assert result["count"] > 0
        assert all(item["artist"] != "Beta Rock" for item in result["items"])
    finally:
        conn.close()


def test_work_safe_requires_explicit_preference_and_strict_excludes_unknown(
    station_library,
):
    conn = connect(station_library.db_path)
    try:
        # Wording such as "clean" or "for the shop" must not silently claim
        # that a station is work-safe.
        station = _station(conn, "clean music for the shop")
        assert station["work_safe"] == "off"

        strict = stations.update_station(conn, station["id"], work_safe="strict")
        assert strict["work_safe"] == "strict"
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 64)
        assert result["count"] > 0
        assert all(item["safety_status"] == "safe" for item in result["items"])
    finally:
        conn.close()


def test_holiday_and_non_song_content_are_hard_excluded(station_library):
    conn = connect(station_library.db_path)
    try:
        conn.execute(
            "UPDATE tracks SET genre='Christmas', genre_family='holiday', "
            "genre_family2=NULL, subgenre=NULL WHERE artist='Eta Folk'"
        )
        ids = [row["id"] for row in conn.execute(
            "SELECT id FROM tracks WHERE artist='Alpha Rock' ORDER BY id LIMIT 3"
        ).fetchall()]
        conn.execute(
            "UPDATE tracks SET title='Skit', duration=20, genre_family='other', "
            "genre_family2=NULL, genre='' WHERE id=?", (ids[0],),
        )
        conn.execute(
            "UPDATE tracks SET title='Intro', duration=30, genre_family='other', "
            "genre_family2=NULL, genre='' WHERE id=?", (ids[1],),
        )
        conn.execute(
            "UPDATE tracks SET title='Intro', duration=180, genre_family='rock', "
            "genre_family2=NULL, genre='Rock' WHERE id=?", (ids[2],),
        )
        conn.commit()
        station = _station(conn, "music")
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 200)
        titles = {(item["title"], item["duration"]) for item in result["items"]}
        assert ("Skit", 20.0) not in titles
        assert ("Intro", 30.0) not in titles
        assert ("Intro", 180.0) in titles
        assert all(item.get("genre_family") != "holiday" for item in result["items"])
    finally:
        conn.close()


def test_discovery_defaults_off_and_dj_context_uses_station_identity(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "70s, 80s and 90s pop")
        assert station["discovery"] == 0
        sid = sessions.create_session(conn, "dj-identity")["id"]
        stations.start_station(conn, sid, station["id"])
        context = commentary.build_context(conn, sid, "dj", station_library)
        assert context["station"] == "70s, 80s & 90s Pop"
        assert context["station_years"] == [[1970, 1979], [1980, 1989], [1990, 1999]]
        assert context["station_identity"] == ["Pop"]
    finally:
        conn.close()


def test_refine_api_is_shared_and_keeps_existing_station(station_library):
    client = TestClient(create_app(station_library))
    created = client.post(
        "/api/stations", json={"description": "90s rock", "discovery": 0},
    )
    assert created.status_code == 201, created.text
    station_id = created.json()["id"]
    refined = client.post(
        f"/api/stations/{station_id}/refine",
        json={"request": "Make this heavier", "discovery": 0},
    )
    assert refined.status_code == 200, refined.text
    payload = refined.json()
    assert payload["id"] == station_id
    assert payload["energy_min"] is not None
    assert payload["criteria"]["energy_min"] == payload["energy_min"]
    assert client.get(f"/api/stations/{station_id}").json()["id"] == station_id


def test_switching_stations_preserves_each_parked_queue(station_library):
    conn = connect(station_library.db_path)
    try:
        first = _station(conn, "90s rock", discovery=0)
        second = _station(conn, "2000s pop", discovery=0)
        sid = sessions.create_session(conn, "station-switch")["id"]
        stations.start_station(conn, sid, first["id"])
        claimed = sessions.claim_next(conn, sid)
        assert claimed is not None
        first_queue = [
            item["uid"] for item in sessions.state(conn, sid)["queue"]
            if item["status"] == "queued"
        ]
        assert first_queue

        stations.start_station(conn, sid, second["id"])
        assert sessions.state(conn, sid)["station"]["id"] == second["id"]
        stations.start_station(conn, sid, first["id"])
        restored = [
            item["uid"] for item in sessions.state(conn, sid)["queue"]
            if item["status"] == "queued"
        ]
        assert set(first_queue).issubset(set(restored))
    finally:
        conn.close()


def test_authenticated_listener_can_refine_a_shared_station(station_library):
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
    created = admin.post("/api/stations", json={"description": "90s rock"})
    assert created.status_code == 201, created.text
    station_id = created.json()["id"]

    listener = TestClient(app)
    assert listener.post("/api/auth/login", json={
        "username": "Listener", "password": "listener-pass-9",
    }).status_code == 200
    refined = listener.post(
        f"/api/stations/{station_id}/refine",
        json={"request": "Remove rap entirely"},
    )
    assert refined.status_code == 200, refined.text
    assert "Hip-hop" in refined.json()["exclude_families"]
    admin_view = admin.get(f"/api/stations/{station_id}").json()
    assert "Hip-hop" in admin_view["exclude_families"]


def test_multi_artist_request_preserves_all_references_and_uses_composite_name(
    station_library,
):
    conn = connect(station_library.db_path)
    try:
        station = _station(
            conn, "Heavy music like Alpha Rock, Sevendust and Beta Rock",
        )
        criteria = station["criteria"]
        assert criteria["requested_artists"] == ["Alpha Rock", "Sevendust", "Beta Rock"]
        assert criteria["unmatched_artists"] == ["Sevendust"]
        assert criteria["artist_status"] == {
            "Alpha Rock": "library",
            "Sevendust": "not_in_library",
            "Beta Rock": "library",
        }
        assert criteria["artists"] == ["Alpha Rock", "Beta Rock"]
        assert station["name"] != "Alpha Rock Radio"
        assert "Heavy" in station["name"]
    finally:
        conn.close()
