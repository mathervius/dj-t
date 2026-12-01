from __future__ import annotations


def test_tracks_search_and_filters(client):
    response = client.get("/api/tracks", params={"limit": 10})
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 4
    assert len(data["items"]) == 4

    first = client.get("/api/tracks", params={"q": "First"}).json()
    assert first["total"] == 1
    assert first["items"][0]["title"] == "First"

    artist = client.get("/api/tracks", params={"artist": "Artist One"}).json()
    assert artist["total"] == 2

    genre = client.get("/api/tracks", params={"genre": "Rock"}).json()
    assert genre["total"] == 4

    page = client.get("/api/tracks", params={"limit": 2, "offset": 2, "sort": "title"}).json()
    assert page["total"] == 4
    assert len(page["items"]) == 2
    assert page["items"][0]["title"] != page["items"][1]["title"]


def test_track_detail_and_artwork(client):
    items = client.get("/api/tracks").json()["items"]
    with_art = next(item for item in items if item["artwork_id"])
    response = client.get(f"/api/tracks/{with_art['uid']}")
    assert response.status_code == 200
    assert response.json()["uid"] == with_art["uid"]

    art = client.get(f"/api/artwork/{with_art['artwork_id']}")
    assert art.status_code == 200
    assert art.headers["content-type"].startswith("image/")

    redirect = client.get(f"/api/tracks/{with_art['uid']}/artwork", follow_redirects=False)
    assert redirect.status_code == 307

    missing = client.get("/api/tracks/does-not-exist")
    assert missing.status_code == 404
    assert client.get("/api/artwork/999999").status_code == 404


def test_artists_albums_genres(client):
    artists = client.get("/api/artists").json()
    assert artists["total"] == 2
    assert {a["name"] for a in artists["items"]} == {"Artist One", "Artist Two"}

    albums = client.get("/api/albums").json()
    assert albums["total"] == 2

    filtered = client.get("/api/albums", params={"artist": "Artist One"}).json()
    assert filtered["total"] == 1
    assert filtered["items"][0]["name"] == "Album A"

    genres = client.get("/api/genres").json()
    assert genres["total"] == 1
    assert genres["items"][0]["name"] == "Rock"
    assert genres["items"][0]["tracks"] == 4


def test_stats_and_health(client):
    stats = client.get("/api/stats").json()
    assert stats["tracks"] == 4
    assert stats["available"] == 4
    assert stats["artists"] == 2
    assert stats["with_artwork"] >= 3

    health = client.get("/api/health").json()
    assert health["database"] is True
    assert health["ffmpeg"] is True
    assert health["tracks"] == 4
