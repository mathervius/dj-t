from __future__ import annotations

import pytest

from app import sessions, stations
from app.db import connect


MIXED_CATALOG = [
    # artist, genre, primary family, secondary family, year, subgenre
    ("Alpha Rock", "Alternative Rock", "alternative", "rock", 1994, "Alternative Rock"),
    ("Beta Rock", "Rock", "rock", None, 1975, "Rock"),
    ("Gamma Pop", "Pop", "pop", None, 1995, "Pop"),
    ("Delta Soul", "Blues Rock", "blues", "rock", 2015, "Blues Rock"),
    ("Epsilon Metal", "Heavy Metal", "metal", None, 1985, "Heavy Metal"),
    ("Zeta HipHop", "Hip Hop", "hiphop", None, 1999, "Hip Hop"),
    ("Eta Folk", "Folk", "folk", None, 2005, "Folk"),
    ("Theta Electronic", "Electronic", "electronic", None, 2014, "Electronic"),
]

EXAMPLES = [
    {
        "description": "90s pop and blues rock",
        "lane_years": [(1990, 1999), None],
        "allowed_primary": {"pop", "rock", "blues"},
        "forbidden_primary": {"hiphop", "metal", "folk", "electronic"},
    },
    {
        "description": "80s metal and 90s alternative",
        "lane_years": [(1980, 1989), (1990, 1999)],
        "allowed_primary": {"metal", "alternative", "rock"},
        "forbidden_primary": {"pop", "hiphop", "folk", "electronic"},
    },
    {
        "description": "70s rock and modern blues",
        "lane_years": [(1970, 1979), (2000, 2100)],
        "allowed_primary": {"rock", "blues"},
        "forbidden_primary": {"hiphop", "metal", "folk", "electronic"},
    },
]


def _prepare_mixed_catalog(conn) -> None:
    for artist, genre, family, family2, year, subgenre in MIXED_CATALOG:
        conn.execute(
            """UPDATE tracks SET genre=?, genre_family=?, genre_family2=?,
                      subgenre=?, year=? WHERE artist=?""",
            (genre, family, family2, subgenre, year, artist),
        )
    conn.commit()


def _lane_matches(item: dict, lane: dict) -> bool:
    if item.get("genre_family") not in set(lane.get("families", [])):
        return False
    ranges = lane.get("year_ranges") or []
    if ranges:
        year = item.get("year")
        if year is None or not any(start <= int(year) <= end for start, end in ranges):
            return False
    if lane.get("subgenre_gated") and lane.get("subgenres"):
        raw = f"{item.get('genre') or ''} {item.get('subgenre') or ''}".lower()
        if not any(term in raw for term in lane["subgenres"]):
            return False
    return True


def _lane_items(items: list[dict], lane: dict) -> list[dict]:
    return [item for item in items if _lane_matches(item, lane)]


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda item: item["description"])
def test_mixed_station_interprets_independent_lanes(station_library, example):
    conn = connect(station_library.db_path)
    try:
        _prepare_mixed_catalog(conn)
        station = stations.create_station(
            conn, description=example["description"], discovery=0, work_safe="off",
        )
        lanes = station["lanes"]
        assert len(lanes) == 2, lanes
        assert station["intent"]["lanes"] == lanes
        assert station["criteria"]["lanes"] == lanes
        assert station["name"].count("+") == 1
        for lane, expected_years in zip(lanes, example["lane_years"]):
            if expected_years is None:
                assert lane["year_ranges"] == []
            elif expected_years[1] >= 2100:
                assert lane["year_ranges"][0][0] == expected_years[0]
                assert lane["year_ranges"][0][1] >= 2026
            else:
                assert lane["year_ranges"] == [[expected_years[0], expected_years[1]]]
            assert lane["match_count"] >= 8
            assert lane["limited"] is False

        playlist = stations.playlist(
            conn, stations.station_row(conn, station["id"]), 16,
        )
        assert playlist["count"] == 16
        for lane in lanes:
            assert _lane_items(playlist["items"], lane), lane["label"]
        primary = {item.get("genre_family") for item in playlist["items"]}
        assert primary <= example["allowed_primary"] | {None}
        assert not (primary & example["forbidden_primary"])

        # The station's queue is built from the same lane pool and must not
        # stop after the first track.
        session_id = sessions.create_session(conn, "mixed-queue")["id"]
        stations.start_station(conn, session_id, station["id"])
        queue = sessions.state(conn, session_id)["queue"]
        assert len(queue) >= 8
        assert all(
            item.get("genre_family") in example["allowed_primary"]
            for item in queue
        )
        for lane in lanes:
            assert _lane_items(queue, lane), lane["label"]

        # Consume/refill and a skip: the lane mix survives normal playback.
        for _ in range(5):
            current = sessions.claim_next(conn, session_id)
            if current is None:
                break
            sessions.complete(conn, session_id, current["item_id"], "played")
        added = sessions.fill_queue(conn, session_id, count=8)
        assert added >= 0
        assert len(sessions.state(conn, session_id)["queue"]) >= 8
        current = sessions.claim_next(conn, session_id)
        assert current is not None
        assert sessions.skip_current(conn, session_id) is True
        sessions.fill_queue(conn, session_id, count=8)
        assert len(sessions.state(conn, session_id)["queue"]) >= 1
    finally:
        conn.close()


def test_single_genre_station_is_unchanged_by_lane_support(station_library):
    conn = connect(station_library.db_path)
    try:
        _prepare_mixed_catalog(conn)
        station = stations.create_station(
            conn, description="90s alternative", discovery=0, work_safe="off",
        )
        assert station["lanes"] == []
        assert station["year_ranges"] == [[1990, 1999]]
        playlist = stations.playlist(
            conn, stations.station_row(conn, station["id"]), 40,
        )
        assert playlist["count"] > 0
        assert all(item.get("genre_family") == "alternative" for item in playlist["items"])
        assert all(1990 <= int(item["year"]) <= 1999 for item in playlist["items"])
    finally:
        conn.close()


def test_limited_lane_is_reported_and_degrades_without_breaking_safety(station_library):
    conn = connect(station_library.db_path)
    try:
        _prepare_mixed_catalog(conn)
        station = stations.create_station(
            conn, description="90s pop and 2030s blues", discovery=0, work_safe="off",
        )
        lanes = station["lanes"]
        assert len(lanes) == 2
        assert lanes[0]["match_count"] >= 8
        assert lanes[1]["match_count"] == 0
        assert lanes[1]["limited"] is True
        playlist = stations.playlist(
            conn, stations.station_row(conn, station["id"]), 16,
        )
        assert playlist["count"] > 0
        assert {item.get("genre_family") for item in playlist["items"]} == {"pop"}

        # A specific phrase with too little catalog support is reported as a
        # family fallback rather than silently making the lane impossible.
        fallback = stations.create_station(
            conn, description="90s pop and delta blues", discovery=0, work_safe="off",
        )
        assert any(lane["degraded"] for lane in fallback["lanes"])
        assert all("match_count" in lane for lane in fallback["lanes"])
    finally:
        conn.close()
