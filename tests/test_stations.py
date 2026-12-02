from __future__ import annotations

import time
from dataclasses import replace

from fastapi.testclient import TestClient

from app import sessions, stations
from app.db import connect
from app.main import create_app


def _create(conn, **kwargs) -> dict:
    return stations.create_station(conn, **kwargs)


def test_artist_genre_mood_and_mixed_parsing(station_library):
    conn = connect(station_library.db_path)
    try:
        artist = stations.parse_profile(conn, description="Alpha Rock")
        assert artist["profile"]["artists"] == ["Alpha Rock"]
        assert artist["seed_type"] == "artist"
        assert "punk" in artist["profile"]["families"]
        assert "Beta Rock" in artist["profile"]["related_artists"]
        assert artist["discovery"] == 0

        genre = stations.parse_profile(conn, description="90s punk rock")
        assert genre["seed_type"] == "genre"
        assert genre["profile"]["year_min"] == 1990
        assert genre["profile"]["year_max"] == 1999
        assert {"punk", "rock"} <= set(genre["profile"]["families"])
        assert genre["discovery"] == 0

        mood = stations.parse_profile(conn, description="chill evening")
        assert "chill" in mood["profile"]["moods"]
        assert {"electronic", "jazz", "soul"} & set(mood["profile"]["families"])
        assert mood["discovery"] == 0

        mixed = stations.parse_profile(
            conn, description="upbeat 90s rock workout without rap"
        )
        assert "workout" in mixed["profile"]["moods"]
        assert "hiphop" in mixed["profile"]["exclude_families"]
        assert "hiphop" not in mixed["profile"]["families"]
        assert mixed["profile"]["year_min"] == 1990

        clean = stations.parse_profile(conn, description="clean 90s rock")
        assert clean["work_safe"] == "off"

        deep = stations.parse_profile(conn, description="deep cuts 90s rock")
        assert deep["discovery"] == 2
    finally:
        conn.close()


def test_station_persistence_and_edit(station_library):
    conn = connect(station_library.db_path)
    try:
        created = _create(conn, name="My Rock", description="90s rock")
        sid = created["id"]
        assert created["name"] == "My Rock"
        assert created["safety"]["total"] > 0
        assert created["safety"]["policies"]["strict"]["excluded"] >= 1

        updated = stations.update_station(
            conn, sid, discovery=2, work_safe="strict"
        )
        assert updated["discovery"] == 2
        assert updated["work_safe"] == "strict"

        loaded = stations.station_payload(
            conn, stations.station_row(conn, sid), include_safety=True
        )
        assert loaded["name"] == "My Rock"
        assert loaded["discovery"] == 2

        stations.delete_station(conn, sid)
        assert stations.station_row(conn, sid) is None
    finally:
        conn.close()


def test_playlist_50_unique_and_no_repetition(station_library):
    conn = connect(station_library.db_path)
    try:
        broad = _create(conn, description="music")
        result = stations.playlist(conn, stations.station_row(conn, broad["id"]), 50)
        assert result["count"] == 50
        uids = [item["uid"] for item in result["items"]]
        assert len(uids) == len(set(uids)) == 50
        artists = [item["artist"] for item in result["items"]]
        for index in range(2, len(artists)):
            assert artists[index] != artists[index - 1]
            assert artists[index] != artists[index - 2]
        assert result["summary"]["unique_tracks"] == 50
        assert result["summary"]["selection_ms"] < 5000
    finally:
        conn.close()


def test_genre_purity_and_discovery_boundaries(station_library):
    conn = connect(station_library.db_path)
    try:
        rock = _create(conn, description="rock", discovery=0)
        playlist = stations.playlist(conn, stations.station_row(conn, rock["id"]), 50)
        assert playlist["count"] >= 10
        for item in playlist["items"]:
            families = {item.get("genre_family"), item.get("genre_family2")}
            assert "rock" in families
        assert playlist["summary"]["core_share"] == 1.0

        wide = _create(conn, description="rock", discovery=3)
        wide_playlist = stations.playlist(conn, stations.station_row(conn, wide["id"]), 50)
        families = set(wide_playlist["summary"]["families"])
        assert families - {"rock"}
        assert "hiphop" not in families
        assert "jazz" not in families

        without_metal = _create(conn, description="rock without metal")
        excluded = stations.playlist(
            conn, stations.station_row(conn, without_metal["id"]), 50
        )
        for item in excluded["items"]:
            assert item.get("genre_family") != "metal"
            assert item.get("genre_family2") != "metal"
    finally:
        conn.close()


def test_era_filter(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _create(conn, description="90s rock", discovery=0)
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 50)
        assert result["count"] >= 4
        for item in result["items"]:
            assert item["year"] is not None
            assert 1990 <= item["year"] <= 1999
    finally:
        conn.close()


