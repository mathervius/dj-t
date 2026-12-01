from __future__ import annotations

import time

import httpx


def _session(base: str) -> dict:
    response = httpx.post(f"{base}/api/sessions", json={"name": "track-mode"})
    assert response.status_code == 201, response.text
    return response.json()


def _queue_first(base: str, session: dict) -> str:
    track = httpx.get(f"{base}/api/tracks", params={"q": "First"}).json()["items"][0]
    queued = httpx.post(
        f"{base}/api/sessions/{session['id']}/queue",
        json={"track_uid": track["uid"], "replace": True},
    )
    assert queued.status_code == 200, queued.text
    return track["uid"]


def test_delayed_client_does_not_advance_server_queue(live_server):
    base = live_server
    session = _session(base)
    uid = _queue_first(base, session)

    claimed = httpx.post(f"{base}/api/sessions/{session['id']}/claim")
    assert claimed.status_code == 200
    state = claimed.json()
    item = state["current"]
    assert item is not None
    assert item["uid"] == uid
    assert state["position_seconds"] == 0

    # Simulate a client that is buffering and has not acknowledged playback.
    time.sleep(1.5)
    later = httpx.get(f"{base}/api/sessions/{session['id']}").json()
    assert later["current"]["item_id"] == item["item_id"]
    assert later["current"]["uid"] == uid
    assert later["history"] == []
    assert later["state"] == "playing"

    progress = httpx.post(
        f"{base}/api/sessions/{session['id']}/progress",
        json={"item_id": item["item_id"], "position": 12.25},
    )
    assert progress.status_code == 200 and progress.json()["ok"] is True
    assert httpx.get(f"{base}/api/sessions/{session['id']}").json()["position_seconds"] == 12.25

    complete = httpx.post(
        f"{base}/api/sessions/{session['id']}/complete",
        json={"item_id": item["item_id"]},
    )
    assert complete.status_code == 200
    after = complete.json()
    assert after["current"] is None
    assert after["position_seconds"] == 0
    assert after["history"][0]["uid"] == uid
    assert after["history"][0]["completed"] is True


def test_claim_complete_claim_skip_and_pause_state(live_server):
    base = live_server
    session = _session(base)
    _queue_first(base, session)

    first = httpx.post(f"{base}/api/sessions/{session['id']}/claim").json()["current"]
    assert first is not None
    # Claiming an already-current item is idempotent and does not skip it.
    again = httpx.post(f"{base}/api/sessions/{session['id']}/claim").json()["current"]
    assert again["item_id"] == first["item_id"]

    paused = httpx.post(f"{base}/api/sessions/{session['id']}/pause")
    assert paused.status_code == 200 and paused.json()["state"] == "paused"
    resumed = httpx.post(f"{base}/api/sessions/{session['id']}/play")
    assert resumed.status_code == 200 and resumed.json()["state"] == "playing"

    completed = httpx.post(
        f"{base}/api/sessions/{session['id']}/complete",
        json={"item_id": first["item_id"]},
    ).json()
    assert completed["current"] is None

    second = httpx.post(f"{base}/api/sessions/{session['id']}/claim").json()["current"]
    assert second is not None and second["item_id"] != first["item_id"]

    skipped = httpx.post(f"{base}/api/sessions/{session['id']}/skip").json()
    assert skipped["current"] is None
    third = httpx.post(f"{base}/api/sessions/{session['id']}/claim").json()["current"]
    assert third is not None and third["item_id"] not in {
        first["item_id"], second["item_id"]
    }


def test_direct_and_transcoded_audio_are_playable(live_server, scanned):
    base = live_server
    items = httpx.get(f"{base}/api/tracks", params={"limit": 20}).json()["items"]
    direct = next(item for item in items if item["format"] == "MP3")
    transcode = next(item for item in items if item["format"] == "FLAC")

    response = httpx.get(f"{base}/api/tracks/{direct['uid']}/audio",
                         headers={"Range": "bytes=0-1023"})
    assert response.status_code == 206
    assert len(response.content) == 1024
    assert response.headers["content-type"].startswith("audio/")

    response = httpx.get(
        f"{base}/api/tracks/{transcode['uid']}/audio",
        params={"start": 1},
        timeout=15,
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mpeg"
    assert len(response.content) > 1000


def test_reconnect_reuses_current_item_and_position(live_server):
    base = live_server
    session = _session(base)
    _queue_first(base, session)
    first = httpx.post(f"{base}/api/sessions/{session['id']}/claim").json()["current"]
    assert first is not None
    assert httpx.post(
        f"{base}/api/sessions/{session['id']}/progress",
        json={"item_id": first["item_id"], "position": 7.5},
    ).status_code == 200

    # A new page / reconnect re-claims the same current item instead of
    # restarting the queue or advancing to another song.
    state = httpx.post(f"{base}/api/sessions/{session['id']}/claim").json()
    assert state["current"]["item_id"] == first["item_id"]
    assert state["position_seconds"] == 7.5
    assert state["history"] == []


def test_queue_replace_while_a_track_is_current(live_server):
    base = live_server
    session = _session(base)
    first_uid = _queue_first(base, session)
    first = httpx.post(f"{base}/api/sessions/{session['id']}/claim").json()["current"]
    assert first["uid"] == first_uid

    second = httpx.get(f"{base}/api/tracks", params={"q": "Second"}).json()["items"][0]
    replaced = httpx.post(
        f"{base}/api/sessions/{session['id']}/queue",
        json={"track_uid": second["uid"], "replace": True},
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["current"] is None
    history = replaced.json()["history"]
    assert any(item["uid"] == first_uid for item in history)

    claimed = httpx.post(f"{base}/api/sessions/{session['id']}/claim").json()["current"]
    assert claimed is not None and claimed["uid"] == second["uid"]


def test_flac_transcode_is_finite_and_seekable(live_server, scanned):
    base = live_server
    item = next(
        item for item in httpx.get(f"{base}/api/tracks", params={"limit": 20}).json()["items"]
        if item["format"] == "FLAC"
    )
    url = f"{base}/api/tracks/{item['uid']}/audio"

    first = httpx.get(url, timeout=30)
    assert first.status_code == 200
    assert first.headers["content-type"] == "audio/mpeg"
    assert int(first.headers["content-length"]) == len(first.content)
    assert first.headers["accept-ranges"] == "bytes"
    assert "chunked" not in first.headers.get("transfer-encoding", "")
    assert len(first.content) > 1000

    second = httpx.get(url, headers={"Range": "bytes=0-1023"}, timeout=30)
    assert second.status_code == 206
    assert len(second.content) == 1024
    assert second.headers["content-range"].startswith("bytes 0-1023/")
    assert second.headers["content-length"] == "1024"

    cache = scanned.data_dir / "transcode-cache"
    assert any(path.suffix == ".mp3" and path.stat().st_size > 0 for path in cache.iterdir())


def test_client_event_diagnostic_endpoint(live_server):
    base = live_server
    session = _session(base)
    event = httpx.post(
        f"{base}/api/sessions/{session['id']}/client-event",
        json={"event": "playing", "position": 1.2, "ready_state": 4,
              "format": "FLAC", "visibility": "visible"},
    )
    assert event.status_code == 200 and event.json()["ok"] is True
