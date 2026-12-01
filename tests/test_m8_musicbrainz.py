from __future__ import annotations

from dataclasses import replace
from email.message import Message
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from app import metadata, research
from app.db import connect


def _ctx(conn, cfg):
    return research.ResearchContext(conn=conn, config=cfg, gate=research.Gate(cfg))


def test_retry_after_seconds_accepts_seconds_and_http_date():
    assert research._retry_after_seconds("5") == 5
    assert research._retry_after_seconds("0") == 0
    assert research._retry_after_seconds("not-a-date") is None
    assert research._retry_after_seconds(None) is None
    parsed = research._retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT")
    assert parsed == 0


def test_gate_uses_retry_after_and_bounded_repeated_backoff():
    # A tiny config-like object is enough for Gate.
    cfg = type("Cfg", (), {"enrich_min_interval_mb": 2.5,
                          "enrich_min_interval_lyrics": 0.7})()
    gate = research.Gate(cfg)
    first = gate.note_failure("musicbrainz", retry_after=1)
    assert first >= 1
    assert gate.waiting_seconds("musicbrainz") > 0
    assert gate.snapshot()["backoff"]["musicbrainz"]["attempts"] == 1
    second = gate.note_failure("musicbrainz", retry_after=1)
    assert second > first
    assert gate.snapshot()["backoff"]["musicbrainz"]["attempts"] == 2
    gate.note_success("musicbrainz")
    assert gate.waiting_seconds("musicbrainz") == 0
    assert gate.snapshot()["backoff"] == {}


def test_http_503_retry_after_is_transient_and_not_cached(station_library, monkeypatch):
    cfg = replace(station_library, enrich_online=True)
    conn = connect(cfg.db_path)
    try:
        ctx = _ctx(conn, cfg)
        headers = Message()
        headers["Retry-After"] = "2"

        def fail(*args, **kwargs):
            raise HTTPError("https://musicbrainz.org/", 503, "busy", headers, None)

        monkeypatch.setattr(research.urllib.request, "urlopen", fail)
        with pytest.raises(research.ProviderTransientError) as exc:
            research._get_json(ctx, "https://musicbrainz.org/ws/2/artist/?query=x", "musicbrainz")
        assert exc.value.status_code == 503
        assert exc.value.retry_after and exc.value.retry_after > 0
        assert ctx.gate.waiting_seconds("musicbrainz") > 0
        assert conn.execute("SELECT count(*) FROM research_cache").fetchone()[0] == 0
    finally:
        conn.close()


def test_research_artist_transient_returns_deferred_without_negative_cache(
    station_library, monkeypatch,
):
    cfg = replace(station_library, enrich_online=True)
    conn = connect(cfg.db_path)
    try:
        ctx = _ctx(conn, cfg)

        def fail(*args, **kwargs):
            raise research.ProviderTransientError(
                "musicbrainz", "musicbrainz HTTP 503", status_code=503, retry_after=2,
            )

        monkeypatch.setattr(research, "_get_json", fail)
        result = research.research_artist(ctx, "A Temporary Artist")
        assert result["status"] == "deferred"
        assert result["retry_after"] == 2
        assert conn.execute(
            "SELECT count(*) FROM research_cache WHERE source='musicbrainz' AND status='error'"
        ).fetchone()[0] == 0
        assert ctx.gate.waiting_seconds("musicbrainz") == 0
    finally:
        conn.close()


def test_transient_backoff_survives_queue_requeue_contract(tmp_path):
    # The queue is responsible for persisting not_before; the gate is deliberately
    # process-local. This verifies the existing queue helper can accept the ISO
    # retry deadline without changing the row identity.
    from app import enrichment
    from app.config import Config
    from app.db import init_db

    cfg = Config(
        music_dir=tmp_path / "music", data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "djt.sqlite3",
        artwork_dir=tmp_path / "data" / "artwork",
        static_dir=tmp_path, auth_required=False,
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    conn = connect(cfg.db_path)
    try:
        conn.execute(
            "INSERT INTO research_queue(kind,key,state,created_at,updated_at) "
            "VALUES('artist','x','queued','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
        )
        item = conn.execute("SELECT * FROM research_queue WHERE key='x'").fetchone()
        enrichment._queue_retry_until(conn, item, "provider temporarily unavailable",
                                      "2030-01-01T00:00:00+00:00")
        row = conn.execute("SELECT * FROM research_queue WHERE id=?", (item["id"],)).fetchone()
        assert row["state"] == "queued"
        assert row["not_before"] == "2030-01-01T00:00:00+00:00"
        assert row["attempts"] == 1
    finally:
        conn.close()


def test_dashboard_exposes_provider_backoff_and_persisted_retry(station_library):
    cfg = replace(station_library, enrich_online=True)
    conn = connect(cfg.db_path)
    try:
        gate = research.Gate(cfg)
        gate.note_failure("musicbrainz", retry_after=30, error="musicbrainz HTTP 503")
        conn.execute(
            "INSERT INTO settings(key,value) VALUES('enrich_coverage_paused','0') "
            "ON CONFLICT(key) DO UPDATE SET value='0'"
        )
        conn.commit()
        manager = SimpleNamespace(
            gate=gate, enabled=True, last_activity=None,
            last_error="MusicBrainz temporarily unavailable; retry scheduled",
            last_result="deferred", _thread=None, last_run=None,
        )
        dashboard = metadata.dashboard(conn, cfg, manager)
        assert dashboard["worker"]["state"] == "waiting_for_rate_limit"
        assert dashboard["worker"]["provider_wait"]["attempts"] == 1
        assert dashboard["worker"]["provider_wait"]["remaining_seconds"] > 0

        # A restart loses the in-memory gate, but the persisted queue deadline
        # still keeps the dashboard in the waiting state.
        conn.execute(
            "INSERT INTO research_queue(kind,key,state,not_before,last_error,"
            "created_at,updated_at) VALUES('artist','restart-check','queued',?,?,?,?)",
            ("2099-01-01T00:00:00+00:00", "provider temporarily unavailable",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        manager.gate = research.Gate(cfg)
        dashboard = metadata.dashboard(conn, cfg, manager)
        assert dashboard["worker"]["state"] == "waiting_for_rate_limit"
        assert dashboard["worker"]["provider_wait"] is None
        assert dashboard["worker"]["next_retry_at"] == "2099-01-01T00:00:00+00:00"
    finally:
        conn.close()


def test_default_enrichment_contact_is_not_baked_in():
    from app.config import Config
    cfg = Config(music_dir="/tmp", data_dir="/tmp", db_path="/tmp/x",
                 artwork_dir="/tmp", static_dir="/tmp")
    assert cfg.enrich_contact == ""
    configured = Config(music_dir="/tmp", data_dir="/tmp", db_path="/tmp/x",
                        artwork_dir="/tmp", static_dir="/tmp",
                        enrich_contact="DJ-T/1 (ops@example.com)")
    assert configured.enrich_contact == "DJ-T/1 (ops@example.com)"
