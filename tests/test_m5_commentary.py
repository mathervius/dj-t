from __future__ import annotations

import shutil
import threading
import time
from dataclasses import replace
from pathlib import Path

from app import ai_providers, commentary, sessions, stations
from app.db import connect


def _cfg(station_library, **changes):
    return replace(station_library, commentary_enabled=False, **changes)


class FakeTTS:
    def __init__(self, cfg):
        self.cfg = cfg
        self.calls = []

    def synthesize(self, text, cache_key):
        self.calls.append((text, cache_key))
        directory = Path(self.cfg.data_dir) / "commentary-cache"
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{cache_key}.mp3"
        candidates = [
            Path(self.cfg.static_dir) / "silence.mp3",
            Path("/app/app/static/silence.mp3"),
            Path(__file__).resolve().parents[1] / "app/static/silence.mp3",
        ]
        source = next(path for path in candidates if path.is_file())
        shutil.copyfile(source, target)
        return target, 1.0


def _start(conn):
    sid = sessions.create_session(conn, "m5")["id"]
    station = stations.create_station(conn, description="music")
    stations.start_station(conn, sid, station["id"])
    return sid, station


def _complete_one(conn, sid):
    item = sessions.claim_next(conn, sid)
    assert item is not None
    sessions.complete(conn, sid, item["item_id"], "played")
    return item


def test_dj_commentary_is_prepared_and_inserted_between_music(station_library):
    cfg = _cfg(station_library)
    conn = connect(cfg.db_path)
    try:
        sid, _ = _start(conn)
        tts = FakeTTS(cfg)
        manager = commentary.CommentaryManager(
            cfg, tts_provider=tts, auto_start=False,
            text_provider=lambda context: (
                "Coming up on the station, two records worth hearing. We will keep the music moving without getting in the way.",
                {"source": "test", "confidence": 0.9, "method": "test", "version": 1},
            ),
        )
        commentary.set_active_config(cfg)
        for _ in range(3):
            _complete_one(conn, sid)
        assert manager.prepare(sid, "dj") is True
        assert conn.execute(
            "SELECT count(*) FROM commentary_pending WHERE session_id=? AND kind='dj'", (sid,)
        ).fetchone()[0] == 1

        current = sessions.claim_next(conn, sid)
        assert current is not None
        assert current["kind"] == "commentary"
        assert current["segment_id"]
        assert current["text"]
        assert current["audio_url"].endswith("/audio")
        state = sessions.state(conn, sid)
        assert state["current"]["kind"] == "commentary"
        assert any(item["kind"] == "commentary" for item in state["queue"])

        sessions.complete(conn, sid, current["item_id"], "played")
        history = conn.execute(
            "SELECT kind,status FROM commentary_history WHERE session_id=?", (sid,)
        ).fetchall()
        assert [(row["kind"], row["status"]) for row in history] == [("dj", "played")]
        assert conn.execute(
            "SELECT count(*) FROM play_history WHERE session_id=?", (sid,)
        ).fetchone()[0] == 3
        following = sessions.claim_next(conn, sid)
        assert following is not None and following["kind"] == "music"
        assert commentary.comment_status(conn, sid)["music_since_commentary"] == 0
    finally:
        conn.close()


def test_music_claim_does_not_wait_for_tts(station_library):
    cfg = _cfg(station_library)
    conn = connect(cfg.db_path)
    try:
        sid, _ = _start(conn)
        for _ in range(3):
            _complete_one(conn, sid)
        class SlowTTS(FakeTTS):
            def __init__(self, cfg):
                super().__init__(cfg)
                self.started = threading.Event()
                self.release = threading.Event()
            def synthesize(self, text, cache_key):
                self.started.set()
                assert self.release.wait(5)
                return super().synthesize(text, cache_key)
        tts = SlowTTS(cfg)
        manager = commentary.CommentaryManager(
            cfg, tts_provider=tts, auto_start=False,
            text_provider=lambda context: (
                "A prepared commentary clip should not block music.",
                {"source": "test", "confidence": 1, "method": "test", "version": 1},
            ),
        )
        worker = threading.Thread(target=manager.prepare, args=(sid, "dj"), daemon=True)
        worker.start()
        assert tts.started.wait(2)
        started = time.monotonic()
        item = sessions.claim_next(conn, sid)
        assert item is not None and item["kind"] == "music"
        assert time.monotonic() - started < 1.0
        tts.release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
    finally:
        conn.close()


