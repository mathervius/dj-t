from __future__ import annotations

import json
import shutil
from dataclasses import replace

from fastapi.testclient import TestClient

from app import ai_providers, commentary
from app.config import Config
from app.db import connect
from app.main import create_app


def _cfg(library, **changes):
    return replace(library, **changes)


def test_blank_fresh_install_ai_flags_do_not_lock_ui(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        monkeypatch.setenv("DJT_COMMENTARY_ENABLED", "")
        monkeypatch.setenv("DJT_WEATHER_ENABLED", "")
        loaded = ai_providers.load_settings(conn, _cfg(station_library))
        assert loaded["settings"]["persona"]["commentary_enabled"] is False
        assert loaded["settings"]["weather"]["enabled"] is False
        assert "persona.commentary_enabled" not in loaded["managed"]
        assert "weather.enabled" not in loaded["managed"]
    finally:
        conn.close()


def test_ai_settings_persist_and_precedence(station_library):
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(station_library, commentary_weather_zip="90210",
                   commentary_weather_timezone="UTC")
        loaded = ai_providers.load_settings(conn, cfg)
        assert loaded["settings"]["weather"]["zip"] == "90210"
        assert loaded["settings"]["weather"]["enabled"] is True
        ai_providers.save_settings(conn, {
            "llm": {"enabled": True, "provider": "openai_compatible",
                    "endpoint": "http://127.0.0.1:9999/v1", "model": "small"},
            "persona": {"dj_name": "Night Shift", "frequency": "low"},
        })
        loaded = ai_providers.load_settings(conn, cfg)
        assert loaded["settings"]["llm"]["provider"] == "openai_compatible"
        assert loaded["settings"]["llm"]["model"] == "small"
        assert loaded["settings"]["persona"]["dj_name"] == "Night Shift"
        public = ai_providers.public_settings(conn, cfg)
        assert "key_file" not in public["settings"]["llm"]
        assert public["settings"]["llm"]["has_key"] is False
    finally:
        conn.close()


def test_provider_section_secret_is_used_for_authorization(
    station_library, monkeypatch, tmp_path,
):
    key = tmp_path / "llm.key"
    key.write_text("test-secret-key\n", encoding="utf-8")
    key.chmod(0o600)
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(station_library)
        loaded = ai_providers.load_settings(conn, cfg)["settings"]
        loaded["llm"].update({
            "enabled": True, "provider": "openai_compatible",
            "endpoint": "http://provider.invalid/v1", "model": "test-model",
            "key_file": str(key),
        })
        provider = ai_providers.build_llm(loaded, cfg)
        assert provider is not None
        headers = ai_providers._headers(provider.settings, cfg, "llm")
        assert headers.get("Authorization") == "Bearer test-secret-key"
        captured = {}
        def fake_json(url, **kwargs):
            captured.update(kwargs)
            return {"choices": [{"message": {"content": "{\\\"script\\\": \\\"hello\\\"}"}}]}
        monkeypatch.setattr(ai_providers, "_http_json", fake_json)
        provider.generate("system", "user")
        assert captured["headers"]["Authorization"] == "Bearer test-secret-key"
    finally:
        conn.close()


def test_default_llm_budget_supports_reasoning_models():
    assert ai_providers.DEFAULT_SETTINGS["llm"]["max_tokens"] == 2048


def test_enabled_environment_flags_are_managed(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        monkeypatch.setenv("DJT_LLM_ENABLED", "1")
        monkeypatch.setenv("DJT_TTS_ENABLED", "1")
        monkeypatch.setenv("DJT_LLM_PROVIDER", "commandcode")
        monkeypatch.setenv("DJT_TTS_PROVIDER", "openai_speech")
        loaded = ai_providers.load_settings(conn, _cfg(station_library))
        assert loaded["settings"]["llm"]["enabled"] is True
        assert loaded["settings"]["tts"]["enabled"] is True
        assert "llm.enabled" in loaded["managed"]
        assert "tts.enabled" in loaded["managed"]
    finally:
        conn.close()


def test_legacy_config_maps_to_provider_settings(station_library):
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(station_library,
                   commentary_llm_endpoint="http://127.0.0.1:11434/v1",
                   commentary_llm_model="legacy-model")
        loaded = ai_providers.load_settings(conn, cfg)
        assert loaded["settings"]["llm"]["provider"] == "openai_compatible"
        assert loaded["settings"]["llm"]["model"] == "legacy-model"
        assert loaded["settings"]["llm"]["enabled"] is True
    finally:
        conn.close()


def test_openai_compatible_model_discovery_and_generation(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(station_library,
                   commentary_llm_endpoint="http://provider.invalid/v1",
                   commentary_llm_model="test-model")
        loaded = ai_providers.load_settings(conn, cfg)
        settings = loaded["settings"]
        calls = []
        def fake_json(url, **kwargs):
            calls.append(url)
            if url.endswith("/models"):
                return {"data": [{"id": "model-a"}, {"id": "model-b"}]}
            return {"choices": [{"message": {"content": '{"script": "hello"}'}}]}
        monkeypatch.setattr(ai_providers, "_http_json", fake_json)
        provider = ai_providers.build_llm(settings, cfg)
        assert provider.models() == [
            {"id": "model-a", "label": "model-a"},
            {"id": "model-b", "label": "model-b"},
        ]
        assert provider.generate("system", "user") == '{"script": "hello"}'
        assert any(url.endswith("/chat/completions") for url in calls)
    finally:
        conn.close()


def test_ollama_native_generation_and_models(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(station_library,
                   commentary_llm_endpoint="http://ollama.invalid:11434",
                   commentary_llm_model="llama-test")
        settings = ai_providers.load_settings(conn, cfg)["settings"]
        settings["llm"]["provider"] = "ollama"
        seen = []
        def fake_json(url, **kwargs):
            seen.append(url)
            if url.endswith("/api/tags"):
                return {"models": [{"name": "llama-test"}]}
            return {"message": {"content": "ollama text"}}
        monkeypatch.setattr(ai_providers, "_http_json", fake_json)
        provider = ai_providers.build_llm(settings, cfg)
        assert provider.models() == [{"id": "llama-test", "label": "llama-test"}]
        assert provider.generate("system", "user") == "ollama text"
        assert seen == ["http://ollama.invalid:11434/api/tags",
                        "http://ollama.invalid:11434/api/chat"]
    finally:
        conn.close()


def test_malformed_and_unavailable_provider_errors_are_sanitized(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(station_library,
                   commentary_llm_endpoint="http://provider.invalid/v1",
                   commentary_llm_model="test-model")
        settings = ai_providers.load_settings(conn, cfg)["settings"]
        provider = ai_providers.build_llm(settings, cfg)
        monkeypatch.setattr(ai_providers, "_http_bytes", lambda *a, **k: b"not json")
        try:
            provider.generate("system", "user")
        except ai_providers.ProviderError as exc:
            assert "not JSON" in str(exc)
        else:
            raise AssertionError("expected malformed response error")
        monkeypatch.setattr(ai_providers, "_http_bytes",
                            lambda *a, **k: (_ for _ in ()).throw(
                                ai_providers.ProviderError("provider transport timeout")))
        try:
            provider.generate("system", "user")
        except ai_providers.ProviderError as exc:
            assert "timeout" in str(exc)
        else:
            raise AssertionError("expected transport error")
    finally:
        conn.close()


def test_openai_speech_tts_and_voice_discovery(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(station_library,
                   commentary_tts_url="http://speech.invalid/v1",
                   commentary_tts_primary="openai_speech")
        settings = ai_providers.load_settings(conn, cfg)["settings"]
        settings["tts"].update({"enabled": True, "provider": "openai_speech",
                                "endpoint": "http://speech.invalid/v1",
                                "model": "speech", "voice": "voice-a"})
        monkeypatch.setattr(commentary, "_normalize_commentary_mp3",
                            lambda source, target: shutil.copyfile(source, target))
        monkeypatch.setattr(commentary, "_duration", lambda path: 1.5)
        source = station_library.static_dir / "silence.mp3"
        monkeypatch.setattr(ai_providers, "_http_bytes",
                            lambda *a, **k: source.read_bytes())
        monkeypatch.setattr(ai_providers, "_http_json",
                            lambda *a, **k: {"voices": ["voice-a", "voice-b"]})
        tts = ai_providers.build_tts(settings, cfg)
        assert tts is not None
        path, duration = tts.synthesize("hello", "test-voice")
        assert path.is_file()
        assert duration == 1.5
        voices = ai_providers.discover_voices(settings, cfg)
        assert [item["id"] for item in voices["items"]] == ["voice-a", "voice-b"]
    finally:
        conn.close()


def test_admin_ai_endpoints_are_admin_only_and_persist(station_library):
    cfg = _cfg(station_library, auth_required=True)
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

    assert anonymous.get("/api/admin/ai/settings").status_code == 401
    assert listener.get("/api/admin/ai/settings").status_code == 403
    saved = admin.put("/api/admin/ai/settings", json={
        "llm": {"enabled": True, "provider": "openai_compatible",
                "endpoint": "http://127.0.0.1:9999/v1", "model": "small"},
        "persona": {"commentary_enabled": False, "dj_name": "Night Shift"},
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["llm"]["model"] == "small"
    assert "key_file" not in saved.json()["settings"]["llm"]
    key = admin.post("/api/admin/ai/credential", json={
        "target": "llm", "api_key": "test-secret",
    })
    assert key.status_code == 200, key.text
    assert key.json()["settings"]["llm"]["has_key"] is True
    # The key is written to the protected data volume, not returned.
    assert "test-secret" not in key.text
    settings = admin.get("/api/admin/ai/settings").json()
    assert settings["settings"]["llm"]["model"] == "small"
    assert "key_file" not in settings["settings"]["llm"]
    assert admin.get("/api/admin/ai/models").status_code == 200
    assert admin.get("/api/admin/ai/voices").status_code == 200
    assert admin.get("/").status_code == 200


def test_admin_ai_assets_are_present(station_client):
    page = station_client.get("/")
    assert page.status_code == 200
    assert 'id="ai-screen"' in page.text
    assert 'id="ai-menu"' in page.text
    js = station_client.get("/static/app.js")
    assert js.status_code == 200
    assert "/api/admin/ai/settings" in js.text
    assert "/api/admin/ai/test" in js.text


def test_disabled_providers_and_kokoro_adapter(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(station_library)
        settings = ai_providers.load_settings(conn, cfg)["settings"]
        assert ai_providers.build_llm(settings, cfg) is None
        assert ai_providers.build_tts(settings, cfg) is None
        assert ai_providers.test_llm(settings, cfg)["ok"] is False
        assert ai_providers.test_tts(settings, cfg)["ok"] is False

        settings["tts"].update({
            "enabled": True, "provider": "kokoro",
            "endpoint": "http://kokoro.invalid/v1", "model": "kokoro",
            "voice": "af_heart",
        })
        provider = ai_providers.build_tts(settings, cfg)
        assert provider is not None
        assert provider.label == "kokoro"
        monkeypatch.setattr(ai_providers, "_http_json",
                            lambda *a, **k: {"voices": ["af_heart", "am_michael"]})
        voices = ai_providers.discover_voices(settings, cfg)
        assert [item["id"] for item in voices["items"]] == ["af_heart", "am_michael"]
    finally:
        conn.close()


def test_provider_switch_reloads_commentary_tts_without_restart(station_library, monkeypatch):
    cfg = _cfg(station_library, commentary_enabled=False)
    app = create_app(cfg)
    manager = app.state.commentary
    conn = connect(cfg.db_path)
    try:
        ai_providers.save_settings(conn, {
            "tts": {"enabled": True, "provider": "openai_speech",
                    "endpoint": "http://speech.invalid/v1",
                    "model": "speech", "voice": "voice-a"},
            "persona": {"commentary_enabled": True, "dj_name": "DJ Test"},
        })
        manager.reload_ai_settings(conn)
        assert manager.tts is not None
        before = manager.tts.label
        ai_providers.save_settings(conn, {
            "tts": {"enabled": True, "provider": "kokoro",
                    "endpoint": "http://kokoro.invalid/v1",
                    "model": "kokoro", "voice": "af_heart"},
        })
        manager.reload_ai_settings(conn)
        assert manager.tts is not None
        assert manager.tts.label == "kokoro"
        assert manager.tts.label != before
    finally:
        manager.stop()
        conn.close()


def test_legacy_tts_environment_settings_map_to_generic_providers(station_library):
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(
            station_library,
            commentary_tts_primary="chatterbox_reference",
            commentary_tts_fallback="openai_marin",
            commentary_tts_url="http://tts.invalid:8188",
            commentary_chatterbox_reference="reference.wav",
            commentary_openai_model="realtime-model",
            commentary_openai_voice="voice-a",
        )
        loaded = ai_providers.load_settings(conn, cfg)
        assert loaded["settings"]["tts"]["provider"] == "chatterbox"
        assert loaded["settings"]["tts"]["fallback"] == "openai_realtime"
        assert loaded["settings"]["tts"]["reference"] == "reference.wav"
        assert loaded["settings"]["tts"]["endpoint"] == "http://tts.invalid:8188"
        assert loaded["settings"]["tts"]["enabled"] is True
    finally:
        conn.close()


def test_commentary_generation_uses_provider_and_cache(station_library, monkeypatch):
    conn = connect(station_library.db_path)
    try:
        cfg = _cfg(station_library)
        ai_providers.save_settings(conn, {
            "llm": {"enabled": True, "provider": "openai_compatible",
                    "endpoint": "http://provider.invalid/v1",
                    "model": "small", "timeout": 10},
            "persona": {"commentary_enabled": True,
                        "dj_name": "Night Shift",
                        "personality": "Calm and curious",
                        "speaking_style": "Short sentences"},
        })
        calls = {"n": 0}
        def fake_json(url, **kwargs):
            calls["n"] += 1
            return {"choices": [{"message": {"content": json.dumps({
                "script": "A calm night shift continues with another record worth hearing, followed by a second selection that keeps the station moving without getting in the way."
            })}}]}
        monkeypatch.setattr(ai_providers, "_http_json", fake_json)
        context = {"station": "Test", "up_next": []}
        text, source = commentary.generate_dj_text(conn, context, cfg)
        assert text.startswith("A calm night shift")
        assert source["source"] == "openai_compatible"
        text2, source2 = commentary.generate_dj_text(conn, context, cfg)
        assert text2 == text
        assert source2["cached"] is True
        assert calls["n"] == 1
    finally:
        conn.close()
