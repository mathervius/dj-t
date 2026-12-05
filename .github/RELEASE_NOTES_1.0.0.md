# DJ-T 1.0.0

First public server release of DJ-T: **Your music. Your AI. Your radio.**

## Highlights

- All-in-one self-hosted server: SQLite, music scanner, station engine, queue,
  web player, and admin UI
- Single container with read-only music and persistent `/data`
- Optional OpenAI-compatible/Ollama/CommandCode LLM support
- Optional OpenAI-compatible, OpenAI Realtime, Chatterbox/ComfyUI, and Kokoro TTS
- Optional weather, DJ persona, commentary caching, and provider failure isolation
- First-run setup token, account authentication, per-user playback ownership,
  rate limits, and browser CSRF/origin protection
- Desktop and mobile web UI
- Compatible with the released native iOS client
- Optional operator-supplied chart data; no chart dataset is redistributed

## Install

```sh
mkdir -p dj-t/data dj-t/music
cd dj-t
curl -O https://raw.githubusercontent.com/mathervius/dj-t/main/compose.yaml
# set DJT_IMAGE=ghcr.io/mathervius/dj-t:1.0.0 and configure paths in .env; then:
docker compose pull
docker compose up -d --no-build
docker compose logs dj-t | grep initial_setup_token
```

Open the web UI, complete first-run setup, and create a station. AI is optional.

## Compatibility

- Server version: `1.0.0`
- Schema: 13
- Native iOS: released App Store client; no server URL changes or app rebuild
  required for compatible deployments
- Existing installations: schema 12 upgrades to 13; use a consistent data copy
  and retain rollback material

## Corresponding source

The complete DJ-T source and Dockerfile are published with this release under
GPL-3.0-or-later. Source locations for Debian/base-image components, FFmpeg, and
Mutagen are recorded in `SOURCE_OFFER.md` in the repository and image.

## Publication decision

- Proposed GitHub repository: `mathervius/dj-t`
- Proposed image: `ghcr.io/mathervius/dj-t:1.0.0`
- Publication remains subject to owner approval.
- Optional provider services and chart bundles remain the operator's
  responsibility; no credentials or chart dataset are bundled.
- No commercial support, uptime guarantee, or hosted service is offered.

## Verification

- Regression suite: 231 passed, 5 skipped at release preparation.
- Fresh amd64/arm64 container builds and smoke tests completed.
- Production cutover to m6.10.2 completed; 1.0.0 is the public version label for
  the same server baseline.
