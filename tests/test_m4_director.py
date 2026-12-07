from __future__ import annotations

import json

from app import director, sessions, stations
from app.db import connect, now_iso


def _station(conn, description, **kwargs):
    return stations.create_station(conn, description=description, **kwargs)


def test_mood_energy_never_imports_a_foreign_genre(station_library):
    conn = connect(station_library.db_path)
    try:
        # Make every artist look upbeat/high-energy. Only the identity palette
        # may decide eligibility; the secondary signal cannot pull in metal/rap.
        conn.execute("UPDATE tracks SET moods_json=?, energy=0.92",
                     (json.dumps(["upbeat"]),))
        station = _station(conn, "upbeat")
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 64)
        assert result["count"] > 0
        families = {
            f for item in result["items"]
            for f in (item.get("genre_family"), item.get("genre_family2")) if f
        }
        assert "metal" not in families
        assert "hiphop" not in families
        assert "folk" not in families
        assert families <= {"pop", "rock", "alternative", "soul", "punk"}
        artists = {item["artist"] for item in result["items"]}
        assert "Epsilon Metal" not in artists
        assert "Zeta HipHop" not in artists
    finally:
        conn.close()


def test_artist_station_uses_only_evidenced_similar_artists(station_library):
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "Alpha Rock", discovery=3)
        assert "Beta Rock" in station["related_artists"]
        assert "Gamma Pop" not in station["related_artists"]
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 64)
        artists = {item["artist"] for item in result["items"]}
        assert artists == {"Alpha Rock", "Beta Rock"}
        assert all(item["reasons"] for item in result["items"])
    finally:
        conn.close()


def test_similarity_evidence_rejects_collaboration_and_broad_family(station_library):
    conn = connect(station_library.db_path)
    try:
        accepted = director.explain_similarity(conn, "Alpha Rock", "Beta Rock")
        assert accepted["accepted"] is True
        assert "punk" in accepted["evidence"]["shared_specific_families"]
        assert accepted["version"] == director.SIMILARITY_VERSION

        rejected = director.explain_similarity(conn, "Alpha Rock", "Gamma Pop")
        assert rejected["accepted"] is False
        assert rejected["evidence"]["shared_specific_families"] == []
        assert rejected["evidence"]["broad_family_only"] is True

        # A collaboration is stored but must not establish compatibility.
        now = now_iso()
        conn.execute(
            """INSERT INTO artist_enrichment(
                   artist_key, artist_name, related_json, influences_json, confidence,
                   source, evidence_json, method, version, status, manual_override,
                   last_enriched_at, last_checked_at, created_at, updated_at)
               VALUES('alpha rock','Alpha Rock',?,?,0.9,'musicbrainz','{}',
                      'musicbrainz_artist_v1',1,'enriched',0,?,?,?,?)""",
            (json.dumps([{"name": "Gamma Pop", "type": "collaboration"}]),
             json.dumps([]), now, now, now, now),
        )
        related = stations._compute_related(
            conn, ["Alpha Rock"], ["alternative", "rock"], None, None,
        )
        assert "Gamma Pop" not in related

        # An explicit influence is credible and cached with provenance.
        conn.execute(
            "UPDATE artist_enrichment SET influences_json=?, updated_at=? "
            "WHERE artist_key='alpha rock'",
            (json.dumps([{"name": "Gamma Pop", "type": "influenced by"}]), now_iso()),
        )
        related = stations._compute_related(
            conn, ["Alpha Rock"], ["alternative", "rock"], None, None,
        )
        assert "Gamma Pop" in related
        rows = conn.execute(
            "SELECT * FROM artist_similarity WHERE artist_key='alpha rock'"
        ).fetchall()
        assert rows and all(row["method"] == director.SIMILARITY_METHOD for row in rows)
        assert all(row["version"] == director.SIMILARITY_VERSION for row in rows)
        assert json.loads(rows[0]["evidence_json"])
    finally:
        conn.close()


