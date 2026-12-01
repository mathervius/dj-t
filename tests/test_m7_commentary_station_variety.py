from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil

from app import commentary, sessions, stations
from app.db import connect


class _FakeTTS:
    def __init__(self, cfg):
        self.cfg = cfg

    def synthesize(self, text, cache_key):
        directory = Path(self.cfg.data_dir) / "commentary-cache"
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{cache_key}.mp3"
        source = next(
            p for p in (
                Path(self.cfg.static_dir) / "silence.mp3",
                Path("/app/app/static/silence.mp3"),
                Path(__file__).resolve().parents[1] / "app/static/silence.mp3",
            ) if p.is_file()
        )
        shutil.copyfile(source, target)
        return target, 1.0


def _start(cfg):
    conn = connect(cfg.db_path)
    sid = sessions.create_session(conn, "m7-commentary")["id"]
    station = stations.create_station(conn, description="music")
    stations.start_station(conn, sid, station["id"])
    return conn, sid, station


def _complete(conn, sid):
    item = sessions.claim_next(conn, sid)
    assert item is not None
    sessions.complete(conn, sid, item["item_id"], "played")
    return item


def _manager(cfg):
    return commentary.CommentaryManager(
        cfg, tts_provider=_FakeTTS(cfg), auto_start=False,
        text_provider=lambda context: (
            "Coming up, a couple of records worth hearing. We will keep the music moving.",
            {"source": "test", "confidence": 0.9, "method": "test", "version": 1},
        ),
    )


def test_weather_is_not_starved_by_a_pending_dj(station_library, monkeypatch):
    cfg = replace(station_library, commentary_enabled=False)
    conn, sid, _ = _start(cfg)
    try:
        manager = _manager(cfg)
        commentary.set_active_config(cfg)
        for _ in range(3):
            _complete(conn, sid)
        assert manager.prepare(sid, "dj") is True
        assert conn.execute(
            "SELECT kind FROM commentary_pending WHERE session_id=?", (sid,),
        ).fetchone()["kind"] == "dj"

        scheduled = []
        monkeypatch.setattr(manager, "_schedule", lambda session_id, kind: scheduled.append(kind))
        monkeypatch.setattr(commentary, "_weather_due", lambda *args, **kwargs: True)
        manager.tick()
        assert scheduled == ["weather"]
    finally:
        conn.close()


def test_sponsor_does_not_fully_reset_dj_cadence(station_library):
    cfg = replace(station_library, commentary_enabled=False)
    conn, sid, station = _start(cfg)
    try:
        manager = _manager(cfg)
        for _ in range(3):
            _complete(conn, sid)
        assert manager.prepare(sid, "dj") is True
        dj_segment = conn.execute(
            "SELECT segment_id FROM commentary_pending WHERE session_id=? AND kind='dj'",
            (sid,),
        ).fetchone()["segment_id"]
        conn.execute("DELETE FROM commentary_pending WHERE session_id=?", (sid,))

        now = datetime.now(timezone.utc)
        # A regular DJ break happened before the three completed tracks.
        dj_end = (now - timedelta(minutes=10)).isoformat()
        conn.execute(
            "UPDATE play_history SET ended_at=? WHERE session_id=?",
            ((now - timedelta(minutes=5)).isoformat(), sid),
        )
        conn.execute(
            "INSERT INTO commentary_history(session_id,segment_id,kind,station_id,"
            "hour_key,status,started_at,ended_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (sid, dj_segment, "dj", station["id"], None, "played",
             dj_end, dj_end, dj_end),
        )
        # The sponsor played after all three tracks. It must not erase the
        # fact that ordinary DJ commentary is overdue.
        sponsor_segment = dj_segment
        conn.execute(
            "INSERT INTO commentary_history(session_id,segment_id,kind,station_id,"
            "hour_key,status,started_at,ended_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (sid, sponsor_segment, "sponsor", station["id"], "test-hour", "played",
             now.isoformat(), now.isoformat(), now.isoformat()),
        )
        conn.commit()
        assert commentary._completed_music_since_last_commentary(conn, sid) == 0
        assert commentary._completed_music_since_last_dj_context(conn, sid) == 1
    finally:
        conn.close()


