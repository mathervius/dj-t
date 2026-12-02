# DJ-T

DJ-T is a self-hosted music radio server. It indexes a local music library and
serves a continuous, server-owned radio experience to the bundled web player
and compatible native clients.

This repository is the **public server baseline**. The native iOS source is
kept separately for now.

## Features

- Local music library scanning and metadata extraction
- SQLite-backed catalog, stations, queues, and play history
- Server-paced/client-paced playback and finite-file audio delivery
- Optional metadata enrichment and lyrics lookup
- Optional AI commentary, weather, and TTS through operator-configured
  providers, with an admin AI settings screen
- Admin web UI for users, stations, metadata, enrichment, and active listeners
- Single all-in-one container; no external database, broker, or inference
  service required

## Quick start

1. Copy `.env.example` to `.env` and set `MUSIC_DIR` and `DATA_DIR`.
2. Put your music library in `MUSIC_DIR` (mounted read-only at `/music`).
3. Build and start:

```sh
docker compose up -d --build
```

4. Find the one-time setup token in the container log:

```sh
docker compose logs web | grep initial_setup_token
```

5. Open `http://127.0.0.1:8080/`, enter the token, create the first
   administrator, confirm the music mount, and start indexing. The setup token
   is invalidated immediately after the administrator is created.

Existing installations with an administrator account skip setup automatically.

The first run has no configured AI/TTS provider and no default weather location.
Music playback, scanning, stations, metadata, and the web UI work without any
cloud service.

## Configuration

See `.env.example`, `docs/CONFIGURATION.md`, `docs/AI_PROVIDERS.md`, and
`docs/PRODUCTION_MIGRATION.md`.
Administrators can change AI providers and voice/persona settings in the web UI
without rebuilding or restarting the container.

Important:

- `/music` must contain your library and is mounted read-only.
- `/data` holds SQLite, artwork, caches, and backups; keep it on local disk.
- If enrichment is enabled, set a real contact URL or email in
  `DJT_ENRICH_CONTACT`.
- Optional LLM/TTS configuration is not required for playback. Configure only
  providers you are authorized to use.
- Never commit `.env`, credentials, databases, setup tokens, downloaded lyrics,
  or provider response caches. The setup token lives in `/data/setup-token`
  while setup is in progress and is removed after completion.

## Development

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

The runtime image installs only `requirements.txt`.

## Security

This is a self-hosted household/family radio server, not a hardened
multi-tenant SaaS platform. First-run setup uses a one-time token from the
container logs; login/bootstrap attempts are rate limited; browser cookie
sessions use CSRF and origin checks; playback sessions are owned per account.
Do not expose the container directly to the public internet. Use a trusted
HTTPS reverse proxy, keep the admin interface private, and review
`SECURITY.md` before deployment.

## Licensing

DJ-T is distributed under **GPL-3.0-or-later**. See `LICENSE`, `NOTICE`,
`THIRD_PARTY_NOTICES.md`, and `docs/LICENSING.md` for dependency, FFmpeg,
chart-data, and corresponding-source obligations.

The public source does not include production data, personal voice assets,
credentials, downloaded lyrics, or owner infrastructure details.
