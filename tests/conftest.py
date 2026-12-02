from __future__ import annotations

import base64
import gzip
import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TRCK, TXXX, USLT
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover

from app.config import Config
from app.db import init_db
from app.scanner import Scanner

ROOT = Path(__file__).resolve().parents[1]
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Zl1sAAAAASUVORK5CYII="
)


def _ffmpeg(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *args],
        check=True,
        timeout=30,
    )


def _tone(path: Path, seconds: int = 2, freq: int = 440) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".mp3":
        _ffmpeg("-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
                "-c:a", "libmp3lame", "-b:a", "128k", str(path))
    elif path.suffix == ".flac":
        _ffmpeg("-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
                "-c:a", "flac", str(path))
    elif path.suffix == ".m4a":
        _ffmpeg("-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
                "-c:a", "aac", "-b:a", "128k", str(path))
    else:
        raise ValueError(path.suffix)


def _tag_mp3(path: Path, *, title, artist, album, year=1999, genre="Rock", track=1,
             cover=False, explicit=None, lyrics=None):
    audio = MP3(path, ID3=ID3)
    if audio.tags is None:
        audio.add_tags()
    audio.tags.add(TIT2(encoding=3, text=title))
    audio.tags.add(TPE1(encoding=3, text=artist))
    audio.tags.add(TALB(encoding=3, text=album))
    audio.tags.add(TDRC(encoding=3, text=str(year)))
    audio.tags.add(TCON(encoding=3, text=genre))
    audio.tags.add(TRCK(encoding=3, text=str(track)))
    if cover:
        audio.tags.add(APIC(encoding=3, mime="image/png", type=3, desc="Cover", data=PNG))
    if explicit is not None:
        audio.tags.add(TXXX(encoding=3, desc="ITUNESADVISORY", text=str(explicit)))
    if lyrics:
        audio.tags.add(USLT(encoding=3, lang="eng", desc="", text=lyrics))
    audio.save()


def _tag_flac(path: Path, *, title, artist, album, year=1999, genre="Rock", track=1):
    audio = FLAC(path)
    audio["title"] = title
    audio["artist"] = artist
    audio["album"] = album
    audio["date"] = str(year)
    audio["genre"] = genre
    audio["tracknumber"] = str(track)
    audio.save()


def _tag_m4a(path: Path, *, title, artist, album, year=1999, genre="Rock", track=1):
    audio = MP4(path)
    audio["\xa9nam"] = title
    audio["\xa9ART"] = artist
    audio["\xa9alb"] = album
    audio["\xa9day"] = str(year)
    audio["\xa9gen"] = genre
    audio["trkn"] = [(track, 0)]
    audio["covr"] = [MP4Cover(PNG, imageformat=MP4Cover.FORMAT_PNG)]
    audio.save()


