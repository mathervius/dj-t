from __future__ import annotations

import time

import httpx

from app.db import connect


def _wait_for(predicate, timeout=10.0, interval=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def test_http_stream_plays_multiple_tracks(live_server, scanned):
    base = live_server
    session = httpx.post(f"{base}/api/sessions", json={"name": "stream-test"}).json()
    track = httpx.get(f"{base}/api/tracks", params={"q": "First"}).json()["items"][0]
    queued = httpx.post(
        f"{base}/api/sessions/{session['id']}/queue",
        json={"track_uid": track["uid"], "replace": True},
    )
    assert queued.status_code == 200

    received = 0
    deadline = time.time() + 10
    with httpx.Client(timeout=httpx.Timeout(10.0, read=10.0)) as client:
        with client.stream("GET", f"{base}/stream/{session['token']}") as response:
            assert response.status_code == 200
            assert "audio/mpeg" in response.headers["content-type"]
            for chunk in response.iter_bytes():
                received += len(chunk)
                if time.time() > deadline or received >= 200_000:
                    break
    assert received > 10_000

    conn = connect(scanned.db_path)
    try:
        played = _wait_for(
            lambda: conn.execute(
                "SELECT count(*) FROM play_history WHERE session_id=? AND completed=1",
                (session["id"],),
            ).fetchone()[0] >= 2,
            timeout=8,
        )
        assert played, "expected at least two completed tracks"
        item = conn.execute(
            "SELECT status FROM queue_items WHERE session_id=? ORDER BY position LIMIT 1",
            (session["id"],),
        ).fetchone()
        assert item["status"] == "played"
    finally:
        conn.close()


def test_corrupt_track_is_rejected_and_stream_continues(live_server, scanned):
    base = live_server
    corrupt_path = scanned.music_dir / "Artist Three" / "Broken" / "bad.mp3"
    st = corrupt_path.stat()
    conn = connect(scanned.db_path)
    try:
        conn.execute(
            """INSERT INTO tracks(uid, path, rel_path, title, artist, format, size,
                                  mtime_ns, inode, device, available, added_at, updated_at)
               VALUES('corrupt-test', ?, 'Artist Three/Broken/bad.mp3', 'Broken', 'Artist Three',
                      'MP3', ?, ?, ?, ?, 1, datetime('now'), datetime('now'))""",
            (str(corrupt_path), st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev),
        )
        corrupt_id = conn.execute("SELECT id FROM tracks WHERE uid='corrupt-test'").fetchone()[0]
        good = conn.execute("SELECT id FROM tracks WHERE title='First'").fetchone()[0]
        session = conn.execute(
            "INSERT INTO sessions(token, name, state, created_at, updated_at) "
            "VALUES('corrupt-token', 'corrupt', 'playing', datetime('now'), datetime('now'))"
        )
        sid = session.lastrowid
        conn.execute(
            "INSERT INTO queue_items(session_id, position, track_id, status) VALUES(?,1,?,'queued')",
            (sid, corrupt_id),
        )
        conn.execute(
            "INSERT INTO queue_items(session_id, position, track_id, status) VALUES(?,2,?,'queued')",
            (sid, good),
        )
    finally:
        conn.close()

    received = 0
    deadline = time.time() + 6
    with httpx.Client(timeout=httpx.Timeout(10.0, read=10.0)) as client:
        with client.stream("GET", f"{base}/stream/corrupt-token") as response:
            assert response.status_code == 200
            for chunk in response.iter_bytes():
                received += len(chunk)
                if time.time() > deadline or received >= 120_000:
                    break
    assert received > 5_000

    conn = connect(scanned.db_path)
    try:
        rejected = _wait_for(
            lambda: conn.execute(
                "SELECT status FROM queue_items WHERE session_id=? AND track_id=?",
                (sid, corrupt_id),
            ).fetchone()["status"] == "rejected",
            timeout=8,
        )
        assert rejected, "corrupt track was not rejected"
        played = _wait_for(
            lambda: conn.execute(
                "SELECT count(*) FROM play_history WHERE session_id=? AND completed=1",
                (sid,),
            ).fetchone()[0] >= 1,
            timeout=8,
        )
        assert played, "stream did not continue after the corrupt track"
    finally:
        conn.close()


def test_stream_reconnect_preserves_session_and_queue(live_server, scanned):
    base = live_server
    session = httpx.post(f"{base}/api/sessions", json={"name": "reconnect-test"}).json()
    track = httpx.get(f"{base}/api/tracks", params={"q": "First"}).json()["items"][0]
    queued = httpx.post(
        f"{base}/api/sessions/{session['id']}/queue",
        json={"track_uid": track["uid"], "replace": True},
    )
    assert queued.status_code == 200

    with httpx.Client(timeout=httpx.Timeout(10.0, read=10.0)) as client:
        with client.stream("GET", f"{base}/stream/{session['token']}") as response:
            for chunk in response.iter_bytes():
                if chunk:
                    break
    time.sleep(0.4)

    state = httpx.get(f"{base}/api/sessions/{session['id']}").json()
    assert state["state"] == "playing"
    assert state["current"] is not None
    assert len(state["queue"]) >= 1
    before = state["current"]["uid"]

    received = 0
    with httpx.Client(timeout=httpx.Timeout(10.0, read=10.0)) as client:
        with client.stream("GET", f"{base}/stream/{session['token']}") as response:
            assert response.status_code == 200
            for chunk in response.iter_bytes():
                received += len(chunk)
                if received >= 8_000:
                    break
    assert received > 0

    after = httpx.get(f"{base}/api/sessions/{session['id']}").json()
    assert after["state"] == "playing"
    assert after["current"] is not None
    # The same track is still current (or the queue advanced naturally); the
    # session and its station/queue state were not lost by the disconnect.
    assert after["current"]["uid"] == before
    assert len(after["queue"]) >= 1
