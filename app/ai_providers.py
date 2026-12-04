"""Provider-independent LLM/TTS configuration and adapters.

The public baseline keeps all provider-specific request shapes here. Commentary
generation and playback remain independent of any provider. Configuration is
effective in this order:

    non-empty environment variable > persisted admin setting > built-in default

Environment variables are useful for automated deployments; values saved in the
admin UI are used when the corresponding environment variable is empty.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

from .config import Config

SETTINGS_KEY = "ai_settings"
MAX_HTTP_BYTES = 8 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024
PROVIDER_NONE = "none"

DEFAULT_SETTINGS = {
    "llm": {
        "enabled": False,
        "provider": PROVIDER_NONE,
        "endpoint": "",
        "model": "",
        "key_file": "",
        "timeout": 45.0,
        "max_tokens": 2048,
        "temperature": 0.7,
        "top_p": 1.0,
    },
    "tts": {
        "enabled": False,
        "provider": PROVIDER_NONE,
        "fallback": PROVIDER_NONE,
        "endpoint": "",
        "model": "",
        "voice": "",
        "key_file": "",
        "timeout": 120.0,
        "speed": 1.0,
        "reference": "",
    },
    "persona": {
        "commentary_enabled": False,
        "dj_name": "DJ-T",
        "personality": "",
        "speaking_style": "",
        "frequency": "",
    },
    "weather": {
        "enabled": False,
        "zip": "",
        "timezone": "UTC",
    },
}

ENV_MAP = {
    ("llm", "enabled"): ("DJT_LLM_ENABLED",),
    ("llm", "provider"): ("DJT_LLM_PROVIDER",),
    ("llm", "endpoint"): ("DJT_LLM_ENDPOINT",),
    ("llm", "model"): ("DJT_LLM_MODEL",),
    ("llm", "key_file"): ("DJT_LLM_KEY_FILE", "DJT_COMMANDCODE_KEY_FILE"),
    ("llm", "timeout"): ("DJT_LLM_TIMEOUT",),
    ("llm", "max_tokens"): ("DJT_LLM_MAX_TOKENS",),
    ("llm", "temperature"): ("DJT_LLM_TEMPERATURE",),
    ("llm", "top_p"): ("DJT_LLM_TOP_P",),
    ("tts", "enabled"): ("DJT_TTS_ENABLED",),
    ("tts", "provider"): ("DJT_TTS_PROVIDER", "DJT_COMMENTARY_TTS_PRIMARY"),
    ("tts", "fallback"): ("DJT_TTS_FALLBACK", "DJT_COMMENTARY_TTS_FALLBACK"),
    ("tts", "endpoint"): ("DJT_TTS_BASE_URL", "DJT_COMMENTARY_TTS_URL"),
    ("tts", "model"): ("DJT_TTS_MODEL", "DJT_OPENAI_MODEL"),
    ("tts", "voice"): ("DJT_TTS_VOICE", "DJT_OPENAI_VOICE"),
    ("tts", "key_file"): ("DJT_TTS_KEY_FILE", "DJT_OPENAI_KEY_FILE"),
    ("tts", "timeout"): ("DJT_TTS_TIMEOUT", "DJT_COMMENTARY_TTS_TIMEOUT"),
    ("tts", "speed"): ("DJT_TTS_SPEED",),
    ("tts", "reference"): ("DJT_TTS_REFERENCE", "DJT_COMMENTARY_CHATTERBOX_REFERENCE"),
    ("persona", "commentary_enabled"): ("DJT_COMMENTARY_ENABLED",),
    ("persona", "dj_name"): ("DJT_AI_DJ_NAME",),
    ("persona", "personality"): ("DJT_AI_PERSONALITY",),
    ("persona", "speaking_style"): ("DJT_AI_SPEAKING_STYLE",),
    ("persona", "frequency"): ("DJT_AI_FREQUENCY",),
    ("weather", "enabled"): ("DJT_WEATHER_ENABLED",),
    ("weather", "zip"): ("DJT_WEATHER_ZIP",),
    ("weather", "timezone"): ("DJT_WEATHER_TIMEZONE",),
}

LEGACY_PROVIDER_ALIASES = {
    "chatterbox_reference": "chatterbox",
    "chatterbox_reference": "chatterbox",
    "openai_marin": "openai_realtime",
    "openai_speech_compatible": "openai_speech",
}

COMMANDCODE_ENDPOINT = "https://api.commandcode.ai/provider/v1/chat/completions"
COMMANDCODE_MODEL = "deepseek/deepseek-v4.1-flash"
KOKORO_VOICES_PATH = "/v1/audio/voices"


class ProviderError(RuntimeError):
    """Sanitized provider error suitable for logs/admin responses."""


class EnvironmentOverrideError(ValueError):
    """A saved value would be silently overridden by the environment."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _deep_merge(base: dict, incoming: dict) -> dict:
    out = {section: dict(values) for section, values in base.items()}
    for section, values in (incoming or {}).items():
        if section not in out or not isinstance(values, dict):
            continue
        for key, value in values.items():
            if key in out[section] and value is not None:
                out[section][key] = value
    return out


