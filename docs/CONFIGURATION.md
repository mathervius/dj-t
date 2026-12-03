# Configuration

Copy `.env.example` to `.env`. Compose uses `.env` for host paths and passes the
same environment to the container.

## Core

| Variable | Default | Notes |
|---|---|---|
| `DJT_MUSIC_DIR` | `/music` | Container music root; Compose mounts `MUSIC_DIR` there read-only |
| `DJT_DATA_DIR` | `/data` | Container data root; keep on local disk |
| `DJT_HOST_PORT` | `8080` | Compose-only host port |
| `PUID` / `PGID` | `10001` | Container user/group for bind-mount permissions |
| `DJT_AUTH_REQUIRED` | `1` | Keep enabled for public deployments |
| `DJT_SCAN_ON_START` | `1` in example | Set `0` to skip the startup scan |
| `DJT_SCAN_INTERVAL_HOURS` | `24` | `0` disables scheduled scans |
| `DJT_SCAN_WORKERS` | `4` in example | Keep modest on small hosts |
| `DJT_MAX_SESSIONS` | `4` | Concurrent playback sessions |
| `DJT_SESSION_TTL_HOURS` | `72` | Session retention |
| `DJT_SESSION_STALE_MINUTES` | `30` | Session activity/staleness window |

## Metadata enrichment

| Variable | Default | Notes |
|---|---|---|
| `DJT_ENRICH_ENABLED` | `0` | Optional |
| `DJT_ENRICH_ONLINE` | `1` | Used only when enrichment is enabled |
| `DJT_ENRICH_CONTACT` | empty | Required by MusicBrainz when enabled |
| `DJT_ENRICH_DAILY_REQUESTS` | `300` | Conservative request budget |
| `DJT_ENRICH_QUEUE_MAX` | `200` | Queue cap |
| `DJT_ENRICH_MIN_INTERVAL_MB` | `2.5` | Seconds between MusicBrainz requests |
| `DJT_ENRICH_MIN_INTERVAL_LYRICS` | `0.7` | Seconds between lyrics requests |
| `DJT_ENRICH_RETRY_MINUTES` | `60` | Retry delay |
| `DJT_ENRICH_COVERAGE_BATCH` | `8` | Automatic coverage batch |

## Authentication and setup

First-run setup requires a one-time token written to the container log as
`initial_setup_token=...`. The token is persisted at `/data/setup-token` while
setup is incomplete so a restart during setup can continue; it is deleted after
the first administrator is created. Existing installations with an enabled
administrator skip the setup screen automatically.

| Variable | Default | Notes |
|---|---|---|
| `DJT_AUTH_REQUIRED` | `1` | Require account login and setup |
| `DJT_LOGIN_MAX_ATTEMPTS` | `10` | Failed logins per client before temporary block |
| `DJT_LOGIN_WINDOW_SECONDS` | `300` | Login block window |
| `DJT_BOOTSTRAP_MAX_ATTEMPTS` | `5` | Invalid setup-token attempts before temporary block |
| `DJT_BOOTSTRAP_WINDOW_SECONDS` | `600` | Setup block window |

Browser cookie authentication uses `SameSite=Lax`, same-origin checks, and a
readable CSRF cookie/header pair. Native clients that do not send browser
`Origin`/`Referer` headers remain compatible. Login and setup failures are rate
limited in memory; rate-limit state resets when the container restarts.

## Optional chart data

No chart dataset is included. A compatible operator-supplied JSON or gzip JSON
bundle may be mounted and imported.

| Variable | Default | Notes |
|---|---|---|
| `DJT_CHART_DATA` | empty | Absolute path to a local chart bundle; see `docs/CHART_DATA.md` |

The import is cached in SQLite and re-matched when the track count or bundle
fingerprint changes. Removing the bundle does not delete existing evidence.

## AI, commentary, and TTS

See `docs/AI_PROVIDERS.md` for supported APIs, discovery, testing, and cache
identity. No provider is configured by default.

| Variable | Default | Notes |
|---|---|---|
| `DJT_COMMENTARY_ENABLED` | `0` | Optional global commentary toggle |
| `DJT_AI_DJ_NAME` | `DJ-T` | Display name/persona |
| `DJT_AI_PERSONALITY` | empty | Optional personality instructions |
| `DJT_AI_SPEAKING_STYLE` | empty | Optional speaking-style instructions |
| `DJT_AI_FREQUENCY` | empty | `low`, `normal`, `high`; empty preserves per-session choices |
| `DJT_LLM_ENABLED` | `0` | Optional LLM |
| `DJT_LLM_PROVIDER` | `none` | `openai_compatible`, `ollama`, `commandcode` |
| `DJT_LLM_ENDPOINT` | empty | Provider base/full endpoint |
| `DJT_LLM_MODEL` | empty | Provider model |
| `DJT_LLM_KEY_FILE` | empty | Protected key file |
| `DJT_LLM_TIMEOUT` | `45` | Seconds |
| `DJT_LLM_MAX_TOKENS` | `2048` | Generation limit; reasoning models may need the higher default |
| `DJT_LLM_TEMPERATURE` | `0.7` | Generation parameter |
| `DJT_LLM_TOP_P` | `1.0` | Generation parameter |
| `DJT_TTS_ENABLED` | `0` | Optional TTS |
| `DJT_TTS_PROVIDER` | `none` | `openai_speech`, `openai_realtime`, `chatterbox`, `kokoro` |
| `DJT_TTS_FALLBACK` | `none` | Optional fallback provider |
| `DJT_TTS_BASE_URL` | empty | Provider endpoint |
| `DJT_TTS_MODEL` | empty | Provider model |
| `DJT_TTS_VOICE` | empty | Provider voice |
| `DJT_TTS_KEY_FILE` | empty | Protected key file |
| `DJT_TTS_REFERENCE` | empty | Provider-side reference voice filename |
| `DJT_TTS_TIMEOUT` | `120` | Seconds |
| `DJT_TTS_SPEED` | `1.0` | Speech speed where supported |
| `DJT_WEATHER_ENABLED` | `0` | Optional weather announcements |
| `DJT_WEATHER_ZIP` | empty | U.S. ZIP code |
| `DJT_WEATHER_TIMEZONE` | `UTC` | IANA timezone |

Legacy environment names such as `DJT_COMMENTARY_TTS_PRIMARY`,
`DJT_COMMENTARY_TTS_URL`, `DJT_COMMANDCODE_KEY_FILE`, and `DJT_OPENAI_*` are
accepted as migration aliases. The admin UI saves non-secret values; API keys
are written to protected files under the data volume.

The deterministic DJ fallback is used when no text provider/key is configured
or the call fails. Commentary audio requires a configured TTS provider; a TTS
failure skips the clip and never stops music.

## Secrets

Prefer files mounted read-only at runtime. The application checks key-file
ownership/mode and never writes provider keys to SQLite or logs.

## First-run

The current web flow creates the first admin through `/api/auth/bootstrap` when
the users table is empty. This baseline is not yet safe to expose on the open
internet before setup; a setup token is a planned hardening item. Configure and
complete first-run setup on a trusted network before exposing the service.
