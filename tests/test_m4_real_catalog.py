from __future__ import annotations

import os

import pytest

from app import director, stations
from app.db import connect
from app.genres import mood_families, mood_identity_families

REAL_DB = os.environ.get("DJT_REAL_DB")

pytestmark = pytest.mark.skipif(
    not REAL_DB,
    reason="set DJT_REAL_DB to a real catalog copy for the M4 adversarial gate",
)


def test_real_catalog_identity_gate_and_adversarial_pairs():
    conn = connect(REAL_DB)
    try:
        old = set(mood_families(["upbeat"]))
        new = set(mood_identity_families(["upbeat"]))
        assert new == {"pop", "rock", "soul"}
        assert "hiphop" in old - new
        assert "electronic" in old - new

        station = stations.create_station(
            conn, description="Upbeat 70s and 80s music", discovery=0,
        )
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 50)
        primary_families = {item.get("genre_family") for item in result["items"]}
        assert "hiphop" not in primary_families
        assert "folk" not in primary_families
        assert primary_families <= {"pop", "rock", "soul"}
        assert all(
            item["year"] is None or 1970 <= item["year"] <= 1989
            for item in result["items"]
        )
        assert not any(
            item.get("genre_family") == "holiday"
            or "christmas" in (item.get("genre") or "").lower()
            for item in result["items"]
        )

        rock = stations.create_station(
            conn, description="90s alternative metal, aggressive, no rap",
        )
        rock_result = stations.playlist(
            conn, stations.station_row(conn, rock["id"]), 50,
        )
        assert rock_result["count"] > 0
        assert all(1990 <= item["year"] <= 1999 for item in rock_result["items"])
        assert "hiphop" not in rock_result["summary"]["families"]
        assert all(
            "alternative metal" in (item.get("genre") or "").lower()
            or "alternative metal" in (item.get("subgenre") or "").lower()
            for item in rock_result["items"]
        )

        artist = stations.create_station(conn, description="Music like Green Day")
        assert artist["related_artists"]
        artist_result = stations.playlist(
            conn, stations.station_row(conn, artist["id"]), 50,
        )
        allowed = {"Green Day", *artist["related_artists"]}
        allowed_keys = {name.casefold() for name in allowed}
        assert {item["artist"].casefold() for item in artist_result["items"]} <= allowed_keys

        holiday = stations.create_station(conn, description="Christmas music")
        holiday_result = stations.playlist(
            conn, stations.station_row(conn, holiday["id"]), 20,
        )
        assert holiday_result["count"] > 0
        assert all(
            item.get("genre_family") == "holiday"
            or item.get("genre_family2") == "holiday"
            or "christmas" in (item.get("genre") or "").lower()
            for item in holiday_result["items"]
        )

        for a, b in [
            ("Frank Sinatra", "50 Cent"),
            ("Green Day", "Cypress Hill"),
            ("Metallica", "Rihanna"),
            ("Tool", "A Perfect Circle"),
        ]:
            rejected = director.explain_similarity(conn, a, b)
            assert rejected["accepted"] is False, (a, b, rejected)
            assert rejected["evidence"]["broad_family_only"] is True
        accepted = director.explain_similarity(conn, "Green Day", "Bad Religion")
        assert accepted["accepted"] is True
        assert accepted["evidence"]["shared_specific_families"] == ["punk"]
    finally:
        conn.close()


def test_real_tool_unmatched_reference_and_chevelle_preserves_references():
    conn = connect(REAL_DB)
    try:
        # Keep this test meaningful as the production library grows. Use a
        # reference that is absent from the current copy, while Tool/Chevelle
        # remain the in-library seeds.
        unmatched = next(
            (name for name in ("Sevendust", "Snot", "Nothingface", "Ultraspank")
             if not conn.execute(
                 "SELECT 1 FROM tracks WHERE lower(artist)=lower(?) LIMIT 1", (name,)
             ).fetchone()),
            None,
        )
        if unmatched is None:
            pytest.skip("no absent reference artist available in this catalog copy")
        description = f"Heavy music like Tool, {unmatched} and Chevelle"
        parsed = stations.parse_profile(conn, description=description)
        assert parsed["profile"]["requested_artists"] == [
            "Tool", unmatched, "Chevelle",
        ]
        assert parsed["profile"]["unmatched_artists"] == [unmatched]
        assert parsed["profile"]["artist_status"]["Tool"] == "library"
        assert parsed["profile"]["artist_status"][unmatched] == "not_in_library"
        assert parsed["profile"]["artist_status"]["Chevelle"] == "library"
        assert parsed["name"] == "Heavy Alternative Metal"

        station = stations.create_station(conn, description=description)
        assert station["criteria"]["unmatched_artists"] == [unmatched]
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 50)
        assert result["count"] > 0
        # Both named seeds and the accepted related pool stay inside the
        # station's evidence gate. The pool can include several compatible
        # artists, so assert membership in the station's own related list
        # rather than requiring only the two seed names.
        allowed = {
            name.casefold()
            for name in {"Tool", "Chevelle", *station["related_artists"]}
        }
        assert {item["artist"].casefold() for item in result["items"]} <= allowed
    finally:
        conn.close()