def _stored(conn) -> dict:
    if conn is None:
        return {}
    row = conn.execute("SELECT value FROM settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
    if row is None:
        return {}
    try:
        parsed = json.loads(row["value"] if not isinstance(row, tuple) else row[0])
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _env_for(section: str, key: str) -> tuple[str | None, bool]:
    for name in ENV_MAP.get((section, key), ()):
        value = os.environ.get(name)
        if value is not None and value.strip() != "":
            return value.strip(), True
    return None, False


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_float(value, default: float, minimum: float, maximum: float) -> float:
    try:
        return max(minimum, min(maximum, float(value)))
    except (TypeError, ValueError):
        return default


def _as_int(value, default: int, minimum: int, maximum: int) -> int:
    try:
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError):
        return default


def _config_seed(cfg: Config) -> dict:
    """Seed legacy Config fields before persisted/admin and env precedence."""
    provider = "openai_compatible" if (
        (cfg.commentary_llm_endpoint or "").strip()
        or (cfg.commentary_llm_model or "").strip()
    ) else "none"
    tts_provider = LEGACY_PROVIDER_ALIASES.get(
        (cfg.commentary_tts_primary or "none").strip().lower(),
        (cfg.commentary_tts_primary or "none").strip().lower(),
    )
    tts_fallback = LEGACY_PROVIDER_ALIASES.get(
        (cfg.commentary_tts_fallback or "none").strip().lower(),
        (cfg.commentary_tts_fallback or "none").strip().lower(),
    )
    return {
        "llm": {
            "enabled": bool(provider != "none"),
            "provider": provider,
            "endpoint": cfg.commentary_llm_endpoint or "",
            "model": cfg.commentary_llm_model or "",
            "key_file": cfg.commentary_llm_key_file or "",
        },
        "tts": {
            "enabled": bool(tts_provider != "none"),
            "provider": tts_provider,
            "fallback": tts_fallback,
            "endpoint": cfg.commentary_tts_url or "",
            "model": cfg.commentary_openai_model or "",
            "voice": cfg.commentary_openai_voice or "",
            "key_file": cfg.commentary_openai_key_file or "",
            "timeout": float(cfg.commentary_tts_timeout or 120),
            "reference": cfg.commentary_chatterbox_reference or "",
        },
        "persona": {
            "commentary_enabled": bool(cfg.commentary_enabled),
        },
        "weather": {
            "enabled": bool(cfg.commentary_weather_zip),
            "zip": cfg.commentary_weather_zip or "",
            "timezone": cfg.commentary_weather_timezone or "UTC",
        },
    }