def test_commentary_off_prevents_preparation_and_pending(station_library):
    cfg = _cfg(station_library)
    conn = connect(cfg.db_path)
    try:
        sid, _ = _start(conn)
        commentary.update_prefs(conn, sid, dj_enabled=False, weather_enabled=False)
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), auto_start=False,
            text_provider=lambda context: ("unused", {"source": "test", "confidence": 1}),
        )
        for _ in range(3):
            _complete_one(conn, sid)
        assert manager.prepare(sid, "dj") is False
        assert commentary.prefs(conn, sid)["dj_enabled"] is False
        assert commentary.comment_status(conn, sid)["prefs"]["weather_enabled"] is False
    finally:
        conn.close()


def test_tts_chain_uses_fallback_and_reports_actual_engine(tmp_path):
    class Failing:
        label = "primary_v1"
        last_usage = None

        def synthesize(self, text, cache_key):
            raise commentary.CommentaryUnavailable("primary down")

    class Working:
        label = "fallback_v1"
        last_usage = {"total_tokens": 4}

        def synthesize(self, text, cache_key):
            target = tmp_path / f"{cache_key}.mp3"
            target.write_bytes(b"audio")
            return target, 1.0

    chain = commentary.TTSChain(Failing(), Working())
    audio, duration = chain.synthesize("script", "abc")
    assert audio.read_bytes() == b"audio"
    assert duration == 1.0
    assert chain.label == "primary_v1"
    assert chain.last_label == "fallback_v1"
    assert chain.last_usage == {"total_tokens": 4}


def test_commentary_cache_uses_tts_label(station_library):
    cfg = _cfg(station_library)
    conn = connect(cfg.db_path)
    try:
        sid, _ = _start(conn)
        class LabeledTTS(FakeTTS):
            label = "test_v1"
        text = "One labeled cache entry for the manager."
        manager = commentary.CommentaryManager(
            cfg, tts_provider=LabeledTTS(cfg), auto_start=False,
            text_provider=lambda context: (
                text, {"source": "test", "confidence": 1, "method": "test", "version": 1}
            ),
        )
        commentary.set_active_config(cfg)
        for _ in range(3):
            _complete_one(conn, sid)
        assert manager.prepare(sid, "dj") is True
        row = conn.execute(
            "SELECT cache_key FROM commentary_segments WHERE text=?", (text,)
        ).fetchone()
        assert row is not None
        assert row["cache_key"] == commentary._segment_cache_key("dj", text, "test_v1")
    finally:
        conn.close()


def test_provider_usage_counts_fallback_and_openai_tokens(station_library):
    cfg = _cfg(station_library)
    conn = connect(cfg.db_path)
    try:
        cache = cfg.data_dir / "commentary-cache"
        cache.mkdir(parents=True, exist_ok=True)
        source = next(
            p for p in [
                Path(cfg.static_dir) / "silence.mp3",
                Path("/app/app/static/silence.mp3"),
                Path(__file__).resolve().parents[1] / "app/static/silence.mp3",
            ] if p.is_file()
        )
        path = cache / "provider-usage.mp3"
        shutil.copyfile(source, path)
        commentary._store_segment(
            conn, cfg, "dj", "Example clip.",
            {"source": "test", "tts": "local_voice_v1", "tts_primary": "local_voice_v1"},
            path, 1.0, label="local_voice_v1",
        )
        commentary._store_segment(
            conn, cfg, "weather", "Fallback clip.",
            {"source": "test", "tts": "openai_realtime_v1", "tts_primary": "local_voice_v1",
             "tts_fallback": True, "tts_usage": {
                 "input_token_details": {"text_tokens": 10},
                 "output_token_details": {"text_tokens": 20, "audio_tokens": 30},
             }},
            path, 1.0, label="local_voice_v1+cloud_voice_v1",
        )
        usage = commentary.provider_usage(conn)
        assert usage["counts"] == {"local_voice_v1": 1, "openai_realtime_v1": 1}
        assert usage["fallback_count"] == 1
        assert usage["openai"]["clips"] == 1
        assert usage["openai"]["input_text_tokens"] == 10
        assert usage["openai"]["output_text_tokens"] == 20
        assert usage["openai"]["output_audio_tokens"] == 30
        assert usage["openai"]["estimated_cost_usd"] == 0.000654
    finally:
        conn.close()