def test_real_cold_stares_discovers_blues_rock_neighbors_without_identity_drift():
    conn = connect(REAL_DB)
    try:
        station = stations.create_station(
            conn,
            description="The cold stares and similar artists",
            discovery=0,
            work_safe="exclude_unsafe",
        )
        related = station["related_artists"]
        for artist in ("Joe Bonamassa", "Eric Steckel", "Eric Gales", "Eric Clapton"):
            related = station["related_artists"]
            assert artist in related, (artist, related)
        joe = director.explain_similarity(conn, "The Cold Stares", "Joe Bonamassa")
        assert joe["accepted"] is True
        assert joe["evidence"]["phrase_family_matches"]
        assert joe["method"] == director.SIMILARITY_METHOD
        result = stations.playlist(
            conn, stations.station_row(conn, station["id"]), 100,
        )
        assert result["count"] > 0
        allowed = {name.casefold() for name in {"The Cold Stares", *related}}
        assert {item["artist"].casefold() for item in result["items"]} <= allowed
        assert not any(item.get("genre_family") == "holiday" for item in result["items"])

        # A different identity must not inherit the blues-rock neighbour pool.
        rap = stations.create_station(conn, description="90s hip hop", discovery=0)
        rap_result = stations.playlist(conn, stations.station_row(conn, rap["id"]), 50)
        assert rap_result["count"] > 0
        assert "The Cold Stares" not in {
            item["artist"] for item in rap_result["items"]
        }
    finally:
        conn.close()



def test_real_radio_hits_request_preserves_intent_and_effective_summary():
    conn = connect(REAL_DB)
    try:
        station = stations.create_station(
            conn,
            description="1980s and 1990s radio hits",
            discovery=0,
            work_safe="off",
        )
        assert station["name"] == "80s & 90s Radio Hits"
        assert station["year_ranges"] == [[1980, 1989], [1990, 1999]]
        assert station["popularity"]["kind"] == "hits"
        assert station["popularity"]["catalog_supported"] is True
        assert "Billboard Hot 100 hits" in station["summary"]
        assert "1980–1999" in station["summary"]
        assert station["knowledge"]["matched_tracks"] > 0
        assert "1980s and 1990s radio hits" == station["original_description"]

        assert station["knowledge"]["require_verified"] is True
        assert station["knowledge"]["matched_tracks"] > 0
        assert station["knowledge"]["available_tracks"] >= 30
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 40)
        assert result["count"] == 40
        assert result["summary"]["verified_chart_hits"] == result["count"]
        assert all(
            item["year"] is None or 1980 <= int(item["year"]) <= 1999
            for item in result["items"]
        )
        assert all(item.get("chart_evidence") for item in result["items"])

        generic = stations.create_station(
            conn, description="1980s and 1990s music",
            discovery=0, work_safe="off",
        )
        generic_result = stations.playlist(
            conn, stations.station_row(conn, generic["id"]), 40,
        )
        assert generic_result["count"] == 40
        assert generic_result["summary"]["verified_chart_hits"] < result["summary"]["verified_chart_hits"]

        alternate = stations.create_station(
            conn, description="90s alternative radio hits",
            discovery=0, work_safe="off",
        )
        alternate_result = stations.playlist(
            conn, stations.station_row(conn, alternate["id"]), 40,
        )
        assert alternate_result["count"] > 0
        assert alternate_result["summary"]["verified_chart_hits"] == alternate_result["count"]
        assert all(item.get("chart_evidence") for item in alternate_result["items"])
        assert all(
            item["chart_evidence"]["year_start"] <= 1999
            and item["chart_evidence"]["year_end"] >= 1990
            for item in alternate_result["items"]
        )

        refined = stations.refine_station(
            conn, station["id"],
            "This needs to only include songs that were radio hits",
        )
        assert refined["name"] == "80s & 90s Radio Hits"
        assert "This needs" not in refined["description"]
        assert refined["description"] == refined["summary"]
        assert refined["year_ranges"] == station["year_ranges"]
        assert refined["popularity"]["kind"] == "hits"
        assert "This needs" not in refined["name"]
    finally:
        conn.close()