def load_settings(conn, cfg: Config) -> dict:
    """Return effective settings plus which fields are environment-managed."""
    settings = _deep_merge(DEFAULT_SETTINGS, _config_seed(cfg))
    settings = _deep_merge(settings, _stored(conn))
    managed: list[str] = []

    # Preserve the existing environment-based provider integration when no
    # explicit provider is stored.
    if not settings["llm"]["provider"] or settings["llm"]["provider"] == PROVIDER_NONE:
        if os.environ.get("DJT_LLM_ENDPOINT", "").strip() or os.environ.get(
            "DJT_LLM_MODEL", ""
        ).strip():
            settings["llm"]["provider"] = "openai_compatible"
        elif os.environ.get("DJT_COMMANDCODE_KEY_FILE", "").strip():
            settings["llm"]["provider"] = "commandcode"
    if not settings["tts"]["provider"] or settings["tts"]["provider"] == PROVIDER_NONE:
        legacy = os.environ.get("DJT_COMMENTARY_TTS_PRIMARY", "").strip().lower()
        if legacy:
            settings["tts"]["provider"] = LEGACY_PROVIDER_ALIASES.get(legacy, legacy)
            if legacy.startswith("chatterbox") and not settings["tts"]["reference"]:
                settings["tts"]["reference"] = os.environ.get(
                    "DJT_COMMENTARY_CHATTERBOX_REFERENCE", ""
                ).strip()

    for (section, key), names in ENV_MAP.items():
        value, present = _env_for(section, key)
        if not present:
            continue
        managed.append(f"{section}.{key}")
        current = settings[section][key]
        if isinstance(current, bool):
            value = _as_bool(value)
        elif isinstance(current, int):
            value = _as_int(value, current, 1, 100000)
        elif isinstance(current, float):
            value = _as_float(value, current, 0.0, 10000.0)
        if (section, key) == ("tts", "provider"):
            value = LEGACY_PROVIDER_ALIASES.get(str(value).lower(), str(value).lower())
        settings[section][key] = value

    if settings["llm"]["provider"] == "commandcode":
        settings["llm"]["endpoint"] = settings["llm"]["endpoint"] or COMMANDCODE_ENDPOINT
        settings["llm"]["model"] = settings["llm"]["model"] or COMMANDCODE_MODEL
    # Existing deployments used provider settings without an explicit enabled
    # flag. Preserve that behavior for environment-managed providers.
    if settings["llm"]["provider"] != "none" and not os.environ.get("DJT_LLM_ENABLED", "").strip():
        if any(os.environ.get(name, "").strip() for name in (
            "DJT_LLM_PROVIDER", "DJT_LLM_ENDPOINT", "DJT_LLM_MODEL",
            "DJT_COMMANDCODE_KEY_FILE",
        )):
            settings["llm"]["enabled"] = True
    if settings["tts"]["provider"] != "none" and not os.environ.get("DJT_TTS_ENABLED", "").strip():
        if any(os.environ.get(name, "").strip() for name in (
            "DJT_TTS_PROVIDER", "DJT_COMMENTARY_TTS_PRIMARY", "DJT_TTS_BASE_URL",
            "DJT_COMMENTARY_TTS_URL",
        )):
            settings["tts"]["enabled"] = True
    if settings["llm"]["provider"] not in {"none", "openai_compatible", "ollama", "commandcode"}:
        settings["llm"]["provider"] = "none"
    if settings["tts"]["provider"] not in {
        "none", "openai_speech", "openai_realtime", "chatterbox", "kokoro",
    }:
        settings["tts"]["provider"] = "none"
    if settings["tts"]["fallback"] not in {
        "none", "openai_speech", "openai_realtime", "chatterbox", "kokoro",
    }:
        settings["tts"]["fallback"] = "none"
    if settings["persona"]["frequency"] not in {"low", "normal", "high", ""}:
        settings["persona"]["frequency"] = ""
    if not settings["weather"]["timezone"]:
        settings["weather"]["timezone"] = "UTC"
    settings["llm"]["enabled"] = bool(settings["llm"]["enabled"]) and settings["llm"]["provider"] != "none"
    settings["tts"]["enabled"] = bool(settings["tts"]["enabled"]) and settings["tts"]["provider"] != "none"
    return {"settings": settings, "managed": sorted(set(managed))}


