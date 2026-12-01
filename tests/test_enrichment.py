from __future__ import annotations

import json
import shutil
import sqlite3

from app import enrichment, stations
from app.config import Config
from app.db import connect, init_db, now_iso
from app.research import Gate, ResearchContext, ResearchError


def _ctx(cfg: Config, conn):
    return ResearchContext(conn=conn, config=cfg, gate=Gate(cfg))


def _fake_artist(monkeypatch, *, name="Alpha Rock", genres=("hip hop",), related=("Gamma Pop",)):
    calls = {"n": 0}

    def fake(ctx, url, source):
        calls["n"] += 1
        if "/artist/?" in url:
            return {"artists": [{"id": "mbid-alpha", "name": name, "score": 100,
                                 "disambiguation": "test artist"}]}
        return {
            "name": name,
            "genres": [{"name": genre, "count": 10} for genre in genres],
            "tags": [],
            "relations": [
                {"type": "member of band", "artist": {"name": item, "id": "x"}}
                for item in related
            ],
        }

    monkeypatch.setattr("app.research._get_json", fake)
    return calls


def _fake_lyrics(monkeypatch, *, lyrics, title=None, album=None, artist=None, duration=None):
    calls = {"n": 0}

    def fake(ctx, url, source):
        calls["n"] += 1
        if "lrclib" in url:
            return [{
                "trackName": title or "",
                "artistName": artist or "",
                "albumName": album or "",
                "duration": duration,
                "instrumental": False,
                "plainLyrics": lyrics,
                "syncedLyrics": None,
            }]
        return {"lyrics": lyrics}

    monkeypatch.setattr("app.research._get_json", fake)
    return calls


