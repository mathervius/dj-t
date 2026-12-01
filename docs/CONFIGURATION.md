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

## Commentary text

The current baseline accepts an OpenAI-compatible chat-completions endpoint.
No provider is configured by default.

| Variable | Default | Notes |
|---|---|---|
| `DJT_COMMENTARY_ENABLED` | `0` | Optional |
| `DJT_LLM_ENDPOINT` | empty | OpenAI-compatible `/v1/chat/completions` URL |
| `DJT_LLM_MODEL` | empty | Provider model name |
| `DJT_LLM_KEY_FILE` | empty | Optional secret file path; omit for local endpoints |

The request format is JSON chat completions. The existing deterministic DJ
fallback is used when no provider/key is configured or the call fails.

## TTS

No provider is configured by default.

| Variable | Default | Notes |
|---|---|---|
| `DJT_COMMENTARY_TTS_PRIMARY` | `none` | `none`, `chatterbox`, `chatterbox_reference`, `openai_realtime` |
| `DJT_COMMENTARY_TTS_FALLBACK` | `none` | Optional fallback |
| `DJT_COMMENTARY_TTS_URL` | empty | ComfyUI-compatible TTS base URL |
| `DJT_COMMENTARY_TTS_TIMEOUT` | `120` | Synthesis timeout |
| `DJT_COMMENTARY_CHATTERBOX_REFERENCE` | empty | User-supplied reference voice on the TTS service |
| `DJT_OPENAI_KEY_FILE` | empty | Optional OpenAI-compatible/realtime key file |
| `DJT_OPENAI_VOICE` | empty | Provider voice |
| `DJT_OPENAI_MODEL` | empty | Provider model |

Do not place reference voice files, API keys, or model weights in this
repository or the Docker build context.

## Weather

Weather is disabled until configured.

| Variable | Default | Notes |
|---|---|---|
| `DJT_WEATHER_ZIP` | empty | U.S. ZIP code |
| `DJT_WEATHER_TIMEZONE` | `UTC` | IANA timezone; use the station's local timezone |

## Secrets

Prefer files mounted read-only at runtime. The application checks key-file
ownership/mode and never writes provider keys to SQLite or logs.

## First-run

The current web flow creates the first admin through `/api/auth/bootstrap` when
the users table is empty. This baseline is not yet safe to expose on the open
internet before setup; a setup token is a planned hardening item. Configure and
complete first-run setup on a trusted network before exposing the service.