def test_real_expanded_chart_sources_and_decades():
    conn = connect(REAL_DB)
    try:
        fifties = stations.create_station(
            conn, description="50s hits", discovery=0, work_safe="off",
        )
        fifties_items = stations.playlist(
            conn, stations.station_row(conn, fifties["id"]), 20,
        )["items"]
        assert fifties_items
        assert all(item["chart_evidence"]["source"] == "billboard_hot_100" for item in fifties_items)
        assert all(int(item["chart_evidence"]["year_start"]) >= 1958 for item in fifties_items)

        sixties = stations.create_station(
            conn, description="60s number-one hits", discovery=0, work_safe="off",
        )
        assert sixties["knowledge"]["source"] == "billboard_hot_100"
        assert sixties["knowledge"]["max_peak"] == 1
        sixties_items = stations.playlist(
            conn, stations.station_row(conn, sixties["id"]), 20,
        )["items"]
        assert len(sixties_items) >= 10
        assert all(item["chart_evidence"]["source"] == "billboard_hot_100" for item in sixties_items)
        assert all(item["chart_evidence"]["peak"] == 1 for item in sixties_items)
        assert all(1960 <= int(item["year"]) <= 1969 for item in sixties_items)

        pop = stations.create_station(
            conn, description="2000s pop hits", discovery=0, work_safe="off",
        )
        assert pop["knowledge"]["source"] == "billboard_pop_songs"
        pop_items = stations.playlist(
            conn, stations.station_row(conn, pop["id"]), 20,
        )["items"]
        assert len(pop_items) >= 10
        assert all(item["chart_evidence"]["source"] == "billboard_pop_songs" for item in pop_items)
        assert all(2000 <= int(item["year"]) <= 2009 for item in pop_items)

        top = stations.create_station(
            conn, description="2010s Top 40", discovery=0, work_safe="off",
        )
        assert top["knowledge"]["source"] == "billboard_hot_100"
        assert top["knowledge"]["max_peak"] == 40
        top_items = stations.playlist(
            conn, stations.station_row(conn, top["id"]), 20,
        )["items"]
        assert top_items
        assert all(int(item["chart_evidence"]["peak"]) <= 40 for item in top_items)
        assert all(2010 <= int(item["year"]) <= 2019 for item in top_items)

        recent = stations.create_station(
            conn, description="Biggest hits of 2024", discovery=0, work_safe="off",
        )
        recent_items = stations.playlist(
            conn, stations.station_row(conn, recent["id"]), 20,
        )["items"]
        assert recent_items
        assert all(int(item["year"]) == 2024 for item in recent_items)
        assert all(item["chart_evidence"]["source"] == "billboard_hot_100" for item in recent_items)

        classic = stations.create_station(
            conn, description="70s classic rock hits", discovery=0, work_safe="off",
        )
        assert classic["knowledge"]["fallback"] is True
        assert classic["knowledge"]["source"] == "billboard_hot_100"
        classic_items = stations.playlist(
            conn, stations.station_row(conn, classic["id"]), 20,
        )["items"]
        assert classic_items
        assert all(item["chart_evidence"]["source"] == "billboard_hot_100" for item in classic_items)
        assert all(1970 <= int(item["year"]) <= 1979 for item in classic_items)

        rock_chart = stations.create_station(
            conn, description="2010s rock hits", discovery=0, work_safe="off",
        )
        assert rock_chart["knowledge"]["source"] == "billboard_hot_rock_songs"
        assert rock_chart["knowledge"]["fallback"] is False
        rock_chart_items = stations.playlist(
            conn, stations.station_row(conn, rock_chart["id"]), 20,
        )["items"]
        assert rock_chart_items
        assert all(item["chart_evidence"]["source"] == "billboard_hot_rock_songs" for item in rock_chart_items)

        rock = stations.create_station(
            conn, description="80s rock radio hits", discovery=0, work_safe="off",
        )
        assert rock["knowledge"]["fallback"] is True
        rock_items = stations.playlist(
            conn, stations.station_row(conn, rock["id"]), 20,
        )["items"]
        assert rock_items
        assert all(item["chart_evidence"]["source"] == "billboard_hot_100" for item in rock_items)

        alt = stations.create_station(
            conn, description="90s alternative radio hits", discovery=0, work_safe="off",
        )
        assert alt["knowledge"]["fallback"] is True
        alt_items = stations.playlist(
            conn, stations.station_row(conn, alt["id"]), 20,
        )["items"]
        assert alt_items
        assert all(item["chart_evidence"]["source"] == "billboard_hot_100" for item in alt_items)

        # Representative multi-decade selection for the manual report/test log.
        representative = (fifties_items[:2] + sixties_items[:4] + classic_items[:4]
                          + pop_items[:4] + top_items[:4] + recent_items[:4]
                          + rock_chart_items[:4] + rock_items[:4] + alt_items[:4])
        assert len(representative) >= 20
        assert all(item.get("chart_evidence") for item in representative)
    finally:
        conn.close()