def test_work_safe_policies(station_library):
    conn = connect(station_library.db_path)
    try:
        broad = _create(conn, description="music")
        off = stations.playlist(conn, stations.station_row(conn, broad["id"]), 64)
        statuses = [item["safety_status"] for item in off["items"]]
        assert "unsafe" in statuses

        exclude = stations.update_station(
            conn, broad["id"], work_safe="exclude_unsafe"
        )
        assert exclude["work_safe"] == "exclude_unsafe"
        result = stations.playlist(
            conn, stations.station_row(conn, broad["id"]), 64
        )
        assert all(item["safety_status"] != "unsafe" for item in result["items"])
        assert any(item["safety_status"] == "unknown" for item in result["items"])
        assert result["summary"]["warnings"]

        strict = stations.update_station(conn, broad["id"], work_safe="strict")
        assert strict["work_safe"] == "strict"
        result = stations.playlist(
            conn, stations.station_row(conn, broad["id"]), 64
        )
        assert result["items"]
        assert all(item["safety_status"] == "safe" for item in result["items"])

        report = stations.catalog_safety(conn)
        assert report["total"] == 64
        assert report["safe"] > 0
        assert report["unsafe"] > 0
        assert report["unknown"] > 0
        assert report["policies"]["strict"]["included"] == report["safe"]
        assert report["policies"]["exclude_unsafe"]["unknown_included"] == report["unknown"]
    finally:
        conn.close()


