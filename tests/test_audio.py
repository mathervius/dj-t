from __future__ import annotations


def _mp3_track(client):
    items = client.get("/api/tracks", params={"q": "First"}).json()["items"]
    return items[0]


def test_range_request_on_mp3(client):
    track = _mp3_track(client)
    response = client.get(
        f"/api/tracks/{track['uid']}/audio",
        headers={"Range": "bytes=0-99"},
    )
    assert response.status_code == 206
    assert response.headers["content-type"].startswith("audio/mpeg")
    assert response.headers["content-range"].startswith("bytes 0-99/")
    assert len(response.content) == 100


def test_full_mp3_and_invalid_range(client):
    track = _mp3_track(client)
    full = client.get(f"/api/tracks/{track['uid']}/audio")
    assert full.status_code == 200
    assert len(full.content) > 1000
    assert full.headers["accept-ranges"] == "bytes"

    bad = client.get(
        f"/api/tracks/{track['uid']}/audio",
        headers={"Range": "bytes=999999999-"},
    )
    assert bad.status_code == 416
    assert bad.headers["content-range"].startswith("bytes */")


def test_flac_is_transcoded_to_mp3(client):
    track = client.get("/api/tracks", params={"q": "Third"}).json()["items"][0]
    response = client.get(f"/api/tracks/{track['uid']}/audio")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/mpeg")
    data = response.content
    assert len(data) > 1000
    # MP3 frame sync (0xFF Ex/Fx) somewhere in the first few hundred bytes.
    head = data[:4096]
    assert any(head[i] == 0xFF and (head[i + 1] & 0xE0) == 0xE0 for i in range(len(head) - 1))
