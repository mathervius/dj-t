# AI Provider Configuration

No AI provider is configured on a fresh installation. Music playback, scanning,
stations, metadata, and the web UI work without one. Provider failures skip
commentary and never stop playback.

Configuration is applied in this order:

1. non-empty environment variable
2. setting saved from the admin **AI Providers** screen
3. built-in default

Environment values are intended for automated deployments. If an environment
variable is set, it overrides the corresponding saved value. Blank environment
variables are treated as unset. The admin screen marks environment-managed
fields and disables their controls; a save that attempts to change one is
rejected instead of reporting success while the environment still wins.

## Text / LLM providers

| Provider | API shape | Notes |
|---|---|---|
| `openai_compatible` | `POST /v1/chat/completions` | Works with OpenAI-compatible servers such as vLLM, LM Studio, LocalAI, and compatible gateways. Endpoint may be a base URL ending in `/v1` or a full chat-completions URL. |
| `ollama` | Native `POST /api/chat`, `GET /api/tags` | Endpoint is the Ollama base URL, usually `http://host:11434`. |
| `commandcode` | OpenAI-compatible chat-completions | Compatibility preset for the existing CommandCode integration. The endpoint/model can be overridden. |

LLM settings:

```text
enabled
provider
endpoint
model
API key (admin credential)
timeout
max_tokens (default 2048; reasoning models can consume
substantial reasoning tokens)
temperature
top_p
```

Model discovery uses `/v1/models` for OpenAI-compatible endpoints and
`/api/tags` for Ollama. Manual model entry always remains available.

## TTS providers

| Provider | API shape | Notes |
|---|---|---|
| `openai_speech` | `POST /v1/audio/speech` | Generic OpenAI-compatible speech endpoint. |
| `openai_realtime` | OpenAI Realtime WebSocket | Existing realtime voice adapter; requires a key, model, and voice. |
| `chatterbox` | ComfyUI `/prompt` and `/view` | Existing ComfyUI/Chatterbox adapter; optional provider-side reference voice filename. No voice model is bundled. |
| `kokoro` | OpenAI-compatible `/v1/audio/speech` | Kokoro-FastAPI-compatible endpoint; voice discovery uses `/v1/audio/voices` when the server exposes it. |

TTS settings:

```text
enabled
provider
fallback provider
endpoint
model
voice
reference voice filename
API key
timeout
speed
```

A fallback provider is optional. The primary and fallback are tried in order;
audio caches are labelled by provider identity, model, voice, reference, and
fallback configuration so switching does not reuse incompatible audio.

## Admin workflow

1. Open the profile menu as an administrator.
2. Choose **AI providers**.
3. Set the provider, endpoint, model, and voice.
4. Enter an API key if the provider requires one. The key is written to a
   protected file under the data volume; it is never returned by an API or
   written to SQLite/logs.
5. Use **Fetch models/voices** where supported, or enter the value manually.
6. Use **Test connection** and **Preview voice**.
7. Save settings. Commentary uses the new configuration without restarting the
   container or interrupting active streams.

## Cache identity

Text cache keys include provider, model, endpoint, DJ name, personality, and
speaking style. Audio cache identities include provider, model, voice,
reference, and fallback configuration. Changing relevant settings creates new
cache entries instead of silently reusing another provider's output.

## Migration

Existing environment-based provider configuration is read as a seed and remains
configurable through the admin screen. Existing commentary history and cached
audio are not deleted. Provider-specific cache labels from older deployments may
remain; new output uses the generalized identity.

The public baseline does not contain production credentials, production
commentary caches, voice assets, or downloaded provider data.