def test_holiday_is_excluded_unless_requested(station_library):
    conn = connect(station_library.db_path)
    try:
        conn.execute(
            "UPDATE tracks SET genre='Christmas', genre_family='holiday', "
            "genre_family2=NULL, subgenre=NULL WHERE artist='Eta Folk'"
        )
        broad = _station(conn, "music")
        result = stations.playlist(conn, stations.station_row(conn, broad["id"]), 64)
        assert all(
            item.get("genre_family") != "holiday"
            and "christmas" not in (item.get("genre") or "").lower()
            for item in result["items"]
        )

        holiday = _station(conn, "Christmas music")
        assert holiday["holiday_allowed"] is True
        holiday_result = stations.playlist(
            conn, stations.station_row(conn, holiday["id"]), 64,
        )
        assert holiday_result["count"] > 0
        assert all(item.get("genre_family") == "holiday" for item in holiday_result["items"])
    finally:
        conn.close()


def test_era_artist_and_subgenre_exclusions(station_library):
    conn = connect(station_library.db_path)
    try:
        parsed = stations.parse_profile(conn, description="90s and 2000s rock")
        assert parsed["profile"]["year_ranges"]
        station = _station(conn, "90s and 2000s rock")
        result = stations.playlist(conn, stations.station_row(conn, station["id"]), 64)
        assert result["count"] > 0
        assert all(item["year"] is None or 1990 <= item["year"] <= 2009 for item in result["items"])

        without_artist = _station(conn, "rock without Beta Rock")
        assert "Beta Rock" in without_artist["exclude_artists"]
        excluded = stations.playlist(
            conn, stations.station_row(conn, without_artist["id"]), 64,
        )
        assert all(item["artist"] != "Beta Rock" for item in excluded["items"])

        sub = _station(conn, "90s punk rock")
        assert sub["subgenres"] == ["punk rock"]
        assert sub["intent"]["subgenres"] == ["punk rock"]
        sub_result = stations.playlist(conn, stations.station_row(conn, sub["id"]), 64)
        assert sub_result["count"] > 0
        assert all(
            "punk rock" in (item.get("genre") or "").lower()
            for item in sub_result["items"]
        )
    finally:
        conn.close()


def test_discovery_stays_within_identity_cluster(station_library):
    conn = connect(station_library.db_path)
    try:
        wide = _station(conn, "rock", discovery=3)
        result = stations.playlist(conn, stations.station_row(conn, wide["id"]), 64)
        families = {
            f for item in result["items"]
            for f in (item.get("genre_family"), item.get("genre_family2")) if f
        }
        assert "hiphop" not in families
        assert "jazz" not in families
        assert "metal" not in families
    finally:
        conn.close()


def test_surprise_station_and_queue_refill(station_library):
    conn = connect(station_library.db_path)
    try:
        station = stations.create_station(conn, surprise=True)
        assert station["description"]
        assert station["safety"]["total"] > 0
        sid = sessions.create_session(conn, "m4-surprise")["id"]
        stations.start_station(conn, sid, station["id"])
        state = sessions.state(conn, sid)
        assert len(state["queue"]) >= 8

        # Refill is exercised on a broad station so the assertion does not
        # depend on which small surprise template was randomly chosen.
        broad = _station(conn, "music")
        sid = sessions.create_session(conn, "m4-refill")["id"]
        stations.start_station(conn, sid, broad["id"])
        for _ in range(8):
            item = sessions.claim_next(conn, sid)
            if item:
                sessions.complete(conn, sid, item["item_id"], "played")
        sessions.fill_queue(conn, sid, count=8)
        queue = sessions.state(conn, sid)["queue"]
        assert len(queue) >= 8
        assert len({item["uid"] for item in queue}) == len(queue)
    finally:
        conn.close()