def save_settings(conn, payload: dict, cfg: Config | None = None) -> dict:
    """Persist non-secret settings. Existing key-file references are preserved.

    A save that tries to change an environment-managed field is rejected rather
    than reporting success while the environment remains authoritative.
    """
    effective = load_settings(conn, cfg or Config.from_env())
    effective_settings = effective["settings"]
    for managed in effective["managed"]:
        section, key = managed.split(".", 1)
        incoming = payload.get(section) if isinstance(payload, dict) else None
        if not isinstance(incoming, dict) or key not in incoming:
            continue
        current_value = effective_settings.get(section, {}).get(key)
        proposed = incoming.get(key)
        if isinstance(current_value, bool):
            proposed = _as_bool(proposed)
        elif isinstance(current_value, (int, float)) and not isinstance(current_value, bool):
            try:
                proposed = float(proposed)
            except (TypeError, ValueError):
                pass
        if proposed != current_value:
            raise EnvironmentOverrideError(
                f"{managed} is controlled by an environment variable"
            )
    current = _stored(conn)
    merged = _deep_merge(DEFAULT_SETTINGS, current)
    for section in ("llm", "tts", "persona", "weather"):
        values = payload.get(section)
        if not isinstance(values, dict):
            continue
        for key, value in values.items():
            if key in {"key_file", "api_key"}:
                continue
            if key in merged[section]:
                merged[section][key] = value
    # Normalize/validate without ever accepting a raw key here.
    normalized = _deep_merge(DEFAULT_SETTINGS, merged)
    normalized["llm"]["provider"] = str(normalized["llm"]["provider"] or "none").lower()
    normalized["tts"]["provider"] = str(normalized["tts"]["provider"] or "none").lower()
    normalized["tts"]["fallback"] = str(normalized["tts"]["fallback"] or "none").lower()
    for section in ("llm", "tts", "persona", "weather"):
        for key in ("endpoint", "model", "voice", "reference", "dj_name",
                    "personality", "speaking_style", "zip", "timezone"):
            if key in normalized[section]:
                normalized[section][key] = str(normalized[section][key] or "").strip()[:1000]
    normalized["persona"]["frequency"] = (
        normalized["persona"]["frequency"]
        if normalized["persona"]["frequency"] in {"low", "normal", "high", ""}
        else "normal"
    )
    normalized["llm"]["enabled"] = _as_bool(normalized["llm"]["enabled"])
    normalized["tts"]["enabled"] = _as_bool(normalized["tts"]["enabled"])
    normalized["persona"]["commentary_enabled"] = _as_bool(
        normalized["persona"]["commentary_enabled"]
    )
    normalized["weather"]["enabled"] = _as_bool(normalized["weather"]["enabled"])
    normalized["llm"]["timeout"] = _as_float(normalized["llm"]["timeout"], 45, 5, 300)
    normalized["llm"]["max_tokens"] = _as_int(normalized["llm"]["max_tokens"], 2048, 16, 4096)
    normalized["llm"]["temperature"] = _as_float(normalized["llm"]["temperature"], 0.7, 0, 2)
    normalized["llm"]["top_p"] = _as_float(normalized["llm"]["top_p"], 1.0, 0.01, 1.0)
    normalized["tts"]["timeout"] = _as_float(normalized["tts"]["timeout"], 120, 5, 600)
    normalized["tts"]["speed"] = _as_float(normalized["tts"]["speed"], 1.0, 0.25, 4.0)
    with conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SETTINGS_KEY, json.dumps(normalized, ensure_ascii=False)),
        )
    return normalized