def test_weather_script_uses_nws_facts(monkeypatch):
    cfg = type("C", (), {"commentary_weather_timezone": "UTC"})()
    monkeypatch.setattr(commentary, "weather_context", lambda conn, cfg, zip_code, now=None: {
        "place": "Sample, CA",
        "periods": [
            {"temperature": 54, "short": "Chance Light Rain"},
            {"temperature": 43, "short": "Chance Light Rain then Rain Showers"},
        ],
        "source_url": "https://api.weather.gov/gridpoints/EKA/57,96/forecast",
        "fetched_at": "2026-01-01T00:00:00+00:00",
    })
    text, source = commentary.weather_script(None, cfg, "90210")
    assert "Sample, California" in text
    assert "Sample, CA" not in text
    assert "54 degrees" in text
    assert "43 degrees" in text
    assert source["source"] == "nws_forecast"
    assert source["place"] == "Sample, CA"
    assert source["confidence"] >= 0.8


def test_spoken_place_expands_only_us_state_abbreviations_in_location_context():
    assert commentary._spoken_place("Sample, CA") == "Sample, California"
    assert commentary._spoken_place("Sample, California") == "Sample, California"
    assert commentary._spoken_place("Washington, DC") == "Washington, District of Columbia"
    # Do not globally replace abbreviations outside a City, ST place string.
    assert commentary._spoken_place("CA") == "CA"
    assert commentary._spoken_place("The CA transmitter") == "The CA transmitter"
    assert commentary._spoken_place("Somewhere, ZZ") == "Somewhere, ZZ"


def test_commentary_audio_range_and_dj_preferences_api(station_client, station_library):
    client = station_client
    session = client.post("/api/sessions", json={"name": "m5-api"}).json()
    initial = client.get(f"/api/sessions/{session['id']}/dj")
    assert initial.status_code == 200
    assert initial.json()["prefs"]["dj_enabled"] is True
    assert initial.json()["prefs"]["weather_zip"] == ""

    updated = client.patch(
        f"/api/sessions/{session['id']}/dj",
        json={"dj_enabled": False, "frequency": "high", "weather_zip": "90210"},
    )
    assert updated.status_code == 200
    assert updated.json()["prefs"]["dj_enabled"] is False
    assert updated.json()["prefs"]["frequency"] == "high"
    assert updated.json()["prefs"]["weather_zip"] == "90210"
    assert client.patch(
        f"/api/sessions/{session['id']}/dj", json={"weather_zip": "bad"}
    ).status_code == 400

    # A finite cached commentary clip uses the same Range semantics as music.
    cache = station_library.data_dir / "commentary-cache"
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / "api-test.mp3"
    candidates = [
        Path(station_library.static_dir) / "silence.mp3",
        Path("/app/app/static/silence.mp3"),
        Path(__file__).resolve().parents[1] / "app/static/silence.mp3",
    ]
    shutil.copyfile(next(p for p in candidates if p.is_file()), path)
    conn = connect(station_library.db_path)
    try:
        segment_id = commentary._store_segment(
            conn, station_library, "dj", "Test commentary.", {"source": "test", "confidence": 1},
            path, 1.0,
        )
    finally:
        conn.close()
    response = client.get(
        f"/api/commentary/{segment_id}/audio", headers={"Range": "bytes=0-1023"}
    )
    assert response.status_code == 206
    assert response.headers["content-range"].startswith("bytes 0-1023/")
    assert response.headers["content-length"] == "1024"
    assert len(response.content) == 1024


def test_weather_can_be_prepared_and_inserted_at_top_of_hour(station_library, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    cfg = _cfg(station_library)
    conn = connect(cfg.db_path)
    try:
        sid, _ = _start(conn)
        fixed = datetime(2026, 1, 1, 10, 5, tzinfo=ZoneInfo("UTC"))
        monkeypatch.setattr(commentary, "_local_now", lambda cfg, now=None: fixed)
        monkeypatch.setattr(commentary, "weather_context", lambda *args, **kwargs: {
            "place": "Sample, CA",
            "periods": [{"temperature": 54, "short": "Chance Light Rain"}],
            "source_url": "https://api.weather.gov/gridpoints/EKA/57,96/forecast",
        })
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), auto_start=False,
            weather_provider=lambda context, cfg: (
                "The National Weather Service forecast for Sample, CA: 54 degrees and chance light rain.",
                {"source": "nws_forecast", "confidence": 0.82, "method": "test", "version": 1,
                 "hour_key": "2026-01-01T10"},
            ),
        )
        commentary.set_active_config(cfg)
        assert manager.prepare(sid, "weather") is True
        state = sessions.claim_next(conn, sid)
        assert state is not None and state["kind"] == "commentary"
        assert state["artist"] == "Weather"
        sessions.complete(conn, sid, state["item_id"], "played")
        assert commentary.comment_status(conn, sid)["last"]["kind"] == "weather"
    finally:
        conn.close()


