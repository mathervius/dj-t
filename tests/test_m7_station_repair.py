from __future__ import annotations

import json

from app import sessions, stations
from app.db import connect


def _station(conn, description, **kwargs):
    return stations.create_station(conn, description=description, **kwargs)


def _families(station):
    return set(station["criteria"]["genres"])


def test_hip_hop_is_ok_reincludes_without_becoming_a_subgenre_gate(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "music without rap")
        assert "hiphop" in {
            value.lower() for value in station["intent"]["exclude_families"]
        }

        refined = stations.refine_station(conn, station["id"], "Hip-hop is ok")
        assert "hiphop" not in {
            value.lower() for value in refined["intent"]["exclude_families"]
        }
        assert refined["intent"]["reincluded_families"] == ["hiphop"]
        assert not refined["intent"].get("subgenres")
        assert any("Included genres" in item for item in refined["applied_changes"])
        assert refined["diagnostics"]["eligible"] > 0

        playlist = stations.playlist(
            conn, stations.station_row(conn, station["id"]), 32,
        )
        assert playlist["count"] > 0
    finally:
        conn.close()


def test_include_and_allow_phrases_remove_exclusion(station_library):
    conn = connect(station_library.db_path)
    try:
        for phrase in ("include hip-hop", "allow hip-hop"):
            station = _station(conn, "music without rap")
            refined = stations.refine_station(conn, station["id"], phrase)
            assert "hiphop" not in {
                value.lower() for value in refined["intent"]["exclude_families"]
            }
            assert not refined["intent"].get("subgenres")
    finally:
        conn.close()


def test_only_exclude_replaces_old_exclusions(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "music without rap and metal")
        assert {"hiphop", "metal"} <= {
            value.lower() for value in station["intent"]["exclude_families"]
        }

        refined = stations.refine_station(
            conn, station["id"], "Only exclude metal",
        )
        assert refined["intent"]["exclude_families"] == ["metal"]
        assert "hiphop" not in refined["intent"]["exclude_families"]
        assert refined["diagnostics"]["eligible"] > 0
    finally:
        conn.close()


def test_impossible_require_and_exclude_is_not_saved(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "hip hop without hip hop")
        required = {value.lower() for value in station["criteria"]["genres"]}
        excluded = {value.lower() for value in station["criteria"]["exclude_genres"]}
        assert not required & excluded
        # The saved profile must not contain a contradictory subgenre gate.
        profile = stations._load_profile(stations.station_row(conn, station["id"]))
        for term in profile.get("subgenres", []):
            assert not (stations._subgenre_families(term) & set(profile["exclude_families"]))
    finally:
        conn.close()


def test_broad_station_with_history_reuses_tracks_instead_of_exhausting(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "music", work_safe="off")
        session = sessions.create_session(conn, "history-reuse")
        track_rows = conn.execute(
            "SELECT id FROM tracks WHERE available=1 ORDER BY id LIMIT 64"
        ).fetchall()
        for row in track_rows:
            conn.execute(
                "INSERT INTO play_history(session_id, track_id, station_id, started_at) "
                "VALUES(?,?,?,datetime('now'))",
                (session["id"], int(row["id"]), station["id"]),
            )
        conn.commit()
        stations.start_station(conn, session["id"], station["id"])
        # Put an empty current queue in place so the refill has room to work.
        conn.execute(
            "DELETE FROM queue_items WHERE session_id=?", (session["id"],),
        )
        conn.execute(
            "UPDATE sessions SET current_item_id=NULL, state='idle' WHERE id=?",
            (session["id"],),
        )
        conn.commit()
        added = stations.fill_station_queue(conn, session["id"], count=8)
        assert added > 0
        assert conn.execute(
            "SELECT count(*) FROM queue_items WHERE session_id=? AND status='queued'",
            (session["id"],),
        ).fetchone()[0] == added
    finally:
        conn.close()


def test_seed_artist_bypasses_chart_gate_but_not_filters(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "Alpha Rock", work_safe="off")
        row = stations.station_row(conn, station["id"])
        profile = stations._load_profile(row)
        profile["knowledge"] = {
            "require_verified": True, "source": "test_chart",
        }
        conn.execute(
            "UPDATE stations SET profile_json=? WHERE id=?",
            (json.dumps(profile), station["id"]),
        )
        conn.commit()
        playlist = stations.playlist(conn, row, 8)
        assert playlist["count"] > 0
        assert any(item["artist"] == "Alpha Rock" for item in playlist["items"])
    finally:
        conn.close()


def test_artist_radio_reserves_a_seed_lane(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "Alpha Rock", work_safe="off")
        playlist = stations.playlist(
            conn, stations.station_row(conn, station["id"]), 20,
        )
        artists = [item["artist"] for item in playlist["items"]]
        assert "Alpha Rock" in artists
        assert artists.count("Alpha Rock") >= 2
    finally:
        conn.close()


def test_seed_artist_unavailable_under_strict_safety_is_reported(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "Beta Rock", work_safe="strict")
        diagnostics = station["diagnostics"]
        assert diagnostics["seed"]["eligible"] == 0
        assert diagnostics["seed"]["eligible_with_work_safe_off"] > 0
        assert diagnostics["seed"]["status"] in {"work_safe_blocked", "unavailable"}
        assert "Work Safe" in (diagnostics["seed"]["message"] or "")
        profile = stations._load_profile(stations.station_row(conn, station["id"]))
        # The selector must not relabel unknown seed tracks as safe.
        assert not conn.execute(
            "SELECT count(*) FROM tracks WHERE artist='Beta Rock' AND safety_status='safe'"
        ).fetchone()[0]
        assert profile.get("filter_warnings") == []
    finally:
        conn.close()


def test_diagnostics_are_read_only_and_explain_work_safe(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "Beta Rock", work_safe="strict")
        before = conn.execute(
            "SELECT count(*) FROM play_history WHERE station_id=?", (station["id"],)
        ).fetchone()[0]
        payload = stations.station_payload(
            conn, stations.station_row(conn, station["id"]), include_safety=True,
        )
        after = conn.execute(
            "SELECT count(*) FROM play_history WHERE station_id=?", (station["id"],)
        ).fetchone()[0]
        assert before == after
        assert payload["diagnostics"]["status"] == "seed_artist_unavailable"
        assert "eligible_with_work_safe_off" in payload["diagnostics"]
    finally:
        conn.close()