def public_settings(conn, cfg: Config) -> dict:
    loaded = load_settings(conn, cfg)
    settings = loaded["settings"]
    public = json.loads(json.dumps(settings))
    public["llm"].pop("key_file", None)
    public["tts"].pop("key_file", None)
    public["llm"]["has_key"] = bool(secret_for(settings, cfg, "llm"))
    public["tts"]["has_key"] = bool(secret_for(settings, cfg, "tts"))
    return {"settings": public, "managed": loaded["managed"]}


def _read_key(path: str | None) -> str | None:
    if not path:
        return None
    try:
        p = Path(path)
        st = p.stat()
        if not p.is_file() or st.st_mode & 0o077 or st.st_size > 8192:
            return None
        raw = p.read_text(encoding="utf-8").strip()
        if raw.startswith("COMMAND_CODE_API_KEY="):
            raw = raw.split("=", 1)[1].strip()
        if not raw or len(raw) > 4096 or re.search(r"[\r\n]", raw):
            return None
        return raw
    except Exception:
        return None


def secret_for(settings: dict, cfg: Config, target: str) -> str | None:
    # Callers pass either the full settings tree or one provider section. The
    # adapter request helpers pass the section, so accept both shapes instead of
    # silently falling back to an empty environment key path.
    nested = settings.get(target)
    section = nested if isinstance(nested, dict) else settings
    path = section.get("key_file") or ""
    if not path and target == "llm":
        path = cfg.commentary_llm_key_file or ""
    if not path and target == "tts":
        path = cfg.commentary_openai_key_file or ""
    return _read_key(path)


def save_secret(cfg: Config, target: str, api_key: str | None) -> str:
    """Write an admin-supplied key to the protected data volume.

    Provider keys are never written to SQLite or returned by the API.
    """
    if target not in {"llm", "tts"}:
        raise ValueError("invalid credential target")
    directory = Path(cfg.data_dir) / "secrets"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, stat.S_IRWXU)
    except OSError:
        pass
    path = directory / f"ai_{target}.key"
    if not api_key:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return ""
    value = str(api_key).strip()
    if not value or len(value) > 4096 or re.search(r"[\r\n]", value):
        raise ValueError("invalid API key")
    tmp = directory / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_text(value + "\n", encoding="utf-8")
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, path)
    return str(path)


def set_key_file(conn, target: str, path: str) -> dict:
    settings = _deep_merge(DEFAULT_SETTINGS, _stored(conn))
    settings[target]["key_file"] = path
    with conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SETTINGS_KEY, json.dumps(settings, ensure_ascii=False)),
        )
    return settings


def _headers(settings: dict, cfg: Config, target: str) -> dict:
    headers = {"Accept": "application/json", "User-Agent": "DJ-T/self-hosted"}
    key = secret_for(settings, cfg, target)
    if key:
        headers["Authorization"] = "Bearer " + key
    return headers


def _http_bytes(url: str, *, payload=None, headers=None, timeout: float = 45,
                max_bytes: int = MAX_HTTP_BYTES) -> bytes:
    data = None
    if payload is not None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = dict(headers or {})
    if data is not None:
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(
        url, data=data, method="POST" if data is not None else "GET", headers=headers,
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect(),
    )
    try:
        with opener.open(req, timeout=max(1, float(timeout))) as response:
            body = response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise ProviderError(f"provider HTTP {exc.code}") from None
    except Exception as exc:
        raise ProviderError(f"provider transport {type(exc).__name__}") from None
    if len(body) > max_bytes:
        raise ProviderError("provider response too large")
    return body


def _http_json(url: str, *, payload=None, headers=None, timeout: float = 45) -> dict:
    body = _http_bytes(
        url, payload=payload, headers=headers, timeout=timeout, max_bytes=MAX_TEXT_BYTES,
    )
    try:
        value = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        raise ProviderError("provider response is not JSON") from None
    if not isinstance(value, dict):
        raise ProviderError("provider response is not an object")
    return value