def _sponsor_fixture(station_library, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    cfg = _cfg(
        station_library,
        commentary_llm_endpoint="https://provider.invalid/v1/chat/completions",
        commentary_llm_model="test-model",
    )
    conn = connect(cfg.db_path)
    sid, _ = _start(conn)
    commentary.set_active_config(cfg)
    commentary.prefs(conn, sid)
    fixed = datetime(2026, 1, 1, 10, 15, tzinfo=ZoneInfo("UTC"))
    monkeypatch.setattr(commentary, "_local_now", lambda cfg, now=None: fixed)
    return cfg, conn, sid, fixed


def _sponsor_provider(script="Today's programming is brought to you by Dave's Discount Parachutes. You'll probably be fine."):
    def provider(context, cfg, session_id, hour_key):
        name = "Dave's Discount Parachutes"
        return script, {
            "source": "test", "confidence": 0.9, "method": "test_sponsor",
            "version": 1, "sponsor": True, "sponsor_name": name,
            "sponsor_key": "dave s discount parachutes", "sponsor_event": "new",
        }, {"sponsor_name": name, "sponsor_key": "dave s discount parachutes", "event": "new"}
    return provider


def test_sponsor_is_always_on_but_requires_one_completed_song(station_library, monkeypatch):
    cfg, conn, sid, _ = _sponsor_fixture(station_library, monkeypatch)
    try:
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), sponsor_provider=_sponsor_provider(),
            auto_start=False,
        )
        # The obsolete DB column remains at its default and is deliberately
        # ignored by scheduling.
        assert conn.execute(
            "SELECT sponsors_enabled FROM session_dj_prefs WHERE session_id=?", (sid,)
        ).fetchone()[0] == 0
        assert "sponsors_enabled" not in commentary.prefs(conn, sid)
        assert manager.prepare(sid, "sponsor") is False  # no completed music yet
        _complete_one(conn, sid)
        assert manager.prepare(sid, "sponsor") is True
        assert commentary.comment_status(conn, sid)["pending"]["kind"] == "sponsor"
        assert conn.execute(
            "SELECT sponsor_name FROM sponsor_history WHERE session_id=?",
            (sid,),
        ).fetchone()[0] == "Dave's Discount Parachutes"
    finally:
        conn.close()


