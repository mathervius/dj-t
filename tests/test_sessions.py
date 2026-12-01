from __future__ import annotations

from app.db import connect
from app import sessions


def test_create_queue_and_skip(scanned):
    conn = connect(scanned.db_path)
    try:
        created = sessions.create_session(conn, "test")
        sid = created["id"]
        track = conn.execute("SELECT uid FROM tracks WHERE title='First'").fetchone()
        state = sessions.enqueue(conn, sid, track["uid"], replace=True)
        assert state["state"] == "playing"
        assert state["current"] is None
        assert len(state["queue"]) >= 1
        first_item = state["queue"][0]
        assert first_item["title"] == "First"
        assert first_item["status"] == "queued"

        claimed = sessions.claim_next(conn, sid)
        assert claimed is not None
        assert claimed["title"] == "First"
        state = sessions.state(conn, sid)
        assert state["current"]["title"] == "First"
        assert state["current"]["status"] == "playing"

        assert sessions.skip_current(conn, sid) is True
        state = sessions.state(conn, sid)
        assert state["current"] is None
        skipped = conn.execute(
            "SELECT status FROM queue_items WHERE session_id=? AND status='skipped'", (sid,)
        ).fetchall()
        assert len(skipped) == 1
        assert conn.execute(
            "SELECT count(*) FROM play_history WHERE session_id=? AND completed=0", (sid,)
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_queue_replace_and_append(scanned):
    conn = connect(scanned.db_path)
    try:
        sid = sessions.create_session(conn, None)["id"]
        first = conn.execute("SELECT uid FROM tracks WHERE title='First'").fetchone()["uid"]
        second = conn.execute("SELECT uid FROM tracks WHERE title='Second'").fetchone()["uid"]
        sessions.enqueue(conn, sid, first, replace=True)
        state = sessions.enqueue(conn, sid, second, replace=True)
        queued = [item for item in state["queue"] if item["status"] == "queued"]
        assert queued[0]["title"] == "Second"
        # The old selection was skipped, not left in the queue.
        assert all(item["title"] != "First" or item["status"] != "queued" for item in state["queue"])
        old = conn.execute(
            "SELECT count(*) FROM queue_items WHERE session_id=? AND status='skipped'", (sid,)
        ).fetchone()[0]
        assert old >= 1
    finally:
        conn.close()


def test_recover_interrupted_session(scanned):
    conn = connect(scanned.db_path)
    try:
        sid = sessions.create_session(conn, None)["id"]
        track = conn.execute("SELECT uid FROM tracks WHERE title='First'").fetchone()["uid"]
        sessions.enqueue(conn, sid, track, replace=True)
        claimed = sessions.claim_next(conn, sid)
        assert claimed is not None
        assert sessions.update_progress(conn, sid, claimed["item_id"], 9.25) is True
        # Simulate a process dying mid-track.
        conn.execute("UPDATE sessions SET state='playing' WHERE id=?", (sid,))
        assert sessions.recover_sessions(conn) == 1
        state = sessions.state(conn, sid)
        assert state["state"] == "paused"
        assert state["current"] is not None
        assert state["current"]["uid"] == track
        assert state["position_seconds"] == 9.25
        row = conn.execute(
            "SELECT status FROM queue_items WHERE session_id=? AND track_id=(SELECT id FROM tracks WHERE uid=?)",
            (sid, track),
        ).fetchone()
        assert row["status"] == "playing"
    finally:
        conn.close()


def test_session_api(client):
    created = client.post("/api/sessions", json={"name": "api-test"})
    assert created.status_code == 201
    body = created.json()
    sid = body["id"]
    assert body["token"]

    track = client.get("/api/tracks", params={"q": "First"}).json()["items"][0]
    queued = client.post(f"/api/sessions/{sid}/queue",
                         json={"track_uid": track["uid"], "replace": True})
    assert queued.status_code == 200
    assert queued.json()["queue"][0]["title"] == "First"

    skipped = client.post(f"/api/sessions/{sid}/skip")
    assert skipped.status_code == 200
    assert skipped.json()["queue"][0]["title"] != "First" or skipped.json()["queue"][0]["status"] != "queued"

    assert client.post(f"/api/sessions/{sid}/pause").json()["state"] == "paused"
    assert client.post(f"/api/sessions/{sid}/play").json()["state"] == "playing"
    assert client.get("/api/sessions/999999").status_code == 404