def test_m4_api_similarity_surprise_and_edit_preserve_identity(station_client):
    client = station_client
    created = client.post(
        "/api/stations",
        json={"description": "Music like Alpha Rock", "discovery": 0},
    )
    assert created.status_code == 201, created.text
    station = created.json()
    assert "Beta Rock" in station["related_artists"]
    assert station["intent"]["method"].startswith("local_semantic")

    similar = client.get(
        "/api/artists/similar", params={"artist": "Alpha Rock", "discovery": 1},
    )
    assert similar.status_code == 200
    payload = similar.json()
    assert payload["method"] == director.SIMILARITY_METHOD
    assert any(item["name"] == "Beta Rock" for item in payload["items"])
    assert all(item["evidence"] for item in payload["items"])

    evidence = client.get(
        "/api/artists/similarity",
        params={"artist": "Alpha Rock", "candidate": "Gamma Pop"},
    )
    assert evidence.status_code == 200
    assert evidence.json()["accepted"] is False

    surprise = client.post("/api/stations", json={"surprise": True})
    assert surprise.status_code == 201, surprise.text
    assert surprise.json()["description"]

    # A discovery-only edit re-parses the stored description but must not turn
    # the artist station into a broad genre station.
    edited = client.patch(
        f"/api/stations/{station['id']}", json={"discovery": 2},
    )
    assert edited.status_code == 200, edited.text
    edited_station = edited.json()
    assert edited_station["discovery"] == 2
    assert "Beta Rock" in edited_station["related_artists"]
    assert edited_station["intent"]["artists"] == ["Alpha Rock"]


def test_m4_multi_decade_and_negative_year_parsing(station_library):
    conn = connect(station_library.db_path)
    try:
        range_profile = stations.parse_profile(conn, description="1975-1985 rock")
        assert range_profile["profile"]["year_ranges"] == [[1975, 1985]]
        two = stations.parse_profile(conn, description="70s and 90s soul")
        assert two["profile"]["year_ranges"] == [[1970, 1979], [1990, 1999]]
        excluded = stations.parse_profile(conn, description="rock no 80s")
        assert excluded["profile"]["year_ranges"] == []
        assert excluded["profile"]["exclude_year_ranges"] == [[1980, 1989]]
        assert "rock" in excluded["profile"]["families"]
    finally:
        conn.close()


def test_single_track_refill_does_not_force_seed_artist(station_library):
    """Queue top-ups are often one track; that must not become a seed-only pick.

    The live queue starts with 10 tracks, then tops up by one after most claims.
    A quota computed from that one-item count becomes a 100% seed quota, which
    is how an artist station collapsed into alternating seed artists.
    """
    conn = connect(station_library.db_path)
    try:
        station = _station(conn, "Alpha Rock", discovery=0)
        row = stations.station_row(conn, station["id"])
        profile = stations._load_profile(row)
        profile["related_artists"] = [
            "Beta Rock", "Gamma Pop", "Delta Soul", "Eta Folk",
        ]
        conn.execute(
            "UPDATE stations SET profile_json=? WHERE id=?",
            (json.dumps(profile), station["id"]),
        )
        row = stations.station_row(conn, station["id"])
        picks: list[str] = []
        recent_artists: list[str] = []
        recent_ids: set[int] = set()
        for _ in range(12):
            items = stations.select_tracks(
                conn, row, 1,
                recent_track_ids=recent_ids,
                recent_artists=recent_artists,
                recent_albums=[],
            )
            assert items, "single-track refill should still find a track"
            item = items[0]
            picks.append(item["artist"])
            track = conn.execute(
                "SELECT id FROM tracks WHERE uid=?", (item["uid"],),
            ).fetchone()
            recent_ids.add(int(track["id"]))
            recent_artists.insert(0, item["artist"])
            recent_artists = recent_artists[:8]
        assert "Alpha Rock" in picks
        assert len(set(picks)) >= 3
        assert picks.count("Alpha Rock") <= 4
    finally:
        conn.close()