def test_sponsor_is_inserted_between_music_and_recorded_as_sponsor(station_library, monkeypatch):
    cfg, conn, sid, _ = _sponsor_fixture(station_library, monkeypatch)
    try:
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), sponsor_provider=_sponsor_provider(),
            auto_start=False,
        )
        _complete_one(conn, sid)
        assert manager.prepare(sid, "sponsor") is True
        current = sessions.claim_next(conn, sid)
        assert current is not None and current["kind"] == "commentary"
        assert current["artist"] == "Sponsor"
        assert current["title"] == "Dave's Discount Parachutes"
        sessions.complete(conn, sid, current["item_id"], "played")
        row = conn.execute(
            "SELECT kind FROM commentary_history WHERE session_id=? ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        assert row["kind"] == "sponsor"
        assert conn.execute(
            "SELECT count(*) FROM sponsor_history WHERE session_id=?", (sid,)
        ).fetchone()[0] == 1
        assert manager.prepare(sid, "sponsor") is False
    finally:
        conn.close()


def test_unsafe_sponsor_generation_is_skipped(station_library, monkeypatch):
    cfg, conn, sid, _ = _sponsor_fixture(station_library, monkeypatch)
    try:
        _complete_one(conn, sid)
        dirty = "Today's sponsor says fuck this, but the parachute is fine."
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), sponsor_provider=_sponsor_provider(dirty),
            auto_start=False,
        )
        assert manager.prepare(sid, "sponsor") is False
        assert conn.execute(
            "SELECT count(*) FROM commentary_pending WHERE session_id=? AND kind='dj'", (sid,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_sponsor_generation_failure_does_not_create_work(station_library, monkeypatch):
    cfg, conn, sid, _ = _sponsor_fixture(station_library, monkeypatch)
    try:
        _complete_one(conn, sid)
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), sponsor_provider=lambda *args: None,
            auto_start=False,
        )
        assert manager.prepare(sid, "sponsor") is False
        assert conn.execute(
            "SELECT count(*) FROM commentary_pending WHERE session_id=?", (sid,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_sponsor_recurrence_and_repeat_guard(station_library, monkeypatch):
    cfg, conn, sid, _ = _sponsor_fixture(station_library, monkeypatch)
    try:
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), sponsor_provider=_sponsor_provider(),
            auto_start=False,
        )
        _complete_one(conn, sid)
        assert manager.prepare(sid, "sponsor") is True
        assert conn.execute(
            "SELECT event FROM sponsor_history WHERE session_id=? ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()[0] == "new"
        conn.execute(
            "UPDATE sponsor_history SET hour_key='2026-01-01T09' WHERE session_id=?", (sid,)
        )
        plan = commentary._sponsor_plan(conn, sid, "2026-01-01T10")
        assert plan["event"] in {"callback", "new"}
        assert plan["sponsor_name"]
    finally:
        conn.close()


def test_sponsor_is_not_a_session_toggle_in_the_api(station_client):
    client = station_client
    session = client.post("/api/sessions", json={"name": "sponsor-api"}).json()
    initial = client.get(f"/api/sessions/{session['id']}/dj").json()
    assert "sponsors_enabled" not in initial["prefs"]
    # Legacy clients may still send the old key; it is ignored, not required.
    updated = client.patch(
        f"/api/sessions/{session['id']}/dj",
        json={"sponsors_enabled": True},
    )
    assert updated.status_code == 200
    assert "sponsors_enabled" not in updated.json()["prefs"]


def test_sponsor_tick_prefers_weather_then_sponsor_and_skips_regular_dj(station_library, monkeypatch):
    cfg, conn, sid, fixed = _sponsor_fixture(station_library, monkeypatch)
    try:
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), sponsor_provider=_sponsor_provider(),
            auto_start=False,
        )
        _complete_one(conn, sid)
        scheduled = []
        monkeypatch.setattr(manager, "_schedule", lambda session_id, kind: scheduled.append(kind))
        # Weather has priority over sponsor at the top of the hour.
        monkeypatch.setattr(commentary, "_weather_due", lambda *args, **kwargs: True)
        manager.tick()
        assert scheduled == ["weather"]
        # With no weather due, a sponsor replaces the ordinary DJ break.
        scheduled.clear()
        commentary.update_prefs(conn, sid, weather_enabled=False)
        monkeypatch.setattr(commentary, "_weather_due", lambda *args, **kwargs: False)
        manager.tick()
        assert scheduled == ["sponsor"]
    finally:
        conn.close()


def test_sponsor_pending_survives_a_new_manager(station_library, monkeypatch):
    cfg, conn, sid, _ = _sponsor_fixture(station_library, monkeypatch)
    try:
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), sponsor_provider=_sponsor_provider(),
            auto_start=False,
        )
        _complete_one(conn, sid)
        assert manager.prepare(sid, "sponsor") is True
        conn.close()
        conn = connect(cfg.db_path)
        commentary.set_active_config(cfg)
        pending = conn.execute(
            "SELECT segment_id, context_key FROM commentary_pending WHERE session_id=?",
            (sid,),
        ).fetchone()
        assert pending is not None
        assert (pending["context_key"] or "").startswith("sponsor:")
        assert commentary.maybe_insert_ready(conn, sid) is True
        current = sessions.claim_next(conn, sid)
        assert current is not None and current["artist"] == "Sponsor"
    finally:
        try: conn.close()
        except Exception: pass