def _join_endpoint(base: str, suffix: str) -> str:
    value = (base or "").strip().rstrip("/")
    if not value:
        return ""
    if value.endswith(suffix):
        return value
    if suffix == "/chat/completions" and value.endswith("/v1"):
        return value + suffix
    if suffix == "/models" and value.endswith("/v1"):
        return value + suffix
    if suffix in value:
        return value
    return value + "/v1" + suffix


def _chat_endpoint(endpoint: str) -> str:
    return _join_endpoint(endpoint, "/chat/completions")


def _models_endpoint(endpoint: str) -> str:
    value = endpoint.rstrip("/")
    if value.endswith("/chat/completions"):
        value = value[: -len("/chat/completions")]
    if value.endswith("/v1"):
        return value + "/models"
    return value + "/v1/models"


class OpenAICompatibleLLM:
    def __init__(self, settings: dict, cfg: Config):
        self.settings = settings
        self.cfg = cfg
        self.label = "openai_compatible"

    def generate(self, system: str, user: str) -> str:
        endpoint = _chat_endpoint(self.settings["endpoint"])
        if not endpoint or not self.settings.get("model"):
            raise ProviderError("LLM endpoint/model not configured")
        body = _http_json(
            endpoint,
            payload={
                "model": self.settings["model"],
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "max_tokens": int(self.settings.get("max_tokens", 2048)),
                "temperature": float(self.settings.get("temperature", 0.7)),
                "top_p": float(self.settings.get("top_p", 1.0)),
                "stream": False,
            },
            headers=_headers(self.settings, self.cfg, "llm"),
            timeout=float(self.settings.get("timeout", 45)),
        )
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderError("provider response missing choices")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ProviderError("provider response missing content")
        return content

    def models(self) -> list[dict]:
        body = _http_json(
            _models_endpoint(self.settings["endpoint"]),
            headers=_headers(self.settings, self.cfg, "llm"),
            timeout=float(self.settings.get("timeout", 45)),
        )
        items = body.get("data") or body.get("models") or []
        if not isinstance(items, list):
            return []
        result = []
        for item in items:
            if isinstance(item, dict):
                value = item.get("id") or item.get("name")
            else:
                value = item
            if value:
                result.append({"id": str(value), "label": str(value)})
        return result


class OllamaLLM(OpenAICompatibleLLM):
    def __init__(self, settings: dict, cfg: Config):
        super().__init__(settings, cfg)
        self.label = "ollama"

    def _base(self) -> str:
        return (self.settings.get("endpoint") or "").strip().rstrip("/")

    def generate(self, system: str, user: str) -> str:
        base = self._base()
        if not base or not self.settings.get("model"):
            raise ProviderError("Ollama endpoint/model not configured")
        body = _http_json(
            base + "/api/chat",
            payload={
                "model": self.settings["model"],
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "stream": False,
                "options": {
                    "temperature": float(self.settings.get("temperature", 0.7)),
                    "top_p": float(self.settings.get("top_p", 1.0)),
                    "num_predict": int(self.settings.get("max_tokens", 2048)),
                },
            },
            headers={"Accept": "application/json", "User-Agent": "DJ-T/self-hosted"},
            timeout=float(self.settings.get("timeout", 45)),
        )
        message = body.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ProviderError("Ollama response missing content")
        return content

    def models(self) -> list[dict]:
        body = _http_json(
            self._base() + "/api/tags",
            headers={"Accept": "application/json", "User-Agent": "DJ-T/self-hosted"},
            timeout=float(self.settings.get("timeout", 45)),
        )
        items = body.get("models") or []
        return [
            {"id": str(item.get("name")), "label": str(item.get("name"))}
            for item in items if isinstance(item, dict) and item.get("name")
        ]


class CommandCodeLLM(OpenAICompatibleLLM):
    def __init__(self, settings: dict, cfg: Config):
        super().__init__(settings, cfg)
        self.label = "commandcode"
        self.settings = dict(settings)
        self.settings["endpoint"] = settings.get("endpoint") or COMMANDCODE_ENDPOINT
        self.settings["model"] = settings.get("model") or COMMANDCODE_MODEL


