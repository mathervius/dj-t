from __future__ import annotations

from app import knowledge, stations
from app.db import connect


def test_billboard_knowledge_imports_once_and_is_cached(station_library):
    conn = connect(station_library.db_path)
    try:
        first = knowledge.ensure_music_knowledge(conn)
        assert first["status"] == "ready"
        assert first["records"] >= 60000
        assert conn.execute(
            "SELECT count(*) FROM music_evidence"
        ).fetchone()[0] == first["records"]
        assert conn.execute(
            "SELECT count(*) FROM music_evidence WHERE source='billboard_hot_100'"
        ).fetchone()[0] >= 30000
        imported_at = first["imported_at"]
        second = knowledge.ensure_music_knowledge(conn)
        assert second["status"] == "ready"
        assert second["imported_at"] == imported_at
        assert second["records"] == first["records"]
    finally:
        conn.close()


def test_radio_hits_without_local_matches_reports_limit_without_substitution(
    station_library,
):
    conn = connect(station_library.db_path)
    try:
        station = stations.create_station(
            conn, description="1980s and 1990s radio hits",
            discovery=0, work_safe="off",
        )
        spec = station["knowledge"]
        assert spec["require_verified"] is True
        assert spec["available_tracks"] == 0
        assert spec["limited"] is True
        assert "Billboard Hot 100 hits" in station["summary"]

        result = stations.playlist(
            conn, stations.station_row(conn, station["id"]), 20,
        )
        assert result["count"] == 0
        assert any("unrelated tracks were not substituted" in warning
                   for warning in result["summary"]["warnings"])
    finally:
        conn.close()


def test_chart_intent_distinguishes_rank_format_and_era(station_library):
    conn = connect(station_library.db_path)
    try:
        one = stations.parse_profile(conn, description="60s number-one hits")
        assert one["profile"]["chart_intent"]["max_peak"] == 1
        assert one["profile"]["chart_intent"]["source"] == "billboard_hot_100"

        pop = stations.parse_profile(conn, description="2000s pop hits")
        assert pop["profile"]["chart_intent"]["source"] == "billboard_pop_songs"
        assert pop["profile"]["year_ranges"] == [[2000, 2009]]

        top = stations.parse_profile(conn, description="2010s Top 40")
        assert top["profile"]["popularity"]["kind"] == "hits"
        assert top["profile"]["chart_intent"]["max_peak"] == 40

        rock = stations.parse_profile(conn, description="2010s rock hits")
        assert rock["profile"]["chart_intent"]["source"] == "billboard_hot_rock_songs"
        assert rock["profile"]["chart_intent"]["fallback"] is False

        alt = stations.parse_profile(conn, description="90s alternative radio hits")
        assert alt["profile"]["chart_intent"]["fallback"] is True
        assert alt["profile"]["chart_intent"]["source"] == "billboard_hot_100"

        classic = stations.parse_profile(conn, description="70s classic rock hits")
        assert classic["profile"]["chart_intent"]["fallback"] is True
        assert classic["profile"]["chart_intent"]["source"] == "billboard_hot_100"

        recent = stations.parse_profile(conn, description="Biggest hits of 2024")
        assert recent["profile"]["year_ranges"] == [[2024, 2024]]
        assert recent["profile"]["popularity"]["kind"] == "hits"
    finally:
        conn.close()