def _queued_artist_context(conn, session_id: int):
    queue = conn.execute(
        """SELECT qi.track_id, t.artist, t.album
           FROM queue_items qi JOIN tracks t ON t.id=qi.track_id
           WHERE qi.session_id=? AND qi.track_id IS NOT NULL
             AND qi.status IN ('queued','playing')
           ORDER BY qi.position DESC""",
        (session_id,),
    ).fetchall()
    return queue


def test_fill_queue_includes_queued_artist_context(station_library, monkeypatch):
    cfg = station_library
    conn = connect(cfg.db_path)
    try:
        station = stations.create_station(conn, description="punk rock", work_safe="off")
        sid = sessions.create_session(conn, "m7-queue")["id"]
        stations.start_station(conn, sid, station["id"])
        conn.execute("DELETE FROM queue_items WHERE session_id=?", (sid,))
        # Put four Alpha Rock records at the end of the queue. A refill must be
        # aware of that artist even though no Alpha track has finished yet.
        alpha_ids = [int(r["id"]) for r in conn.execute(
            "SELECT id FROM tracks WHERE artist='Alpha Rock' ORDER BY id LIMIT 4"
        ).fetchall()]
        for track_id in alpha_ids:
            position = conn.execute(
                "SELECT COALESCE(MAX(position),0)+1 FROM queue_items WHERE session_id=?",
                (sid,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO queue_items(session_id, position, track_id, status, station_id) "
                "VALUES(?,?,?,'queued',?)",
                (sid, position, track_id, station["id"]),
            )
        conn.commit()

        captured = {}

        def fake_select(conn, station, count, **kwargs):
            captured.update(kwargs)
            return []

        monkeypatch.setattr(stations, "select_tracks", fake_select)
        stations.fill_station_queue(conn, sid, 8)
        assert captured["recent_artists"][0] == "Alpha Rock"
        assert captured["previous_track_id"] == alpha_ids[-1]
    finally:
        conn.close()


def test_artist_spacing_uses_recent_queue_artist(station_library, monkeypatch):
    cfg = station_library
    conn = connect(cfg.db_path)
    try:
        station = stations.create_station(conn, description="punk rock", work_safe="off")
        alpha = conn.execute(
            "SELECT * FROM tracks WHERE artist='Alpha Rock' ORDER BY id LIMIT 1"
        ).fetchone()
        beta = conn.execute(
            "SELECT * FROM tracks WHERE artist='Beta Rock' ORDER BY id LIMIT 1"
        ).fetchone()
        monkeypatch.setattr(stations, "_candidate_rows", lambda *args, **kwargs: [alpha, beta])
        selected = stations.select_tracks(
            conn, stations.station_row(conn, station["id"]), 1,
            recent_artists=["Alpha Rock"],
        )
        assert selected and selected[0]["artist"] == "Beta Rock"
    finally:
        conn.close()


def test_small_artist_pool_allows_repeat_when_no_alternative(station_library, monkeypatch):
    cfg = station_library
    conn = connect(cfg.db_path)
    try:
        station = stations.create_station(conn, description="punk rock", work_safe="off")
        alpha = conn.execute(
            "SELECT * FROM tracks WHERE artist='Alpha Rock' ORDER BY id LIMIT 1"
        ).fetchone()
        monkeypatch.setattr(stations, "_candidate_rows", lambda *args, **kwargs: [alpha])
        selected = stations.select_tracks(
            conn, stations.station_row(conn, station["id"]), 1,
            recent_artists=["Alpha Rock"],
        )
        assert selected and selected[0]["artist"] == "Alpha Rock"
    finally:
        conn.close()
