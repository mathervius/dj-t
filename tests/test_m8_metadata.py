from __future__ import annotations

import hashlib
import json
from dataclasses import replace

from fastapi.testclient import TestClient

from app import enrichment, jobs, lyrics, metadata, stations
from app.db import connect
from app.main import create_app


def _uid(conn, artist, title=None):
    if title:
        return conn.execute(
            "SELECT uid FROM tracks WHERE artist=? AND title=?", (artist, title)
        ).fetchone()["uid"]
    return conn.execute(
        "SELECT uid FROM tracks WHERE artist=? ORDER BY id LIMIT 1", (artist,)
    ).fetchone()["uid"]


def test_admin_metadata_endpoints_are_admin_only(station_library):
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
    listener = TestClient(app)
    assert listener.post("/api/auth/login", json={
        "username": "Listener", "password": "listener-pass-9",
    }).status_code == 200
    anonymous = TestClient(app)

    assert admin.get("/api/admin/metadata/status").status_code == 200
    dashboard = admin.get("/api/admin/metadata/dashboard")
    assert dashboard.status_code == 200
    assert "worker" in dashboard.json()
    assert "coverage" in dashboard.json()
    assert listener.get("/api/admin/metadata/status").status_code == 403
    assert anonymous.get("/api/admin/metadata/status").status_code == 401
    assert anonymous.get("/api/admin/metadata/dashboard").status_code == 401
    assert listener.get("/api/admin/metadata/artists").status_code == 403
    assert anonymous.get("/api/admin/metadata/artists").status_code == 401

    artists = admin.get("/api/admin/metadata/artists").json()
    assert artists["items"]
    uid = admin.get(
        "/api/admin/metadata/tracks?artist=Alpha%20Rock&limit=1"
    ).json()["items"][0]["uid"]
    detail = admin.get(f"/api/admin/metadata/tracks/{uid}")
    assert detail.status_code == 200
    assert "lyrics" in detail.json()
    saved = admin.put(
        f"/api/admin/metadata/tracks/{uid}/lyrics",
        json={"text": "clean admin lyrics " * 20, "complete": True},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["lyrics"]["source"] == "manual"
    assert listener.put(
        f"/api/admin/metadata/tracks/{uid}/lyrics",
        json={"text": "no", "complete": True},
    ).status_code == 403


def test_metadata_control_center_assets_are_present(station_client):
    page = station_client.get("/")
    assert page.status_code == 200
    assert 'id="metadata-screen"' in page.text
    assert 'id="metadata-menu"' in page.text
    js = station_client.get("/static/app.js", params={"v": "m6.7.0"})
    assert js.status_code == 200
    assert "admin/metadata" in js.text
    assert "Metadata Control Center" in page.text


def test_album_job_is_accepted_visible_and_deduplicated(station_library):
    conn = connect(station_library.db_path)
    try:
        first = metadata.batch(
            conn, scope="album", mode="metadata", artist="Alpha Rock",
            album="Alpha Rock Album A", limit=20, queue_max=50,
        )
        job = first["job"]
        assert job["status"] in {"queued", "processing"}
        assert job["requested_tracks"] == 4
        assert job["processed_tracks"] == 0
        second = metadata.batch(
            conn, scope="album", mode="metadata", artist="Alpha Rock",
            album="Alpha Rock Album A", limit=20, queue_max=50,
        )
        assert second["deduplicated"] is True
        assert second["job"]["id"] == job["id"]

        items = conn.execute(
            "SELECT uid FROM metadata_job_tracks WHERE job_id=?",
            (job["id"],),
        ).fetchall()
        for item in items:
            jobs.track_finished(conn, item["uid"])
        finished = jobs.serialize(conn, job["id"])
        assert finished["processed_tracks"] == 4
        assert finished["status"] in {"completed", "partially_completed"}
        assert finished["message"]
    finally:
        conn.close()


def test_manual_lyrics_persist_and_classify_all_three_states(station_library):
    conn = connect(station_library.db_path)
    try:
        uid = _uid(conn, "Beta Rock")
        clean = "clean words for this song " * 10
        row = lyrics.set_manual(conn, uid, clean, complete=True)
        assert row["source"] == "manual"
        assert row["status"] == "complete"
        assert row["manual_override"] is True
        assert conn.execute(
            "SELECT safety_status FROM tracks WHERE uid=?", (uid,)
        ).fetchone()[0] == "safe"
        assert lyrics.get(conn, uid)["text"].startswith("clean words")

        unsafe = lyrics.set_manual(conn, uid, "fuck this noise", complete=True)
        assert unsafe["safety_status"] == "unsafe"
        assert conn.execute(
            "SELECT safety_status FROM tracks WHERE uid=?", (uid,)
        ).fetchone()[0] == "unsafe"

        incomplete = lyrics.set_manual(conn, uid, "short words", complete=False)
        assert incomplete["status"] == "partial"
        assert incomplete["safety_status"] == "unknown"
        assert conn.execute(
            "SELECT safety_status FROM tracks WHERE uid=?", (uid,)
        ).fetchone()[0] == "unknown"
    finally:
        conn.close()


def test_manual_safety_override_wins_over_reclassification(station_library):
    conn = connect(station_library.db_path)
    try:
        uid = _uid(conn, "Beta Rock")
        lyrics.set_manual(conn, uid, "fuck this noise", complete=True)
        enrichment.set_track_override(conn, uid, {"safety_status": "safe"})
        lyrics.reclassify(conn, uid, force=True)
        assert conn.execute(
            "SELECT safety_status, safety_source FROM tracks WHERE uid=?", (uid,)
        ).fetchone()[:2] == ("safe", "manual")
        assert lyrics.get(conn, uid)["safety_status"] == "unsafe"

        enrichment.set_track_override(conn, uid, {
            "genre": "Punk", "subgenre": "punk", "families": ["punk"],
        })
        enrichment.clear_track_safety_override(conn, uid)
        lyrics.reclassify(conn, uid, force=True)
        assert conn.execute(
            "SELECT safety_status FROM tracks WHERE uid=?", (uid,)
        ).fetchone()[0] == "unsafe"
        te = conn.execute(
            "SELECT track_enrichment.manual_override, track_enrichment.genre FROM track_enrichment "
            "JOIN tracks ON tracks.id=track_enrichment.track_id WHERE tracks.uid=?",
            (uid,),
        ).fetchone()
        assert te["manual_override"] == 1
        assert te["genre"] == "Punk"
    finally:
        conn.close()


def test_work_safe_playlist_uses_updated_lyrics_classification(station_library):
    conn = connect(station_library.db_path)
    try:
        station = stations.create_station(conn, description="music", work_safe="strict")
        uid = _uid(conn, "Beta Rock")
        lyrics.set_manual(
            conn, uid, "clean lyrics " * 20, complete=True,
        )
        before = stations.playlist(conn, stations.station_row(conn, station["id"]), 64)
        assert any(item["uid"] == uid for item in before["items"])

        lyrics.set_manual(conn, uid, "fuck this noise", complete=True)
        after = stations.playlist(conn, stations.station_row(conn, station["id"]), 64)
        assert all(item["uid"] != uid for item in after["items"])
        assert conn.execute(
            "SELECT safety_status FROM tracks WHERE uid=?", (uid,)
        ).fetchone()[0] == "unsafe"
    finally:
        conn.close()


def test_manual_metadata_does_not_modify_the_audio_file(station_library):
    conn = connect(station_library.db_path)
    try:
        row = conn.execute(
            "SELECT uid, path FROM tracks WHERE artist='Alpha Rock' AND available=1 LIMIT 1"
        ).fetchone()
        before = hashlib.sha256(open(row["path"], "rb").read()).hexdigest()
        metadata.save_track_metadata(conn, row["uid"], {
            "genre": "Punk Rock", "subgenre": "punk", "families": ["punk"],
            "moods": ["upbeat"], "energy": 0.8, "note": "admin correction",
        })
        after = hashlib.sha256(open(row["path"], "rb").read()).hexdigest()
        assert before == after
        detail = metadata.track_detail(conn, row["uid"])
        assert detail["enrichment"]["genre"] == "Punk Rock"
        assert detail["enrichment"]["manual_override"] is True
    finally:
        conn.close()


def test_bounded_lyrics_batch_is_resumable(station_library):
    conn = connect(station_library.db_path)
    try:
        first = metadata.batch(
            conn, scope="library", mode="lyrics", limit=3, queue_max=50,
        )
        assert first["enqueued"] <= 3
        assert first["next_after_id"] > 0
        second = metadata.batch(
            conn, scope="library", mode="lyrics",
            after_id=first["next_after_id"], limit=3, queue_max=50,
        )
        assert second["enqueued"] <= 3
        assert second["next_after_id"] >= first["next_after_id"]
        queued = conn.execute(
            "SELECT count(*) FROM research_queue WHERE kind='track' AND state='queued'"
        ).fetchone()[0]
        assert queued > 0
    finally:
        conn.close()


def test_external_lyrics_result_is_persisted_and_classified(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        uid = _uid(conn, "Beta Rock")

        def fake_research(ctx, track, **kwargs):
            assert kwargs.get("include_text") is True
            return {
                "status": "safe", "reason": "lyrics_clean", "confidence": 0.85,
                "source": "lrclib", "instrumental": False,
                "lyrics_text": "clean external lyrics " * 20,
                "lyrics_hash": "hash", "lyrics_chars": 420,
                "evidence": {"match_score": 0.95, "url": "https://example.test"},
            }

        monkeypatch.setattr(lyrics, "read_local_lyrics", lambda path: (None, "local"))
        monkeypatch.setattr(lyrics, "research_lyrics", fake_research)
        result = lyrics.fetch_external(conn, uid, object(), force=True)
        assert result["source"] == "lrclib"
        assert result["status"] == "complete"
        assert result["safety_status"] == "safe"
        assert conn.execute(
            "SELECT safety_status FROM tracks WHERE uid=?", (uid,)
        ).fetchone()[0] == "safe"
    finally:
        conn.close()


def test_background_worker_processes_lyrics_jobs_and_coverage_is_paused_by_default(
    station_library, monkeypatch,
):
    conn = connect(station_library.db_path)
    try:
        uid = _uid(conn, "Beta Rock")
        assert lyrics.coverage_paused(conn) is True
        calls = []

        def fake_fetch(conn_arg, uid_arg, ctx, force=False):
            calls.append(uid_arg)
            return {"status": "complete"}

        monkeypatch.setattr(lyrics, "fetch_external", fake_fetch)
        enrichment.enqueue_track_only(
            conn, uid, reason="lyrics", force=True, queue_max=20,
        )
        manager = enrichment.EnrichmentManager(station_library)
        result = manager.process_pending(conn, limit=1)
        assert result == "lyrics_done"
        assert calls == [uid]
        assert conn.execute(
            "SELECT state FROM research_queue WHERE kind='track' AND key=?", (uid,)
        ).fetchone()[0] == "done"
        lyrics.set_coverage_paused(conn, False)
        assert lyrics.coverage_paused(conn) is False
    finally:
        conn.close()


def test_coverage_cursor_does_not_get_stuck_on_finished_tracks(station_library):
    conn = connect(station_library.db_path)
    try:
        lyrics.set_coverage_paused(conn, False)
        first = lyrics.enqueue_coverage(conn, limit=2, queue_max=50)
        assert first == 2
        first_cursor = int(conn.execute(
            "SELECT value FROM settings WHERE key='enrich_coverage_after_id'"
        ).fetchone()[0])
        conn.execute("UPDATE research_queue SET state='done'")
        second = lyrics.enqueue_coverage(conn, limit=2, queue_max=50)
        second_cursor = int(conn.execute(
            "SELECT value FROM settings WHERE key='enrich_coverage_after_id'"
        ).fetchone()[0])
        assert second == 2
        assert second_cursor > first_cursor
    finally:
        conn.close()


def test_retry_requeues_failed_jobs_without_touching_playback(station_library):
    conn = connect(station_library.db_path)
    try:
        metadata.batch(conn, scope="library", mode="lyrics", limit=2, queue_max=20)
        conn.execute("UPDATE research_queue SET state='failed', last_error='network'")
        result = metadata.retry_failed(conn)
        assert result["queue_reset"] >= 1
        assert conn.execute(
            "SELECT count(*) FROM research_queue WHERE state='queued'"
        ).fetchone()[0] >= 1
        assert conn.execute(
            "SELECT count(*) FROM research_queue WHERE state='failed'"
        ).fetchone()[0] == 0
    finally:
        conn.close()
