from __future__ import annotations

from fastapi.testclient import TestClient

from app import sessions, stations
from app.db import connect
from app.main import create_app


def _station(conn, description, **kwargs):
    return stations.create_station(conn, description=description, **kwargs)


def _queue_track(conn, session_id: int, station_id: int, track_id: int) -> int:
    position = conn.execute(
        "SELECT COALESCE(MAX(position), 0) + 1 FROM queue_items WHERE session_id=?",
        (session_id,),
    ).fetchone()[0]
    cur = conn.execute(
        """INSERT INTO queue_items(session_id, position, kind, track_id, status, station_id)
           VALUES(?,?, 'music', ?, 'queued', ?)""",
        (session_id, position, track_id, station_id),
    )
    conn.commit()
    return int(cur.lastrowid)


def test_refinement_never_uses_instruction_as_name_and_summary_is_effective(
    station_library,
):
    conn = connect(station_library.db_path)
    try:
        station = _station(
            conn, "1980s and 1990s radio hits", discovery=0, work_safe="off",
        )
        assert station["name"] == "80s & 90s Radio Hits"
        assert station["popularity"]["kind"] == "hits"
        assert station["popularity"]["catalog_supported"] is False  # toy catalog has no matches
        assert "Billboard Hot 100 hits" in station["summary"]
        assert "1980–1999" in station["summary"]
        assert station["knowledge"]["require_verified"] is True
        assert station["knowledge"]["source"] == "billboard_hot_100"
        assert station["knowledge"]["matched_tracks"] == 0

        original_years = station["year_ranges"]
        refined = stations.refine_station(
            conn, station["id"],
            "This needs to only include songs that were radio hits",
        )
        assert refined["name"] == "80s & 90s Radio Hits"
        assert "This needs" not in refined["name"]
        assert "This needs" not in refined["description"]
        assert refined["description"] == refined["summary"]
        assert refined["year_ranges"] == original_years
        assert refined["original_description"] == "1980s and 1990s radio hits"
        assert refined["refinement_history"][-1]["request"].startswith("This needs")

        renamed = stations.update_station(
            conn, station["id"], name="Admin's 80s & 90s Hits",
        )
        assert renamed["name"] == "Admin's 80s & 90s Hits"
        assert renamed["description"] == refined["description"]
        assert renamed["year_ranges"] == original_years
        assert renamed["refinement_history"] == refined["refinement_history"]
    finally:
        conn.close()


def test_api_refinement_and_rename_are_separate(station_client):
    client = station_client
    created = client.post("/api/stations", json={
        "description": "1980s and 1990s radio hits",
        "discovery": 0,
        "work_safe": "off",
    })
    assert created.status_code == 201, created.text
    station = created.json()
    station_id = station["id"]
    years = station["year_ranges"]

    refined = client.post(f"/api/stations/{station_id}/refine", json={
        "request": "This needs to only include songs that were radio hits",
    })
    assert refined.status_code == 200, refined.text
    body = refined.json()
    assert body["name"] == station["name"]
    assert "This needs" not in body["name"]
    assert "This needs" not in body["description"]
    assert body["year_ranges"] == years
    assert body["summary"]

    renamed = client.patch(
        f"/api/stations/{station_id}", json={"name": "80s & 90s Radio Hits"},
    )
    assert renamed.status_code == 200, renamed.text
    renamed_body = renamed.json()
    assert renamed_body["name"] == "80s & 90s Radio Hits"
    assert renamed_body["year_ranges"] == years
    assert renamed_body["description"] == body["description"]


def test_existing_accidental_title_is_flagged_not_auto_renamed(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "1980s and 1990s radio hits", discovery=0)
        bad_name = "This Needs To Only Include Songs That Were Radio Hits"
        conn.execute(
            "UPDATE stations SET name=?, description=? WHERE id=?",
            (
                bad_name,
                "1980s and 1990s radio hits · "
                "This needs to only include songs that were radio hits",
                station["id"],
            ),
        )
        conn.commit()

        payload = stations.station_payload(
            conn, stations.station_row(conn, station["id"]),
        )
        assert payload["name"] == bad_name
        assert payload["name_warning"] is True
        assert payload["suggested_name"] == "80s & 90s Radio Hits"
        assert "This needs" not in payload["summary"]

        refined = stations.refine_station(
            conn, station["id"], "This needs to only include songs that were radio hits",
        )
        assert refined["name"] == bad_name
        assert "This needs" not in refined["description"]
        before_years = refined["year_ranges"]

        session_id = sessions.create_session(conn, "rename-preserves-queue")["id"]
        stations.start_station(conn, session_id, station["id"])
        before_queue = [
            row["id"] for row in conn.execute(
                "SELECT id FROM queue_items WHERE session_id=? AND status='queued' "
                "ORDER BY position",
                (session_id,),
            ).fetchall()
        ]
        corrected = stations.update_station(
            conn, station["id"], name="80s & 90s Radio Hits",
        )
        assert corrected["name"] == "80s & 90s Radio Hits"
        assert corrected["year_ranges"] == before_years
        assert corrected["description"] == refined["description"]
        after_queue = [
            row["id"] for row in conn.execute(
                "SELECT id FROM queue_items WHERE session_id=? AND status='queued' "
                "ORDER BY position",
                (session_id,),
            ).fetchall()
        ]
        assert after_queue == before_queue
    finally:
        conn.close()


