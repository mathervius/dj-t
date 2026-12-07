# DJ-T

**Your music. Your AI. Your radio.**

<p>
  <a href="https://apps.apple.com/us/app/dj-t/id6836889176">
    <img src="docs/screenshots/app-store-badge.svg" alt="Download on the App Store" height="48">
  </a>
</p>

DJ-T is a free, community-oriented, self-hosted music radio server. It indexes
your local library and turns it into a continuous, server-owned listening
experience for the bundled web player and the native iPhone/iPad app.

The native iOS app is **free** and connects to **your own DJ-T server** — your
library, your stations, your accounts, and your network. There is no hosted DJ-T
service and no subscription.

DJ-T is a hobby project, not a commercial service. There is no guaranteed
availability, hosted offering, or commercial support commitment.

![DJ-T desktop player](docs/screenshots/player-desktop.jpg)

<p align="center">
  <img src="docs/screenshots/player-mobile.jpg" alt="DJ-T mobile player" width="260">
</p>

Screenshots use synthetic test music and test station names.

## Features

- **Artist radio that stays varied** — named seeds remain regularly featured
  without taking over the station over long playback
- Local-library scanning and metadata extraction
- **Automatic metadata and lyrics enrichment**, plus lyrics-based **Work Safe**
  filtering for family/shop playback
- **Natural-language station creation** — describe a station such as
  “90s alternative with deeper cuts” or “heavy music like Tool and Chevelle”
- **Shared station library** — the household can use the same stations while
  each account keeps its own playback session and queue
- SQLite-backed catalog, stations, queues, and play history
- Server-paced/client-paced playback with finite-file range delivery
- Optional DJ commentary, weather, and TTS
- Admin UI for users, stations, metadata, enrichment, Active Streamers, and AI
  providers
- Optional operator-supplied chart evidence
- One all-in-one container; no external database, broker, or inference engine
- Works fully without AI or cloud services

## Quick start

### What you need

- Docker Engine with Docker Compose v2
- A music directory readable by the container
- A writable application-data directory

### Install the released image

```sh
mkdir -p dj-t/music dj-t/data
cd dj-t
curl -O https://raw.githubusercontent.com/mathervius/dj-t/main/compose.yaml
cat > .env <<EOF
MUSIC_DIR=$PWD/music
DATA_DIR=$PWD/data
DJT_IMAGE=ghcr.io/mathervius/dj-t:1.0.1
EOF
docker compose pull
docker compose up -d
```

Put your music in `dj-t/music`, then continue with the setup token below. If the
folders are owned by another host user, set `PUID` and `PGID` in `.env` to that
user and group.

### Install from a source checkout

```sh
cp .env.example .env
# Edit .env and set MUSIC_DIR, DATA_DIR, and optionally PUID/PGID.
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

The release Compose file defaults to the published `ghcr.io/mathervius/dj-t:1.0.1`
image. `.env.example` documents optional settings; only the two host paths are
required for a normal LAN install.

### Get the setup token and finish setup

```sh
docker compose logs dj-t | grep initial_setup_token
```

Open `http://127.0.0.1:8080/`, enter the one-time token, create the first
administrator, confirm the music mount, and optionally start indexing. The token
is deleted after the administrator is created and is not shown by the API.

Then create a station from the station drawer and press play.

## First-run setup

A fresh installation has no configured AI provider. Setup is a one-time browser
flow:

1. Read the token from `docker compose logs dj-t`.
2. Create the administrator account.
3. Confirm the music folder and choose whether to index it in the background.
4. Optionally open **AI providers** to configure LLM/TTS, DJ personality, and
   weather. Use **Skip for now — configure later** (or **Back to player** after
   configuration) to enter the player without AI.

Existing installations with an enabled administrator bypass setup. Container
restarts do not reopen administrator provisioning.

The token is stored at `/data/setup-token` with mode `600` only while setup is
incomplete, so a restart during setup can continue with the same token.

## AI and TTS providers

No provider is configured or required by default. Configure providers later from
the administrator **AI providers** screen. See `docs/AI_PROVIDERS.md` for request
shapes, precedence, discovery, and cache behavior. Provider terms and migration notes are in `docs/PROVIDER_TERMS.md` and
`docs/PRODUCTION_MIGRATION.md`.

| Type | Supported providers |
|---|---|
| Text / LLM | OpenAI-compatible `/v1/chat/completions`, native Ollama, CommandCode-compatible preset |
| Speech / TTS | OpenAI-compatible `/v1/audio/speech`, OpenAI Realtime, Chatterbox/ComfyUI, Kokoro-compatible speech API |
| Weather | Optional local ZIP/timezone configuration through the admin screen |

Provider changes take effect without restarting the container and do not
interrupt active playback. A provider failure skips commentary or uses the
deterministic DJ fallback; music playback is never on the provider path.

API keys entered in the admin UI are written to protected files under
`/data/secrets`, not to SQLite or API responses. Environment-managed settings
are labelled and cannot be silently overridden by the UI.

## Running without AI

Leave LLM and TTS disabled. Scanning, stations, queues, playback, metadata,
lyrics, and the web player work normally. Weather and commentary remain off until
configured. No cloud service or external inference engine is required.

## Music library

- Mount the library read-only at `/music` (or set `MUSIC_DIR`).
- Supported file types: MP3, FLAC, M4A/AAC, OGG/Opus, WAV, AIFF, APE, and WMA.
- Embedded tags are preferred; sidecar `.lrc`, `.txt`, and cover images are used
  where available.
- Keep the library on a local filesystem or a stable network mount. Very large
  libraries scan best with adequate CPU and memory.