def test_station_queue_refill_and_history(station_library):
    conn = connect(station_library.db_path)
    try:
        sid = sessions.create_session(conn, "station-test")["id"]
        station = _create(conn, description="music")
        stations.start_station(conn, sid, station["id"])
        state = sessions.state(conn, sid)
        assert state["station"]["id"] == station["id"]
        assert len(state["queue"]) >= 8

        claimed = sessions.claim_next(conn, sid)
        assert claimed is not None
        item_id = claimed["item_id"]
        sessions.complete(conn, sid, item_id, "played")

        history = conn.execute(
            "SELECT station_id FROM play_history WHERE session_id=? ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        assert history["station_id"] == station["id"]

        # Consume enough that a refill is needed, then top up.
        for _ in range(5):
            item = sessions.claim_next(conn, sid)
            if item:
                sessions.complete(conn, sid, item["item_id"], "played")
        before = conn.execute(
            "SELECT count(*) FROM queue_items WHERE session_id=? AND status='queued'",
            (sid,),
        ).fetchone()[0]
        added = sessions.fill_queue(conn, sid, count=8)
        after = conn.execute(
            "SELECT count(*) FROM queue_items WHERE session_id=? AND status='queued'",
            (sid,),
        ).fetchone()[0]
        assert after >= min(before + added, 8)
    finally:
        conn.close()


def test_metal_station_remains_metal(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _create(conn, description="heavy metal workout", discovery=0)
        assert station["discovery"] == 0
        playlist = stations.playlist(
            conn, stations.station_row(conn, station["id"]), 64
        )
        assert playlist["items"]
        for item in playlist["items"]:
            assert "metal" in {item.get("genre_family"), item.get("genre_family2")}

        sid = sessions.create_session(conn, "metal-queue-test")["id"]
        stations.start_station(conn, sid, station["id"])
        for _ in range(8):
            claimed = sessions.claim_next(conn, sid)
            if claimed is None:
                break
            assert "metal" in {claimed.get("genre_family"), claimed.get("genre_family2")}
            sessions.complete(conn, sid, claimed["item_id"], "played")
        rows = conn.execute(
            "SELECT t.genre_family, t.genre_family2 FROM queue_items qi "
            "JOIN tracks t ON t.id=qi.track_id WHERE qi.session_id=? "
            "AND qi.status IN ('queued','playing')",
            (sid,),
        ).fetchall()
        for row in rows:
            assert "metal" in {row["genre_family"], row["genre_family2"]}
    finally:
        conn.close()


def test_station_switch_cannot_claim_a_previous_stations_queue(station_library):
    conn = connect(station_library.db_path)
    try:
        punk = _create(conn, description="punk rock", discovery=0)
        metal = _create(conn, description="heavy metal", discovery=0)
        sid = sessions.create_session(conn, "cross-station-test")["id"]
        stations.start_station(conn, sid, punk["id"])

        stale_track = conn.execute(
            "SELECT id FROM tracks WHERE artist='Epsilon Metal' LIMIT 1"
        ).fetchone()["id"]
        stale_id = conn.execute(
            "INSERT INTO queue_items(session_id, position, track_id, status, station_id) "
            "VALUES(?,?,?, 'queued', ?)",
            (sid, -100, stale_track, metal["id"]),
        ).lastrowid

        claimed = sessions.claim_next(conn, sid)
        assert claimed is not None
        claimed_row = conn.execute(
            "SELECT station_id FROM queue_items WHERE id=?", (claimed["item_id"],)
        ).fetchone()
        assert claimed_row["station_id"] == punk["id"]
        assert claimed["artist"] != "Epsilon Metal"
        visible_ids = {
            item["item_id"] for item in sessions.state(conn, sid)["queue"]
        }
        assert stale_id not in visible_ids

        playing_id = conn.execute(
            "INSERT INTO queue_items(session_id, position, track_id, status, station_id) "
            "VALUES(?,?,?, 'playing', ?)",
            (sid, -99, stale_track, metal["id"]),
        ).lastrowid
        stations.start_station(conn, sid, punk["id"])
        status = conn.execute(
            "SELECT status FROM queue_items WHERE id=?", (playing_id,)
        ).fetchone()["status"]
        assert status == "skipped"
    finally:
        conn.close()


def test_station_restart_recovery(station_library):
    conn = connect(station_library.db_path)
    try:
        sid = sessions.create_session(conn, "restart-station")["id"]
        station = _create(conn, description="music")
        stations.start_station(conn, sid, station["id"])
        claimed = sessions.claim_next(conn, sid)
        assert claimed is not None
        conn.execute("UPDATE sessions SET state='playing' WHERE id=?", (sid,))

        sessions.recover_sessions(conn)
        state = sessions.state(conn, sid)
        assert state["station"]["id"] == station["id"]
        assert state["state"] == "paused"
        assert state["current"] is not None
        assert len(state["queue"]) >= 1
    finally:
        conn.close()


def test_station_api_flow(station_client, station_library):
    client = station_client
    created = client.post(
        "/api/stations",
        json={"description": "90s punk rock", "name": "API Rock"},
    )
    assert created.status_code == 201, created.text
    station = created.json()
    sid = station["id"]
    assert station["safety"]["total"] > 0

    listed = client.get("/api/stations").json()
    assert any(item["id"] == sid for item in listed["items"])

    detail = client.get(f"/api/stations/{sid}").json()
    assert detail["name"] == "API Rock"
    assert detail["year_min"] == 1990

    playlist = client.get(f"/api/stations/{sid}/playlist", params={"count": 10}).json()
    assert playlist["count"] >= 1
    assert playlist["items"][0]["score"] is not None

    safety = client.get(f"/api/stations/{sid}/safety").json()
    assert safety["total"] > 0
    report = client.get("/api/safety/report").json()
    assert report["total"] == 64

    session = client.post("/api/sessions", json={"name": "api-station"}).json()
    started = client.post(
        f"/api/sessions/{session['id']}/station", json={"station_id": sid}
    )
    assert started.status_code == 200
    assert started.json()["station"]["id"] == sid
    assert len(started.json()["queue"]) >= 1

    left = client.delete(f"/api/sessions/{session['id']}/station")
    assert left.status_code == 200
    assert left.json()["station"] is None

    updated = client.patch(f"/api/stations/{sid}", json={"discovery": 2})
    assert updated.status_code == 200
    assert updated.json()["discovery"] == 2

    admin_app = create_app(replace(station_library, auth_required=True))
    with TestClient(admin_app) as admin:
        assert admin.post("/api/auth/bootstrap", json={
            "username": "Admin", "password": "correct-horse-9",
            "token": admin.app.state.setup_token,
        }).status_code == 200
        deleted = admin.delete(f"/api/stations/{sid}")
        assert deleted.status_code == 204
    assert client.get(f"/api/stations/{sid}").status_code == 404


def test_station_api_validation(station_client):
    client = station_client
    assert client.post("/api/stations", json={}).status_code == 400
    assert client.post(
        "/api/stations", json={"description": "rock", "work_safe": "wrong"}
    ).status_code == 400
    assert client.get("/api/stations/999999").status_code == 404
    assert client.get("/api/stations/999999/playlist").status_code == 404


def test_leave_station_suppresses_autofill(station_library):
    conn = connect(station_library.db_path)
    try:
        sid = sessions.create_session(conn, "leave-test")["id"]
        station = _create(conn, description="music")
        stations.start_station(conn, sid, station["id"])
        claimed = sessions.claim_next(conn, sid)
        assert claimed is not None

        stations.leave_station(conn, sid)
        state = sessions.state(conn, sid)
        assert state["state"] == "idle"
        assert state["station"] is None
        assert state["current"] is None
        assert state["queue"] == []
        # The player must not fall back to M1 similar-genre auto-fill.
        assert sessions.claim_next(conn, sid) is None

        # An explicit manual selection re-enables playback.
        track = conn.execute("SELECT uid FROM tracks LIMIT 1").fetchone()["uid"]
        sessions.enqueue(conn, sid, track, replace=True)
        assert sessions.state(conn, sid)["state"] == "playing"
        assert sessions.claim_next(conn, sid) is not None
    finally:
        conn.close()