def _track(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def test_artist_enrichment_applies_to_many_tracks_and_persists(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    calls = _fake_artist(monkeypatch, name="Alpha Rock", genres=("hip hop",))
    try:
        before = conn.execute(
            "SELECT count(*) FROM tracks WHERE artist='Alpha Rock'"
        ).fetchone()[0]
        assert before >= 4
        assert enrichment.enrich_artist(conn, "Alpha Rock", _ctx(station_library, conn)) == "enriched"
        rows = conn.execute(
            "SELECT genre_family, enrichment_source, enrichment_confidence "
            "FROM tracks WHERE artist='Alpha Rock'"
        ).fetchall()
        assert rows and all(r["genre_family"] == "hiphop" for r in rows)
        assert all(r["enrichment_source"] == "musicbrainz" for r in rows)
        assert calls["n"] == 2

        # A second run reuses persisted knowledge and does not hit the network.
        assert enrichment.enrich_artist(conn, "Alpha Rock", _ctx(station_library, conn)) == "cached"
        assert calls["n"] == 2
    finally:
        conn.close()

    conn = connect(station_library.db_path)
    try:
        artist = conn.execute(
            "SELECT status, manual_override, families_json FROM artist_enrichment "
            "WHERE artist_key='alpha rock'"
        ).fetchone()
        assert artist["status"] == "enriched"
        assert artist["manual_override"] == 0
        assert "hiphop" in json.loads(artist["families_json"])
        assert conn.execute(
            "SELECT count(*) FROM track_enrichment te JOIN tracks t ON t.id=te.track_id "
            "WHERE t.artist='Alpha Rock' AND te.source='musicbrainz'"
        ).fetchone()[0] >= 4
    finally:
        conn.close()


def test_manual_overrides_are_authoritative_and_recording_specific(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        alpha = conn.execute(
            "SELECT uid FROM tracks WHERE artist='Alpha Rock' ORDER BY id LIMIT 1"
        ).fetchone()["uid"]
        # Artist-level manual correction: all Alpha tracks become hip-hop.
        enrichment.set_artist_override(
            conn, "Alpha Rock",
            {"genres": ["hip hop"], "families": ["hiphop"], "moods": ["upbeat"], "energy": 0.8},
        )
        rows = conn.execute(
            "SELECT uid, genre_family FROM tracks WHERE artist='Alpha Rock'"
        ).fetchall()
        assert all(r["genre_family"] == "hiphop" for r in rows)
        # One recording-specific correction must stay independent.
        enrichment.set_track_override(
            conn, alpha,
            {"genre": "Blues", "families": ["blues"], "safety_status": "unsafe",
             "note": "recording-specific"},
        )
        assert conn.execute(
            "SELECT genre_family FROM tracks WHERE uid=?", (alpha,)
        ).fetchone()[0] == "blues"
        # A forced research run must not replace the artist or track manual override.
        _fake_artist(monkeypatch, name="Alpha Rock", genres=("punk",))
        assert enrichment.enrich_artist(
            conn, "Alpha Rock", _ctx(station_library, conn), force=True
        ) in {"reviewed", "cached"}
        assert conn.execute(
            "SELECT genre_family FROM tracks WHERE uid=?", (alpha,)
        ).fetchone()[0] == "blues"
        others = conn.execute(
            "SELECT genre_family FROM tracks WHERE artist='Alpha Rock' AND uid<>?", (alpha,)
        ).fetchall()
        assert all(r["genre_family"] == "hiphop" for r in others)

        # Track-level safety is also authoritative.
        beta_row = conn.execute(
            "SELECT uid, genre_family FROM tracks WHERE artist='Beta Rock' ORDER BY id LIMIT 1"
        ).fetchone()
        beta = beta_row["uid"]
        enrichment.set_track_override(conn, beta, {"safety_status": "safe"})
        assert enrichment.enrich_track(
            conn, beta, _ctx(station_library, conn), force=True
        ) == "reviewed"
        beta_after = conn.execute(
            "SELECT safety_status, safety_source, genre_family FROM tracks WHERE uid=?", (beta,)
        ).fetchone()
        assert beta_after["safety_status"] == "safe"
        assert beta_after["genre_family"] == beta_row["genre_family"]
    finally:
        conn.close()


def test_wrong_genre_tag_is_overridden_and_changes_station_membership(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT uid, id FROM tracks WHERE artist='Alpha Rock' ORDER BY id LIMIT 1"
        ).fetchone()
        uid = row["uid"]
        # Simulate the kind of misleading tag this library contains: a rock/
        # hip-hop recording tagged Blues.
        conn.execute(
            "UPDATE tracks SET genre='Blues', base_genre_family='blues', "
            "base_genre_family2=NULL, genre_family='blues', genre_family2=NULL "
            "WHERE id=?", (row["id"],),
        )
        blues = stations.create_station(conn, description="blues", discovery=0)
        before = stations.playlist(conn, stations.station_row(conn, blues["id"]), 10)
        assert uid in {item["uid"] for item in before["items"]}

        _fake_artist(monkeypatch, name="Alpha Rock", genres=("hip hop",))
        enrichment.enrich_artist(conn, "Alpha Rock", _ctx(station_library, conn))
        assert conn.execute(
            "SELECT genre_family FROM tracks WHERE id=?", (row["id"],)
        ).fetchone()[0] == "hiphop"

        after = stations.playlist(conn, stations.station_row(conn, blues["id"]), 10)
        assert uid not in {item["uid"] for item in after["items"]}
        hiphop = stations.create_station(conn, description="hip hop", discovery=0)
        after_hiphop = stations.playlist(conn, stations.station_row(conn, hiphop["id"]), 200)
        assert uid in {item["uid"] for item in after_hiphop["items"]}
    finally:
        conn.close()


def test_online_lyrics_classification_and_cache_hit(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT uid, title, artist, album, duration FROM tracks "
            "WHERE artist='Beta Rock' AND title='Unknown Safety' LIMIT 1"
        ).fetchone()
        assert row is not None
        clean = "This is a clean lyric line. " * 6
        calls = _fake_lyrics(
            monkeypatch, lyrics=clean, title=row["title"], artist=row["artist"],
            album=row["album"], duration=row["duration"],
        )
        assert enrichment.enrich_track(
            conn, row["uid"], _ctx(station_library, conn)
        ) == "enriched"
        enriched = conn.execute(
            "SELECT safety_status, safety_reason, safety_source, safety_confidence "
            "FROM tracks WHERE uid=?", (row["uid"],)
        ).fetchone()
        assert enriched["safety_status"] == "safe"
        assert enriched["safety_source"] == "lrclib"
        assert calls["n"] == 1
        assert enrichment.enrich_track(
            conn, row["uid"], _ctx(station_library, conn)
        ) == "cached"
        assert calls["n"] == 1
        assert conn.execute(
            "SELECT lyrics_source, lyrics_match FROM track_enrichment te "
            "JOIN tracks t ON t.id=te.track_id WHERE t.uid=?", (row["uid"],)
        ).fetchone()["lyrics_source"] == "lrclib"
    finally:
        conn.close()


def test_clean_and_explicit_versions_are_not_interchangeable(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT uid, id, title, artist, album, duration FROM tracks "
            "WHERE artist='Beta Rock' AND title='Unknown Safety' LIMIT 1"
        ).fetchone()
        conn.execute(
            "UPDATE tracks SET title='Version Test (Clean)', album='Version Album (Clean)', "
            "explicit_tag=0 WHERE id=?", (row["id"],),
        )
        # The only candidate is the explicit edit. It must not establish safety
        # (or unsafety) for the clean recording.
        _fake_lyrics(
            monkeypatch, lyrics=("dirty word fuck " * 20), title="Version Test (Explicit)",
            artist=row["artist"], album="Version Album (Explicit)", duration=row["duration"],
        )
        enrichment.enrich_track(conn, row["uid"], _ctx(station_library, conn), force=True)
        status = conn.execute(
            "SELECT safety_status, safety_reason FROM tracks WHERE uid=?", (row["uid"],)
        ).fetchone()
        assert status["safety_status"] == "unknown"
        assert status["safety_reason"] in {"no_match", "version_unconfirmed"}
    finally:
        conn.close()


def test_web_outage_does_not_break_station_or_playback_selection(station_library, monkeypatch):
    def down(ctx, url, source):
        raise ResearchError("simulated outage")

    monkeypatch.setattr("app.research._get_json", down)
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT uid FROM tracks WHERE artist='Beta Rock' AND title='Unknown Safety' LIMIT 1"
        ).fetchone()
        assert enrichment.enrich_track(
            conn, row["uid"], _ctx(station_library, conn)
        ) in {"enriched", "error"}
        assert conn.execute(
            "SELECT safety_status FROM tracks WHERE uid=?", (row["uid"],)
        ).fetchone()[0] == "unknown"
        station = stations.create_station(conn, description="music")
        playlist = stations.playlist(conn, stations.station_row(conn, station["id"]), 10)
        assert playlist["count"] >= 1
        assert enrichment.enrich_artist(
            conn, "Beta Rock", _ctx(station_library, conn)
        ) == "error"
        # Playback selection is independent of research failures.
        assert stations.playlist(conn, stations.station_row(conn, station["id"]), 10)["count"] >= 1
    finally:
        conn.close()


def test_enrichment_survives_backup_and_restore(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        _fake_artist(monkeypatch, name="Alpha Rock", genres=("hip hop",))
        enrichment.enrich_artist(conn, "Alpha Rock", _ctx(station_library, conn))
        enrichment.set_track_override(conn, conn.execute(
            "SELECT uid FROM tracks WHERE artist='Alpha Rock' LIMIT 1"
        ).fetchone()["uid"], {"safety_status": "safe"})
    finally:
        conn.close()

    backup = station_library.data_dir / "backup.sqlite3"
    src = sqlite3.connect(station_library.db_path)
    dst = sqlite3.connect(backup)
    src.backup(dst)
    dst.close()
    src.close()

    copied = station_library.data_dir / "restored.sqlite3"
    shutil.copyfile(backup, copied)
    init_db(copied)
    restored = connect(copied)
    try:
        assert restored.execute(
            "SELECT count(*) FROM artist_enrichment WHERE status='enriched'"
        ).fetchone()[0] >= 1
        assert restored.execute(
            "SELECT count(*) FROM track_enrichment WHERE manual_override=1"
        ).fetchone()[0] >= 1
        assert restored.execute(
            "SELECT count(*) FROM tracks WHERE artist='Alpha Rock' AND genre_family='hiphop'"
        ).fetchone()[0] >= 1
    finally:
        restored.close()


def test_enriched_collaborations_are_not_similarity_evidence(station_library):
    conn = connect(station_library.db_path)
    try:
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
            conn, ["Alpha Rock"], ["alternative", "rock"], None, None
        )
        # A collaboration or shared personnel relation is not musical identity.
        assert "Gamma Pop" not in related
        assert "Beta Rock" in related
        # An explicit influence is credible supporting evidence and is cached
        # with provenance; it can make a related artist eligible.
        conn.execute(
            "UPDATE artist_enrichment SET influences_json=? WHERE artist_key='alpha rock'",
            (json.dumps([{"name": "Gamma Pop", "type": "influenced by"}]),),
        )
        related = stations._compute_related(
            conn, ["Alpha Rock"], ["alternative", "rock"], None, None,
        )
        assert "Gamma Pop" in related
    finally:
        conn.close()


def test_scanner_full_rescan_preserves_enrichment(station_library, monkeypatch):
    from app.scanner import Scanner
    conn = connect(station_library.db_path)
    try:
        _fake_artist(monkeypatch, name="Alpha Rock", genres=("hip hop",))
        enrichment.enrich_artist(conn, "Alpha Rock", _ctx(station_library, conn))
        assert conn.execute(
            "SELECT genre_family FROM tracks WHERE artist='Alpha Rock' LIMIT 1"
        ).fetchone()[0] == "hiphop"
    finally:
        conn.close()
    result = Scanner(station_library).scan(full=True)
    assert result["errors"] == 0
    conn = connect(station_library.db_path)
    try:
        rows = conn.execute(
            "SELECT genre_family, base_genre_family FROM tracks WHERE artist='Alpha Rock'"
        ).fetchall()
        assert rows and all(r["genre_family"] == "hiphop" for r in rows)
        assert all(r["base_genre_family"] in {"punk", "rock"} for r in rows)
    finally:
        conn.close()


def test_enrichment_queue_is_bounded_and_research_runs_once(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        calls = _fake_artist(monkeypatch, name="Alpha Rock", genres=("hip hop",))
        assert enrichment.enqueue(conn, "artist", "alpha rock", priority=10,
                                  queue_max=2) is True
        assert enrichment.enqueue(conn, "artist", "alpha rock", priority=10,
                                  queue_max=2) is False
        assert enrichment.enqueue(conn, "artist", "beta rock", queue_max=2) is True
        assert enrichment.enqueue(conn, "artist", "gamma pop", queue_max=2) is False
        assert conn.execute(
            "SELECT count(*) FROM research_queue WHERE state='queued'"
        ).fetchone()[0] == 2

        manager = enrichment.EnrichmentManager(station_library)
        result = manager.process_pending(conn, limit=1)
        assert result in {"enriched", "cached"}
        assert calls["n"] == 2
        done = conn.execute(
            "SELECT count(*) FROM research_queue WHERE state='done'"
        ).fetchone()[0]
        assert done == 1
        # Processing the same persisted artist again is served from the DB, not
        # another MusicBrainz call.
        assert enrichment.enrich_artist(
            conn, "Alpha Rock", _ctx(station_library, conn)
        ) == "cached"
        assert calls["n"] == 2
    finally:
        conn.close()


def test_enrichment_api_override_and_enqueue(station_client):
    client = station_client
    status = client.get("/api/enrichment/status")
    assert status.status_code == 200
    data = status.json()
    assert data["version"] >= 1
    assert "safety_version" in data

    tracks = client.get("/api/tracks", params={"limit": 1}).json()["items"]
    uid = tracks[0]["uid"]
    override = client.put(
        f"/api/enrichment/track/{uid}",
        json={
            "genre": "Hip-hop", "families": ["hiphop"], "moods": ["moody"],
            "energy": 0.8, "safety_status": "safe", "note": "M3 API test",
        },
    )
    assert override.status_code == 200, override.text
    body = override.json()
    assert body["track"]["effective_genre_family"] == "hiphop"
    assert body["track"]["safety_status"] == "safe"
    assert body["track"]["safety_source"] == "manual"
    assert body["enrichment"]["manual_override"] is True

    provenance = client.get(f"/api/enrichment/track/{uid}")
    assert provenance.status_code == 200
    assert provenance.json()["enrichment"]["manual_override"] is True

    artist = client.put(
        "/api/enrichment/artist",
        params={"name": "Alpha Rock"},
        json={"genres": ["hip hop"], "families": ["hiphop"], "energy": 0.8},
    )
    assert artist.status_code == 200
    assert artist.json()["manual_override"] is True

    enqueued = client.post(
        "/api/enrichment/enqueue",
        json={"artists": ["Alpha Rock", "Beta Rock"], "limit": 5},
    )
    assert enqueued.status_code == 200
    assert "queue" in enqueued.json()

    cleared = client.delete(f"/api/enrichment/track/{uid}")
    assert cleared.status_code == 200
    assert cleared.json()["enrichment"]["manual_override"] is False
    cleared_artist = client.delete("/api/enrichment/artist", params={"name": "Alpha Rock"})
    assert cleared_artist.status_code == 200
    assert cleared_artist.json()["manual_override"] is False


def test_artist_knowledge_reaches_featured_credit(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT id, uid FROM tracks WHERE artist='Alpha Rock' ORDER BY id LIMIT 1"
        ).fetchone()
        conn.execute(
            "UPDATE tracks SET artist='Alpha Rock featuring Guest' WHERE id=?", (row["id"],)
        )
        _fake_artist(monkeypatch, name="Alpha Rock", genres=("hip hop",))
        enrichment.enrich_artist(conn, "Alpha Rock", _ctx(station_library, conn))
        track = conn.execute(
            "SELECT genre_family, enrichment_confidence FROM tracks WHERE id=?", (row["id"],)
        ).fetchone()
        assert track["genre_family"] == "hiphop"
        assert track["enrichment_confidence"] < 0.95
        te = conn.execute(
            "SELECT evidence_json, confidence FROM track_enrichment WHERE track_id=?",
            (row["id"],),
        ).fetchone()
        assert json.loads(te["evidence_json"]).get("collaboration_credit") is True
    finally:
        conn.close()


def test_explicit_recording_is_not_matched_to_clean_edit(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT uid, id, title, artist, album, duration FROM tracks "
            "WHERE artist='Beta Rock' AND title='Unknown Safety' LIMIT 1"
        ).fetchone()
        conn.execute(
            "UPDATE tracks SET title='Version Test', album='Version Album (Explicit)', "
            "explicit_tag=1 WHERE id=?", (row["id"],),
        )
        _fake_lyrics(
            monkeypatch, lyrics=("clean words " * 20), title="Version Test",
            artist=row["artist"], album="Version Album (Clean)", duration=row["duration"],
        )
        enrichment.enrich_track(conn, row["uid"], _ctx(station_library, conn), force=True)
        status = conn.execute(
            "SELECT safety_status, safety_reason FROM tracks WHERE uid=?", (row["uid"],)
        ).fetchone()
        assert status["safety_status"] == "unknown"
        assert status["safety_reason"] in {"no_match", "version_unconfirmed"}
    finally:
        conn.close()


def test_station_safety_candidates_are_bounded_track_only_and_deduplicated(station_library):
    conn = connect(station_library.db_path)
    try:
        station = stations.create_station(
            conn, description="music", discovery=0, work_safe="strict",
        )
        row = stations.station_row(conn, station["id"])
        before_artists = conn.execute(
            "SELECT count(*) FROM research_queue WHERE kind='artist'"
        ).fetchone()[0]
        added = stations.enqueue_safety_candidates(conn, row, limit=3)
        assert 0 < added <= 3
        queued = conn.execute(
            "SELECT kind, key, reason FROM research_queue "
            "WHERE reason='station_safety' AND state='queued'"
        ).fetchall()
        assert len(queued) == added
        assert all(item["kind"] == "track" for item in queued)
        assert conn.execute(
            "SELECT count(*) FROM research_queue WHERE kind='artist'"
        ).fetchone()[0] == before_artists
        uids = {item["key"] for item in queued}
        for uid in uids:
            track = conn.execute(
                "SELECT safety_status FROM tracks WHERE uid=?", (uid,)
            ).fetchone()
            assert track is not None
            assert (track["safety_status"] or "unknown") == "unknown"
        # A repeated sweep selects more work but must not duplicate a queued
        # track key.
        stations.enqueue_safety_candidates(conn, row, limit=3)
        all_queued = conn.execute(
            "SELECT key FROM research_queue WHERE reason='station_safety' "
            "AND state='queued'"
        ).fetchall()
        keys = [item["key"] for item in all_queued]
        assert len(keys) == len(set(keys))
    finally:
        conn.close()


def test_strict_claim_skips_unverified_queued_track(station_library):
    from app import sessions
    conn = connect(station_library.db_path)
    try:
        station = stations.create_station(
            conn, description="music", discovery=0, work_safe="strict",
        )
        session_id = sessions.create_session(conn, "strict-claim")["id"]
        stations.start_station(conn, session_id, station["id"])
        unknown = conn.execute(
            "SELECT id FROM tracks WHERE available=1 "
            "AND COALESCE(safety_status,'unknown')='unknown' LIMIT 1"
        ).fetchone()
        assert unknown is not None
        # Force an unknown item ahead of the station's safe queue.
        unknown_item = conn.execute(
            "INSERT INTO queue_items(session_id, position, track_id, status, station_id) "
            "VALUES(?,?,?, 'queued', ?)",
            (session_id, -1, int(unknown["id"]), station["id"]),
        ).lastrowid
        item = sessions.claim_next(conn, session_id)
        assert conn.execute(
            "SELECT status FROM queue_items WHERE id=?", (unknown_item,)
        ).fetchone()[0] == "rejected"
        if item is not None:
            assert item["kind"] != "music" or item.get("safety_status") == "safe"
    finally:
        conn.close()


def test_short_clean_lyrics_do_not_certify_safe(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT uid, title, artist, album, duration FROM tracks "
            "WHERE artist='Beta Rock' AND title='Unknown Safety' LIMIT 1"
        ).fetchone()
        _fake_lyrics(
            monkeypatch, lyrics="This is clean. " * 5,
            title=row["title"], artist=row["artist"], album=row["album"],
            duration=row["duration"],
        )
        enrichment.enrich_track(conn, row["uid"], _ctx(station_library, conn))
        got = conn.execute(
            "SELECT safety_status, safety_reason FROM tracks WHERE uid=?",
            (row["uid"],),
        ).fetchone()
        assert (got["safety_status"], got["safety_reason"]) == (
            "unknown", "lyrics_too_short",
        )
    finally:
        conn.close()


def test_ambiguous_lrclib_matches_stay_unknown(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT uid, title, artist, album, duration FROM tracks "
            "WHERE artist='Beta Rock' AND title='Unknown Safety' LIMIT 1"
        ).fetchone()

        def fake(ctx, url, source):
            base = {
                "trackName": row["title"], "artistName": row["artist"],
                "albumName": row["album"], "duration": row["duration"],
                "instrumental": False,
            }
            clean = "A clean verse that is long enough to be a real lyric line. " * 4
            other = "Another equally matched version with different clean words. " * 4
            return [{**base, "plainLyrics": clean, "syncedLyrics": None},
                    {**base, "plainLyrics": other, "syncedLyrics": None}]

        monkeypatch.setattr("app.research._get_json", fake)
        enrichment.enrich_track(conn, row["uid"], _ctx(station_library, conn))
        got = conn.execute(
            "SELECT safety_status, safety_reason FROM tracks WHERE uid=?",
            (row["uid"],),
        ).fetchone()
        assert (got["safety_status"], got["safety_reason"]) == (
            "unknown", "ambiguous_match",
        )
    finally:
        conn.close()


def test_lyrics_ovh_clean_text_is_only_unverified_support(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT uid, title, artist, album, duration FROM tracks "
            "WHERE artist='Beta Rock' AND title='Unknown Safety' LIMIT 1"
        ).fetchone()

        def fake(ctx, url, source):
            if "lrclib" in url:
                return []
            return {"lyrics": "This fallback has clean words but no recording match. " * 6}

        monkeypatch.setattr("app.research._get_json", fake)
        enrichment.enrich_track(conn, row["uid"], _ctx(station_library, conn))
        got = conn.execute(
            "SELECT safety_status, safety_reason, safety_source FROM tracks WHERE uid=?",
            (row["uid"],),
        ).fetchone()
        assert got["safety_status"] == "unknown"
        assert got["safety_reason"] == "unverified_source"
        assert got["safety_source"] == "lyrics_ovh"
    finally:
        conn.close()


def test_existing_lyrics_ovh_safe_rows_are_downgraded(station_library):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT id FROM tracks WHERE artist='Beta Rock' LIMIT 1"
        ).fetchone()
        conn.execute(
            "UPDATE tracks SET safety_status='safe', safety_reason='lyrics_clean', "
            "safety_source='lyrics_ovh', safety_confidence=0.55 WHERE id=?",
            (row["id"],),
        )
        changed = enrichment.downgrade_unverified_external_safety(conn)
        assert changed == 1
        got = conn.execute(
            "SELECT safety_status, safety_reason FROM tracks WHERE id=?",
            (row["id"],),
        ).fetchone()
        assert (got["safety_status"], got["safety_reason"]) == (
            "unknown", "unverified_source",
        )
    finally:
        conn.close()