- Optional scan roots can limit indexing to subdirectories.
- Do not put the library inside `/data`.

The container's default user is UID/GID `10001`. If your host directories are
owned by another user, set `PUID` and `PGID` in `.env`, or make the data
directory writable by UID 10001. The music mount only needs read access.

## Reverse proxy and HTTPS

Put DJ-T behind a trusted reverse proxy and do not expose the container port
directly to the public internet. Bind it to localhost if the proxy runs on the
same host:

```yaml
ports:
  - "127.0.0.1:8080:8080"
```

An nginx example:

```nginx
server {
    listen 443 ssl http2;
    server_name radio.example.com;

    ssl_certificate     /etc/letsencrypt/live/radio.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/radio.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}
```

Review `SECURITY.md` before exposing an instance. The app does not bundle TLS
termination, an identity provider, or mandatory MFA.

## Native iOS app

<p>
  <a href="https://apps.apple.com/us/app/dj-t/id6836889176">
    <img src="docs/screenshots/app-store-badge.svg" alt="Download on the App Store" height="48">
  </a>
</p>

[DJ-T on the App Store](https://apps.apple.com/us/app/dj-t/id6836889176) is free
and connects to your own DJ-T server. Point it at your server URL and sign in
with an account you created there. The native app is optional; the web player
works in a normal browser.

The public repository contains the server, not the native iOS source. The
existing client API contract is preserved: cookie authentication, stable
client-name session reuse, session tokens, claim/complete idempotency, station
selection, and range-based audio delivery.

The authenticated read-only endpoint `GET /api/validation/ios` returns the
server version, schema version, and compatibility contract for native-client
validation. Native clients that do not send browser `Origin`/`Referer` headers
are not subject to the browser CSRF header requirement.

## Backup, restore, and upgrades

Back up while the container is running:

```sh
docker compose exec dj-t python scripts/djt_backup.py backup \
  --db /data/djt.sqlite3 \
  --out /data/backups/djt.sqlite3
docker compose exec dj-t python scripts/djt_backup.py verify \
  --db /data/backups/djt.sqlite3
```

Also copy the entire `/data` volume for artwork, caches, secrets, and the setup
state. To restore, stop the container first, then use `djt_backup.py restore`
with `--force`; never restore over a live database.

Upgrade procedure:

```sh
docker compose pull
docker compose up -d --no-build
docker compose logs -f dj-t
```

Schema migrations are additive. Back up before every upgrade. Existing chart
evidence, commentary history, and cached audio remain in place; new provider or
chart configuration may create new cache entries.

## Chart data

No Billboard-derived chart dataset is included in the repository or image. This
removes the unresolved chart-data redistribution blocker from the distributable
artifact.

Operators may supply an optional local chart bundle with `DJT_CHART_DATA`; see
`docs/CHART_DATA.md`. Existing installations retain previously imported chart
evidence during upgrades even if the optional bundle is removed. Station
generation continues without chart data, with limited/no-chart behavior rather
than unrelated tracks being presented as verified hits.

## Troubleshooting

**Setup token is missing** — run `docker compose logs dj-t | grep
initial_setup_token`. The token only exists while no enabled administrator
exists. To recover an incomplete setup after deleting the file, restart the
container.

**Container is unhealthy** — check `docker compose logs dj-t`; confirm `/data`
is writable and `/music` exists. The health check calls `/api/health`, which is
public.

**No tracks after setup** — confirm the music mount is not empty and has read
permission for UID `10001` (or your `PUID`). Start a scan from the admin UI or
restart with `DJT_SCAN_ON_START=1`.

**Permission errors on `/data`** — set `PUID`/`PGID` to the owner of the host
directory, or `chown -R 10001:10001` the data directory.

**Can’t sign in after an upgrade** — existing cookie sessions remain valid; the
CSRF cookie is issued on the next authenticated status request. Rate-limited
logins reset when the container restarts. There is no remote account-recovery
flow; keep a backup and use a trusted local recovery procedure if credentials
are lost.

**AI provider tests fail** — verify the endpoint from inside the container,
check the key path, and use **Test connection** in the AI providers screen.
Provider failure does not stop playback.

**Reverse proxy stream issues** — disable proxy buffering for the application
and allow long read timeouts.

## Migration validation

The public image includes `scripts/djt_migration_check.py`, which captures
schema/integrity, record counts, stable identity keys, row fingerprints, and
cache inventory from a copied database. Use it before and after upgrading a
copy; never point it at the live database.

```sh
python scripts/djt_migration_check.py capture --db /data/djt.sqlite3 \
  --data-dir /data --out /data/migration-before.json
python scripts/djt_migration_check.py compare \
  --before /data/migration-before.json --after /data/migration-after.json
```

## Development and tests

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

The runtime image installs only `requirements.txt`. The GitHub Actions workflows
run regression tests and prepare multi-arch container builds; publication to
GHCR requires an explicit authorized workflow run.

## Licensing and provider terms

DJ-T is distributed under **GPL-3.0-or-later**. See `LICENSE`, `NOTICE`,
`THIRD_PARTY_NOTICES.md`, `docs/LICENSING.md`, and
`docs/PRODUCTION_MIGRATION.md`.

The public source and image exclude production data, personal voice assets,
credentials, downloaded lyrics, provider response caches, and chart data.
Optional metadata, lyrics, weather, LLM, TTS, and chart sources are
operator-configured and subject to their own terms. See
`docs/PROVIDER_TERMS.md`.

DJ-T is not affiliated with or endorsed by any chart publisher, music service,
AI provider, or hardware vendor.