class OpenAISpeechTTS:
    def __init__(self, settings: dict, cfg: Config, *, label: str = "openai_speech"):
        self.settings = settings
        self.cfg = cfg
        self.label = label

    def synthesize(self, text: str, cache_key: str):
        from .commentary import _cache_dir, _duration, _normalize_commentary_mp3

        endpoint = _join_endpoint(self.settings.get("endpoint", ""), "/audio/speech")
        if not endpoint:
            raise ProviderError("TTS endpoint not configured")
        audio = _http_bytes(
            endpoint,
            payload={
                "model": self.settings.get("model") or "tts-1",
                "input": text,
                "voice": self.settings.get("voice") or "alloy",
                "response_format": "mp3",
                "speed": float(self.settings.get("speed", 1.0)),
            },
            headers={**_headers(self.settings, self.cfg, "tts"),
                     "Accept": "audio/mpeg, application/octet-stream"},
            timeout=float(self.settings.get("timeout", 120)),
        )
        if not audio:
            raise ProviderError("TTS returned empty audio")
        directory = _cache_dir(self.cfg)
        target = directory / f"{cache_key}.mp3"
        if target.is_file() and target.stat().st_size > 0:
            return target, _duration(target) or 0.0
        source = directory / f".{cache_key}.{os.getpid()}.src"
        temp = directory / f".{cache_key}.{os.getpid()}.mp3"
        try:
            source.write_bytes(audio)
            _normalize_commentary_mp3(source, temp)
            os.replace(temp, target)
            return target, _duration(target) or 0.0
        finally:
            for path in (source, temp):
                try:
                    path.unlink()
                except OSError:
                    pass

    def voices(self) -> list[dict]:
        endpoint = _join_endpoint(self.settings.get("endpoint", ""), "/audio/voices")
        if not endpoint:
            return []
        body = _http_json(
            endpoint,
            headers=_headers(self.settings, self.cfg, "tts"),
            timeout=float(self.settings.get("timeout", 120)),
        )
        items = body.get("voices") or body.get("data") or body
        if isinstance(items, dict):
            items = list(items)
        if not isinstance(items, list):
            return []
        return [
            {"id": str(item.get("id") if isinstance(item, dict) else item),
             "label": str(item.get("name") if isinstance(item, dict) else item)}
            for item in items
            if (item.get("id") if isinstance(item, dict) else item)
        ]


class KokoroTTS(OpenAISpeechTTS):
    def __init__(self, settings: dict, cfg: Config):
        super().__init__(settings, cfg, label="kokoro")


def build_llm(settings: dict, cfg: Config):
    provider = settings["llm"].get("provider", "none")
    if not settings["llm"].get("enabled", True):
        return None
    if provider == "openai_compatible":
        return OpenAICompatibleLLM(settings["llm"], cfg)
    if provider == "ollama":
        return OllamaLLM(settings["llm"], cfg)
    if provider == "commandcode":
        return CommandCodeLLM(settings["llm"], cfg)
    return None