def _artist_features(
    name: str,
    *,
    families: set[str],
    dominant: set[str],
    primary: set[str],
    phrases: set[str],
) -> dict:
    return {
        "artist": name,
        "count": 40,
        "families": families,
        "primary_families": primary,
        "dominant_families": dominant,
        "specific_families": dominant - director.BROAD_FAMILIES,
        "phrases": phrases,
        "specific_phrases": phrases,
        "tokens": set(),
        "specific_tokens": set(),
        "year_center": 2005.0,
        "year_min": 2000,
        "year_max": 2010,
        "energy": 0.7,
        "influences": set(),
        "genres": sorted(phrases),
    }


def test_broad_metal_family_is_not_shared_similarity_evidence():
    """Nu metal/post-grunge peers are related; unrelated metal subgenres are not."""
    seed = _artist_features(
        "Breaking Benjamin",
        families={"alternative", "metal", "rock"},
        dominant={"alternative", "metal"},
        primary={"alternative", "metal"},
        phrases={"nu metal", "post grunge"},
    )
    peer = _artist_features(
        "Chevelle",
        families={"alternative", "metal", "rock"},
        dominant={"alternative", "metal"},
        primary={"alternative", "metal"},
        phrases={"nu metal"},
    )
    death_metal = _artist_features(
        "Amon Amarth",
        families={"metal"},
        dominant={"metal"},
        primary={"metal"},
        phrases={"death metal", "melodic death metal", "viking metal"},
    )
    assert director._score_features(seed, peer)["accepted"] is True
    rejected = director._score_features(seed, death_metal)
    assert rejected["accepted"] is False
    assert rejected["evidence"]["broad_family_only"] is True


def test_multi_seed_similarity_reserves_each_seed(monkeypatch, station_library):
    """One seed's large neighbourhood must not erase the other seed's peers."""
    conn = connect(station_library.db_path)
    try:
        features = {
            director.normalize_text("Seed A"): {"artist": "Seed A"},
            director.normalize_text("Seed B"): {"artist": "Seed B"},
        }
        monkeypatch.setattr(director, "_load_features", lambda _conn: features)
        monkeypatch.setattr(
            director, "_store", lambda *args, **kwargs: None,
        )

        def cached(_conn, key, _limit):
            if key == director.normalize_text("Seed A"):
                return [
                    {"name": f"A{index}", "score": 1.0, "confidence": 0.8,
                     "evidence": {}}
                    for index in range(1, 6)
                ]
            return [
                {"name": f"B{index}", "score": 0.8, "confidence": 0.8,
                 "evidence": {}}
                for index in range(1, 6)
            ]

        monkeypatch.setattr(director, "_cached", cached)
        result = director.similar_artists(
            conn, ["Seed A", "Seed B"], discovery=0, limit=4,
        )
        names = {item["name"] for item in result}
        assert {"A1", "A2"} <= names
        assert {"B1", "B2"} <= names
    finally:
        conn.close()


def test_similarity_version_refresh_keeps_saved_identity(station_library):
    """A similarity-model bump refreshes related artists, not user filters."""
    conn = connect(station_library.db_path)
    try:
        station = _station(
            conn, "rock without Gamma Pop", discovery=0,
        )
        assert "Gamma Pop" in station["exclude_artists"]
        row = stations.station_row(conn, station["id"])
        profile = json.loads(row["profile_json"])
        profile["director_version"] = director.DIRECTOR_VERSION - 1
        conn.execute(
            "UPDATE stations SET profile_json=? WHERE id=?",
            (json.dumps(profile), station["id"]),
        )
        changed = stations.refresh_legacy_profiles(conn)
        assert changed >= 1
        refreshed = json.loads(
            stations.station_row(conn, station["id"])["profile_json"]
        )
        assert refreshed["exclude_artists"] == ["Gamma Pop"]
        assert refreshed["families"] == profile["families"]
        assert refreshed["director_version"] == director.DIRECTOR_VERSION
    finally:
        conn.close()