@pytest.fixture()
def library(tmp_path: Path) -> Config:
    music = tmp_path / "music"
    data = tmp_path / "data"
    music.mkdir(parents=True)
    data.mkdir(parents=True)

    first = music / "Artist One" / "Album A" / "01 - First.mp3"
    second = music / "Artist One" / "Album A" / "02 - Second.mp3"
    third = music / "Artist Two" / "Album B" / "01 - Third.flac"
    fourth = music / "Artist Two" / "Album B" / "02 - Fourth.m4a"
    broken = music / "Artist Three" / "Broken" / "bad.mp3"

    _tone(first, 2, 440)
    _tag_mp3(first, title="First", artist="Artist One", album="Album A", track=1, cover=True)
    _tone(second, 2, 550)
    _tag_mp3(second, title="Second", artist="Artist One", album="Album A", track=2)
    _tone(third, 2, 660)
    _tag_flac(third, title="Third", artist="Artist Two", album="Album B", track=1)
    _tone(fourth, 2, 770)
    _tag_m4a(fourth, title="Fourth", artist="Artist Two", album="Album B", track=2)
    (music / "Artist Two" / "Album B" / "cover.png").write_bytes(PNG)

    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"this is not audio at all")

    cfg = Config(
        music_dir=music,
        data_dir=data,
        db_path=data / "djt.sqlite3",
        artwork_dir=data / "artwork",
        static_dir=ROOT / "app" / "static",
        auth_required=False,
        scan_workers=2,
        scan_interval_hours=0,
        chunk_bytes=4096,
        queue_chunks=8,
        stream_lead_seconds=0.5,
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    yield cfg


@pytest.fixture()
def scanned(library: Config) -> Config:
    Scanner(library).scan(full=True)
    return library

STATION_ARTISTS = [
    ("Alpha Rock", "Punk Rock", 1994),
    ("Beta Rock", "Punk Rock", 1998),
    ("Gamma Pop", "Pop", 2003),
    ("Delta Soul", "Soul", 1992),
    ("Epsilon Metal", "Heavy Metal", 1991),
    ("Zeta HipHop", "Hip Hop", 1999),
    ("Eta Folk", "Folk", 2005),
    ("Theta Electronic", "Electronic", 2014),
]


def write_test_chart_bundle(path: Path) -> Path:
    """Small operator-supplied chart fixture; never real chart data."""
    records = []
    sources = {
        "billboard_hot_100": ("hot_100", "billboard_hot_100_chart_success", 1985),
        "billboard_pop_songs": ("pop_songs", "billboard_pop_airplay", 2005),
        "billboard_hot_rock_songs": ("hot_rock_songs", "billboard_hot_rock_songs", 2015),
        "billboard_hot_country_songs": ("hot_country_songs", "billboard_hot_country_songs", 1975),
        "billboard_hot_rnb_hiphop_songs": ("hot_rnb_hiphop_songs", "billboard_hot_rnb_hiphop_songs", 1999),
        "billboard_alternative_airplay": ("alternative_airplay", "billboard_alternative_year_end", 2010),
    }
    for index, (source, (chart, evidence_type, year)) in enumerate(sources.items()):
        artist = f"Chart Fixture Artist {index}"
        title = f"Chart Fixture Song {index}"
        records.append({
            "source": source, "chart": chart, "evidence_type": evidence_type,
            "artist": artist, "title": title,
            "artist_key": artist.casefold(), "title_key": title.casefold(),
            "chart_years": [year], "year_start": year, "year_end": year,
            "peak_position": 10 + index, "weeks_on_chart": 4,
            "weeks_at_no1": 0, "first_chart_date": f"{year}-01-01",
            "last_chart_date": f"{year}-12-31",
        })
    payload = {
        "schema": 1, "source": "operator_test_chart",
        "source_label": "Synthetic operator chart fixture",
        "fetched_at": "2026-01-01",
        "notes": ["Synthetic test data; not a redistributed chart dataset."],
        "records": records,
        "sources": {source: {"repo": "test", "license": "test-only"}
                    for source in sources},
    }
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return path


@pytest.fixture()
def station_library(tmp_path: Path, monkeypatch) -> Config:
    """64 short tracks: 8 artists x 8 tracks, mixed genres/eras and safety states."""
    music = tmp_path / "music"
    data = tmp_path / "data"
    music.mkdir(parents=True)
    data.mkdir(parents=True)
    base = tmp_path / "base.mp3"
    _tone(base, 1, 440)

    for artist_index, (artist, genre, year) in enumerate(STATION_ARTISTS):
        for index in range(1, 9):
            album = f"{artist} Album {'A' if index <= 4 else 'B'}"
            path = music / artist / album / f"{index:02d} - {artist} Track {index}.mp3"
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(base, path)
            title = f"{artist} Track {index}"
            explicit = None
            lyrics = None
            if artist == "Alpha Rock" and index == 1:
                title = "Clean Alpha"
                explicit = 0
            elif artist == "Alpha Rock" and index == 2:
                title = "Shit Happens"
            elif artist == "Alpha Rock" and index == 3:
                lyrics = "fuck this noise"
            elif artist == "Alpha Rock" and index == 4:
                lyrics = "clean lyrics for a clean song"
            elif artist == "Alpha Rock" and index == 5:
                explicit = 0
            elif artist == "Beta Rock" and index == 1:
                title = "Unknown Safety"
            elif artist == "Beta Rock" and index == 2:
                lyrics = "n1gg3r in a lyric"
            elif artist == "Beta Rock" and index == 3:
                explicit = 0
            elif artist == "Gamma Pop" and index == 1:
                explicit = 0
            elif artist == "Delta Soul" and index == 1:
                lyrics = "clean soul lyrics"
            elif artist == "Epsilon Metal" and index == 1:
                title = "Bullshit Metal"
            _tag_mp3(
                path, title=title, artist=artist, album=album,
                year=year + (0 if index <= 4 else 2), genre=genre,
                track=index, explicit=explicit, lyrics=lyrics,
            )

    cfg = Config(
        music_dir=music,
        data_dir=data,
        db_path=data / "djt.sqlite3",
        artwork_dir=data / "artwork",
        static_dir=ROOT / "app" / "static",
        auth_required=False,
        scan_workers=4,
        scan_interval_hours=0,
        chunk_bytes=4096,
        queue_chunks=8,
        stream_lead_seconds=0.5,
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    Scanner(cfg).scan(full=True)
    chart_path = write_test_chart_bundle(tmp_path / "operator-chart-test.json.gz")
    monkeypatch.setenv("DJT_CHART_DATA", str(chart_path))
    return cfg


@pytest.fixture()
def station_client(station_library: Config):
    from fastapi.testclient import TestClient
    from app.main import create_app

    app = create_app(station_library)
    with TestClient(app) as test_client:
        yield test_client



@pytest.fixture()
def client(scanned: Config):
    from fastapi.testclient import TestClient
    from app.main import create_app

    app = create_app(scanned)
    with TestClient(app) as test_client:
        yield test_client


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture()
def live_server(scanned: Config):
    from app.main import create_app

    port = _free_port()
    app = create_app(scanned)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            if httpx.get(base + "/api/health", timeout=0.5).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError("server did not start")
    yield base
    server.should_exit = True
    thread.join(timeout=10)