def build_tts(settings: dict, cfg: Config):
    from .commentary import ChatterboxTTS, OpenAIRealtimeTTS, TTSChain

    def engine(name: str):
        name = LEGACY_PROVIDER_ALIASES.get(name, name)
        if name == "openai_speech":
            return OpenAISpeechTTS(settings["tts"], cfg)
        if name == "kokoro":
            return KokoroTTS(settings["tts"], cfg)
        if name == "openai_realtime":
            if not settings["tts"].get("model") or not settings["tts"].get("voice"):
                return None
            clone = replace(
                cfg,
                commentary_openai_key_file=settings["tts"].get("key_file") or "",
                commentary_openai_model=settings["tts"].get("model") or "",
                commentary_openai_voice=settings["tts"].get("voice") or "",
                commentary_tts_timeout=float(settings["tts"].get("timeout", 120)),
            )
            return OpenAIRealtimeTTS(clone) if _read_key(clone.commentary_openai_key_file) else None
        if name == "chatterbox":
            clone = replace(
                cfg,
                commentary_tts_url=settings["tts"].get("endpoint") or "",
                commentary_chatterbox_reference=settings["tts"].get("reference") or "",
                commentary_tts_timeout=float(settings["tts"].get("timeout", 120)),
            )
            return ChatterboxTTS(
                clone, reference=clone.commentary_chatterbox_reference or None,
            )
        return None

    if not settings["tts"].get("enabled", True):
        return None
    primary = engine(settings["tts"].get("provider", "none"))
    fallback = engine(settings["tts"].get("fallback", "none"))
    if primary is None:
        primary, fallback = fallback, None
    if primary is None:
        return None
    chain = TTSChain(primary, fallback)
    chain.cache_identity = "|".join([
        str(settings["tts"].get("provider") or "none"),
        str(settings["tts"].get("model") or ""),
        str(settings["tts"].get("voice") or ""),
        str(settings["tts"].get("reference") or ""),
        str(settings["tts"].get("fallback") or "none"),
    ])
    return chain


def test_llm(settings: dict, cfg: Config) -> dict:
    provider = build_llm(settings, cfg)
    if provider is None:
        return {"ok": False, "message": "LLM provider is disabled"}
    try:
        try:
            models = provider.models()
        except Exception:
            models = []
        if models:
            return {"ok": True, "message": f"Connected; {len(models)} model(s)", "label": provider.label}
        provider.generate("Return a JSON object.", '{"ping": true}')
        return {"ok": True, "message": "Connected", "label": provider.label}
    except Exception as exc:
        return {"ok": False, "message": str(exc), "label": provider.label}


def discover_models(settings: dict, cfg: Config) -> dict:
    provider = build_llm(settings, cfg)
    if provider is None:
        return {"items": [], "message": "LLM provider is disabled"}
    try:
        return {"items": provider.models()}
    except Exception as exc:
        return {"items": [], "message": str(exc)}


def discover_voices(settings: dict, cfg: Config) -> dict:
    provider = build_tts(settings, cfg)
    if provider is None:
        return {"items": [], "message": "TTS provider is disabled"}
    voices = getattr(provider, "voices", None)
    if voices is None and getattr(provider, "primary", None) is not None:
        voices = getattr(provider.primary, "voices", None)
    if voices is None:
        return {"items": [], "message": "Voice discovery is not supported for this provider"}
    try:
        return {"items": voices()}
    except Exception as exc:
        return {"items": [], "message": str(exc)}


def test_tts(settings: dict, cfg: Config, text: str = "This is a DJ-T voice test.") -> dict:
    provider = build_tts(settings, cfg)
    if provider is None:
        return {"ok": False, "message": "TTS provider is disabled"}
    try:
        signature = json.dumps(settings.get("tts", {}), sort_keys=True)
        cache_key = "admin-test-" + hashlib.sha1(
            (text + "|" + signature).encode("utf-8")
        ).hexdigest()[:16]
        path, duration = provider.synthesize(text, cache_key)
        return {
            "ok": True, "message": f"Connected; {duration:.1f}s preview",
            "label": getattr(provider, "last_label", getattr(provider, "label", "tts")),
        }
    except Exception as exc:
        return {"ok": False, "message": str(exc), "label": "tts"}


def preview_tts(settings: dict, cfg: Config, text: str = "This is a DJ-T voice test."):
    provider = build_tts(settings, cfg)
    if provider is None:
        raise ProviderError("TTS provider is disabled")
    signature = json.dumps(settings.get("tts", {}), sort_keys=True)
    cache_key = "admin-preview-" + hashlib.sha1(
        (text + "|" + signature).encode("utf-8")
    ).hexdigest()[:16]
    return provider.synthesize(text, cache_key)