def test_work_safe_on_revalidates_pending_queue_and_legacy_is_preserved(
    station_library,
):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "music", work_safe="off", discovery=0)
        session_id = sessions.create_session(conn, "safety-revalidation")["id"]
        stations.start_station(conn, session_id, station["id"])

        unsafe = conn.execute(
            "SELECT id FROM tracks WHERE available=1 AND safety_status='unsafe' LIMIT 1"
        ).fetchone()
        unknown = conn.execute(
            "SELECT id FROM tracks WHERE available=1 AND safety_status='unknown' LIMIT 1"
        ).fetchone()
        assert unsafe is not None and unknown is not None
        unsafe_item = _queue_track(conn, session_id, station["id"], int(unsafe["id"]))
        unknown_item = _queue_track(conn, session_id, station["id"], int(unknown["id"]))

        turned_on = stations.update_station(conn, station["id"], work_safe="strict")
        assert turned_on["work_safe"] == "strict"
        statuses = {
            row["id"]: row["status"]
            for row in conn.execute(
                "SELECT id, status FROM queue_items WHERE id IN (?,?)",
                (unsafe_item, unknown_item),
            ).fetchall()
        }
        assert statuses == {unsafe_item: "rejected", unknown_item: "rejected"}
        queued = conn.execute(
            """SELECT t.safety_status FROM queue_items q JOIN tracks t ON t.id=q.track_id
               WHERE q.session_id=? AND q.status='queued' AND q.kind='music'""",
            (session_id,),
        ).fetchall()
        assert queued
        assert all(row["safety_status"] == "safe" for row in queued)

        legacy = stations.update_station(
            conn, station["id"], work_safe="exclude_unsafe",
        )
        assert legacy["work_safe"] == "exclude_unsafe"
        refined = stations.refine_station(conn, station["id"], "make this heavier")
        assert refined["work_safe"] == "exclude_unsafe"
        assert "Legacy" in refined["safety_policy_label"]
        assert "not fully work-safe" in refined["safety_policy_label"]

        off = stations.update_station(conn, station["id"], work_safe="off")
        assert off["work_safe"] == "off"
    finally:
        conn.close()


def test_discovery_defaults_off_and_refinement_does_not_override_existing(
    station_library,
):
    conn = connect(station_library.db_path)
    try:
        fresh = _station(conn, "1980s and 1990s radio hits")
        assert fresh["discovery"] == 0

        existing = _station(conn, "90s rock", discovery=2)
        refined = stations.refine_station(conn, existing["id"], "radio hits")
        assert refined["discovery"] == 2

        explicit = stations.refine_station(conn, existing["id"], "more discovery")
        assert explicit["discovery"] == 2  # already at the requested level
    finally:
        conn.close()


def test_station_ui_separates_refinement_name_summary_and_safety(station_client):
    html = station_client.get("/").text
    js = station_client.get("/static/app.js").text
    assert 'id="station-refine"' in html
    assert 'id="station-effective-summary"' in html
    assert 'id="station-name-warning"' in html
    assert 'id="station-edit-safe-toggle"' in html
    assert 'id="station-edit-safe"' not in html
    assert 'id="station-safe"' in html
    assert "station.summary || station.description" in js
    assert "Station updated." in js
    assert "Updated “" not in js
    assert "data.station.description" not in js
    assert "name_warning" in js
    assert "Legacy:" in js
    assert "NOW PLAYING · ${station.name}" in js


def test_startup_revalidates_restored_strict_queues(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "music", work_safe="strict", discovery=0)
        session_id = sessions.create_session(conn, "restored-safety")["id"]
        stations.start_station(conn, session_id, station["id"])
        unsafe = conn.execute(
            "SELECT id FROM tracks WHERE available=1 AND safety_status='unsafe' LIMIT 1"
        ).fetchone()
        assert unsafe is not None
        item_id = _queue_track(conn, session_id, station["id"], int(unsafe["id"]))
        conn.execute("UPDATE sessions SET state='playing' WHERE id=?", (session_id,))
        conn.commit()
    finally:
        conn.close()

    # Application boot refreshes profiles and revalidates restored/pending
    # queues for Strict stations before serving playback.
    create_app(station_library)
    conn = connect(station_library.db_path)
    try:
        item = conn.execute(
            "SELECT status, reason FROM queue_items WHERE id=?", (item_id,),
        ).fetchone()
        assert item["status"] == "rejected"
        assert "work-safe" in (item["reason"] or "")
        queued = conn.execute(
            """SELECT t.safety_status FROM queue_items q JOIN tracks t ON t.id=q.track_id
               WHERE q.session_id=? AND q.status='queued' AND q.kind='music'""",
            (session_id,),
        ).fetchall()
        assert all(row["safety_status"] == "safe" for row in queued)
    finally:
        conn.close()
