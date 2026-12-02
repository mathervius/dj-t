"""Configuration for the DJ-T standalone server.

All paths and tunables come from the environment so the same image can run in
development, tests, and container deployments without code changes.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

APP_VERSION = "m6.10.0"


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


@dataclass(frozen=True)
class Config:
    music_dir: Path
    data_dir: Path
    db_path: Path
    artwork_dir: Path
    static_dir: Path
    host: str = "0.0.0.0"
    port: int = 8080
    bitrate: str = "192k"
    scan_workers: int = 8
    scan_roots: tuple[str, ...] = field(default_factory=tuple)
    scan_on_start: bool = False
    scan_interval_hours: float = 24.0
    max_sessions: int = 4
    session_ttl_hours: int = 72
    session_stale_minutes: int = 30
    auth_required: bool = True
    login_max_attempts: int = 10
    login_window_seconds: int = 300
    bootstrap_max_attempts: int = 5
    bootstrap_window_seconds: int = 600
    chunk_bytes: int = 8192
    queue_chunks: int = 16
    stream_lead_seconds: float = 2.0
    version: str = APP_VERSION
    enrich_enabled: bool = False
    enrich_online: bool = True
    enrich_contact: str = ""
    enrich_daily_requests: int = 300
    enrich_queue_max: int = 200
    enrich_min_interval_mb: float = 2.5
    enrich_min_interval_lyrics: float = 0.7
    enrich_timeout: float = 10.0
    enrich_retry_minutes: int = 60
    enrich_coverage_batch: int = 8
    commentary_enabled: bool = False
    commentary_llm_endpoint: str = ""
    commentary_llm_model: str = ""
    commentary_llm_key_file: str = ""
    commentary_tts_url: str = ""
    commentary_tts_timeout: float = 120.0
    commentary_tts_primary: str = "none"
    commentary_tts_fallback: str = "none"
    commentary_chatterbox_reference: str = ""
    commentary_openai_key_file: str = ""
    commentary_openai_voice: str = ""
    commentary_openai_model: str = ""
    commentary_weather_zip: str = ""
    commentary_weather_timezone: str = "UTC"

    @classmethod
    def from_env(cls) -> "Config":
        music_dir = Path(os.environ.get("DJT_MUSIC_DIR", "/music")).expanduser()
        data_dir = Path(os.environ.get("DJT_DATA_DIR", "/data")).expanduser()
        roots_raw = os.environ.get("DJT_SCAN_ROOTS", "").strip()
        roots = tuple(
            part.strip().strip("/")
            for part in roots_raw.split(",")
            if part.strip().strip("/")
        )
        return cls(
            music_dir=music_dir,
            data_dir=data_dir,
            db_path=data_dir / "djt.sqlite3",
            artwork_dir=data_dir / "artwork",
            static_dir=Path(__file__).resolve().parent / "static",
            host=os.environ.get("DJT_HOST", "0.0.0.0"),
            port=_env_int("DJT_PORT", 8080, 1, 65535),
            bitrate=os.environ.get("DJT_TRANSCODE_BITRATE", "192k"),
            scan_workers=_env_int("DJT_SCAN_WORKERS", 8, 1, 32),
            scan_roots=roots,
            scan_on_start=_env_bool("DJT_SCAN_ON_START", False),
            scan_interval_hours=float(os.environ.get("DJT_SCAN_INTERVAL_HOURS", "24")),
            max_sessions=_env_int("DJT_MAX_SESSIONS", 4, 1, 32),
            session_ttl_hours=_env_int("DJT_SESSION_TTL_HOURS", 72, 1, 24 * 30),
            session_stale_minutes=_env_int("DJT_SESSION_STALE_MINUTES", 30, 1, 24 * 60),
            auth_required=_env_bool("DJT_AUTH_REQUIRED", True),
            login_max_attempts=_env_int("DJT_LOGIN_MAX_ATTEMPTS", 10, 1, 100),
            login_window_seconds=_env_int("DJT_LOGIN_WINDOW_SECONDS", 300, 10, 86400),
            bootstrap_max_attempts=_env_int("DJT_BOOTSTRAP_MAX_ATTEMPTS", 5, 1, 100),
            bootstrap_window_seconds=_env_int(
                "DJT_BOOTSTRAP_WINDOW_SECONDS", 600, 10, 86400
            ),
            chunk_bytes=_env_int("DJT_CHUNK_BYTES", 8192, 1024, 65536),
            queue_chunks=_env_int("DJT_QUEUE_CHUNKS", 16, 2, 256),
            stream_lead_seconds=float(os.environ.get("DJT_STREAM_LEAD_SECONDS", "2.0")),
            version=os.environ.get("DJT_VERSION", APP_VERSION),
            enrich_enabled=_env_bool("DJT_ENRICH_ENABLED", False),
            enrich_online=_env_bool("DJT_ENRICH_ONLINE", True),
            enrich_contact=os.environ.get("DJT_ENRICH_CONTACT", ""),
            enrich_daily_requests=_env_int("DJT_ENRICH_DAILY_REQUESTS", 300, 10, 5000),
            enrich_queue_max=_env_int("DJT_ENRICH_QUEUE_MAX", 200, 10, 2000),
            enrich_min_interval_mb=float(os.environ.get("DJT_ENRICH_MIN_INTERVAL_MB", "2.5")),
            enrich_min_interval_lyrics=float(os.environ.get("DJT_ENRICH_MIN_INTERVAL_LYRICS", "0.7")),
            enrich_timeout=float(os.environ.get("DJT_ENRICH_TIMEOUT", "10")),
            enrich_retry_minutes=_env_int("DJT_ENRICH_RETRY_MINUTES", 60, 1, 1440),
            enrich_coverage_batch=_env_int("DJT_ENRICH_COVERAGE_BATCH", 8, 1, 50),
            commentary_enabled=_env_bool("DJT_COMMENTARY_ENABLED", False),
            commentary_llm_endpoint=os.environ.get("DJT_LLM_ENDPOINT", ""),
            commentary_llm_model=os.environ.get("DJT_LLM_MODEL", ""),
            commentary_llm_key_file=(
                os.environ.get("DJT_LLM_KEY_FILE")
                or os.environ.get("DJT_COMMANDCODE_KEY_FILE", "")
            ),
            commentary_tts_url=os.environ.get("DJT_COMMENTARY_TTS_URL", ""),
            commentary_tts_timeout=float(os.environ.get("DJT_COMMENTARY_TTS_TIMEOUT", "120")),
            commentary_tts_primary=os.environ.get("DJT_COMMENTARY_TTS_PRIMARY", "none"),
            commentary_tts_fallback=os.environ.get("DJT_COMMENTARY_TTS_FALLBACK", "none"),
            commentary_chatterbox_reference=os.environ.get(
                "DJT_COMMENTARY_CHATTERBOX_REFERENCE", ""
            ),
            commentary_openai_key_file=os.environ.get("DJT_OPENAI_KEY_FILE", ""),
            commentary_openai_voice=os.environ.get("DJT_OPENAI_VOICE", ""),
            commentary_openai_model=os.environ.get("DJT_OPENAI_MODEL", ""),
            commentary_weather_zip=os.environ.get("DJT_WEATHER_ZIP", ""),
            commentary_weather_timezone=os.environ.get("DJT_WEATHER_TIMEZONE", "UTC"),
        )

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.artwork_dir.mkdir(parents=True, exist_ok=True)
