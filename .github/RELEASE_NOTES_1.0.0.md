# DJ-T 1.0.0

**Your music. Your AI. Your radio.**

First public server release of DJ-T: a free, self-hosted music radio server for
your own library, with a browser player and a free native iPhone/iPad app.

<a href="https://apps.apple.com/us/app/dj-t/id6836889176">Download DJ-T on the App Store</a>

The iOS app is free and connects to your own DJ-T server. There is no hosted DJ-T
service and no subscription.

## Highlights

- **Your library, your radio** — local scanning, metadata extraction, SQLite
  catalog, queues, play history, and finite-file range delivery
- **Natural-language station creation** — describe what you want, such as
  "90s alternative with deeper cuts" or "heavy music like Tool and Chevelle"
- **Automatic metadata and lyrics enrichment** — optional provider-backed
  research with cached evidence and conservative matching
- **Lyrics-based Work Safe filtering** — family/shop-friendly station policies
  using available metadata, lyrics, and safety classification
- **Shared station library** — everyone can use the same stations while each
  account keeps its own playback session and queue
- **Optional AI DJ** — compatible OpenAI/Ollama/CommandCode text models,
  OpenAI-compatible or OpenAI Realtime speech, Chatterbox/ComfyUI, and Kokoro
  TTS; deterministic fallback and playback isolation when providers fail
- **Optional weather and DJ persona** — configurable in the admin UI
- **Admin web UI** — users, stations, metadata, enrichment, Active Streamers,
  chart evidence, and AI providers
- **Single container** — SQLite and `/data` persistence, read-only `/music`
- **First-run setup** — one-time logged setup token, per-user session ownership,
  login/bootstrap rate limits, and browser CSRF/origin protection
- **Desktop and mobile web UI**, plus the released native iOS client

No chart dataset is redistributed. Operators may supply optional local chart
data through `DJT_CHART_DATA`.

## Install

```sh
mkdir -p dj-t/music dj-t/data
cd dj-t
curl -O https://raw.githubusercontent.com/mathervius/dj-t/main/compose.yaml
cat > .env <<ENV
MUSIC_DIR=$PWD/music
DATA_DIR=$PWD/data
DJT_IMAGE=ghcr.io/mathervius/dj-t:1.0.0
ENV
docker compose pull
docker compose up -d
docker compose logs dj-t | grep initial_setup_token
```

Put your music in `dj-t/music`, open `http://127.0.0.1:8080/`, and complete the
one-time setup with the token from the log. AI is optional and can be skipped.

If the host folders are owned by another user, set `PUID` and `PGID` in `.env`
to that user and group.

## Native iOS app

Download: <https://apps.apple.com/us/app/dj-t/id6836889176>

The app is free and connects to your own server. Existing installations keep
their server URL and accounts.

## Compatibility

- Server version: `1.0.0`
- Schema: 13
- Existing schema 12 installations upgrade in place. Back up `/data` first.
  Never point an older image at a migrated schema-13 database; keep rollback
  material until the upgrade is verified.

## Licensing and corresponding source

DJ-T is distributed under **GPL-3.0-or-later**. Complete DJ-T source and the
Dockerfile for this release are in this repository at tag `v1.0.0`.
`SOURCE_OFFER.md` records source locations for the exact base image, Debian
packages, FFmpeg, and Mutagen included in the container.

The release image excludes credentials, private data, personal voice assets,
downloaded lyrics, provider caches, and chart datasets. Optional provider
services and operator-supplied chart data are the operator's responsibility.

No commercial support, uptime guarantee, or hosted service is offered.