def test_sponsor_tts_failure_is_skipped_without_pending(station_library, monkeypatch):
    cfg, conn, sid, _ = _sponsor_fixture(station_library, monkeypatch)
    try:
        _complete_one(conn, sid)

        class FailingTTS(FakeTTS):
            def synthesize(self, text, cache_key):
                raise commentary.CommentaryUnavailable("sponsor tts down")

        manager = commentary.CommentaryManager(
            cfg, tts_provider=FailingTTS(cfg),
            sponsor_provider=_sponsor_provider(), auto_start=False,
        )
        assert manager.prepare(sid, "sponsor") is False
        assert conn.execute(
            "SELECT count(*) FROM commentary_pending WHERE session_id=?", (sid,)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM sponsor_history WHERE session_id=?", (sid,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_sponsor_is_independent_between_sessions(station_library, monkeypatch):
    cfg, conn, sid, _ = _sponsor_fixture(station_library, monkeypatch)
    try:
        second = sessions.create_session(conn, "second")["id"]
        stations.start_station(conn, second, conn.execute(
            "SELECT station_id FROM sessions WHERE id=?", (sid,)
        ).fetchone()[0])
        _complete_one(conn, sid)
        _complete_one(conn, second)
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), sponsor_provider=_sponsor_provider(),
            auto_start=False,
        )
        assert manager.prepare(sid, "sponsor") is True
        assert manager.prepare(second, "sponsor") is True
        assert conn.execute(
            "SELECT count(*) FROM sponsor_history WHERE session_id=?", (sid,)
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM sponsor_history WHERE session_id=?", (second,)
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_sponsor_generation_path_validates_and_caches_model_copy(station_library, monkeypatch):
    cfg, conn, sid, fixed = _sponsor_fixture(station_library, monkeypatch)
    try:
        calls = {"n": 0}
        script = ("Today's sponsor is the Municipal Fog Depository. We store the fog "
                  "other towns no longer need. Ask about our reasonably damp rates.")
        def fake_http(url, **kwargs):
            calls["n"] += 1
            return {"choices": [{"message": {"content": __import__("json").dumps({
                "sponsor_name": "The Municipal Fog Depository", "script": script,
            })}}]}
        monkeypatch.setattr(ai_providers, "_read_key", lambda path: "test-key")
        monkeypatch.setattr(ai_providers, "_http_json", fake_http)
        hour = commentary._hour_key(fixed)
        result = commentary.generate_sponsor_text(conn, {"station": "Test"}, cfg, sid, hour)
        assert result is not None
        text, source, plan = result
        assert text == script
        assert source["sponsor"] is True
        assert source["sponsor_name"] == plan["sponsor_name"]
        assert calls["n"] == 1
        cached = commentary.generate_sponsor_text(conn, {"station": "Test"}, cfg, sid, hour)
        assert cached is not None and cached[0] == script
        assert calls["n"] == 1
    finally:
        conn.close()


def test_cached_sponsor_audio_cannot_bypass_safety_validation(station_library, monkeypatch):
    cfg, conn, sid, fixed = _sponsor_fixture(station_library, monkeypatch)
    try:
        _complete_one(conn, sid)
        commentary.set_active_config(cfg)
        dirty = "Today's sponsor says fuck this, and the parachute is still fine."
        tts = FakeTTS(cfg)
        audio, duration = tts.synthesize(dirty, "dirty-sponsor")
        hour = commentary._hour_key(fixed)
        segment_id = commentary._store_segment(
            conn, cfg, "dj", dirty,
            {"sponsor": True, "sponsor_name": "Dave's Discount Parachutes",
             "sponsor_key": "dave s discount parachutes", "sponsor_event": "new",
             "hour_key": hour},
            audio, duration, cache_key="dirty-sponsor",
        )
        conn.execute(
            "INSERT INTO commentary_pending(session_id, kind, segment_id, context_key, "
            "expires_at, created_at) VALUES(?, 'dj', ?, ?, ?, ?)",
            (sid, segment_id, f"sponsor:{hour}:test",
             "2099-01-01T00:00:00+00:00", commentary.now_iso()),
        )
        assert commentary.maybe_insert_ready(conn, sid) is False
        assert conn.execute(
            "SELECT count(*) FROM commentary_pending WHERE session_id=?", (sid,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_sponsor_remains_on_when_dj_commentary_is_disabled(station_library, monkeypatch):
    cfg, conn, sid, _ = _sponsor_fixture(station_library, monkeypatch)
    try:
        commentary.update_prefs(conn, sid, dj_enabled=False)
        assert commentary.prefs(conn, sid)["dj_enabled"] is False
        _complete_one(conn, sid)
        manager = commentary.CommentaryManager(
            cfg, tts_provider=FakeTTS(cfg), sponsor_provider=_sponsor_provider(),
            auto_start=False,
        )
        assert manager.prepare(sid, "sponsor") is True
    finally:
        conn.close()
