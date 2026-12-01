# Third-Party Notices

This file summarizes third-party components used by the public DJ-T server
baseline. It is not a substitute for the complete license texts shipped by the
upstream projects. The project is distributed under GPL-3.0-or-later; see
`LICENSE`, `NOTICE`, and `docs/LICENSING.md`.

## Python runtime dependencies

| Component | Version | License | Home / source |
|---|---:|---|---|
| FastAPI | 0.115.6 | MIT | https://github.com/fastapi/fastapi |
| Starlette | 0.41.3 | BSD-3-Clause | https://github.com/encode/starlette |
| Pydantic | 2.14.3 | MIT | https://github.com/pydantic/pydantic |
| pydantic-core | 2.50.4 | MIT | https://github.com/pydantic/pydantic-core |
| annotated-types | 0.8.0 | MIT | https://github.com/annotated-types/annotated-types |
| typing-inspection | 0.4.5 | MIT | https://github.com/pydantic/typing-inspection |
| Uvicorn | 0.34.0 | BSD-3-Clause | https://github.com/encode/uvicorn |
| AnyIO | 4.16.0 | MIT | https://github.com/agronholm/anyio |
| h11 | 0.16.0 | MIT | https://github.com/python-hyper/h11 |
| Click | 8.5.1 | BSD-3-Clause | https://github.com/pallets/click |
| idna | 3.20 | BSD-3-Clause | https://github.com/kjd/idna |
| certifi | 2026.10.23 | MPL-2.0 | https://github.com/certifi/python-certifi |
| websockets | 17.4 | BSD-3-Clause | https://github.com/python-websockets/websockets |
| uvloop | 0.23.0 | MIT | https://github.com/MagicStack/uvloop |
| httptools | 0.9.0 | MIT | https://github.com/MagicStack/httptools |
| watchfiles | 1.3.0 | MIT | https://github.com/samuelcolvin/watchfiles |
| python-dotenv | 1.2.4 | BSD-3-Clause | https://github.com/theskumar/python-dotenv |
| PyYAML | 6.0.3 | MIT | https://github.com/yaml/pyyaml |
| **Mutagen** | 1.47.0 | **GPL-2.0-or-later** | https://github.com/quodlibet/mutagen |

## Development-only dependencies

These are not installed in the runtime image:

| Component | Version | License |
|---|---:|---|
| pytest | 8.3.4 | MIT |
| httpx | 0.28.1 | BSD-3-Clause |
| httpcore | 1.0.9 | BSD-3-Clause |

## System components

- **Python 3.12 slim Debian bookworm** — Python Software Foundation license and
  Debian-packaged components/licenses.
- **FFmpeg / ffprobe** — Debian bookworm package. The Debian package copyright
  states that most of FFmpeg is LGPL-2.1-or-later, some optional parts are
  GPL-2.0-or-later, and the default Debian binaries are effectively GPL-2.0+;
  some documentation/LGPL/Apache combinations are GPL-3.0+. The image does not
  enable non-free FFmpeg libraries. Redistributors must preserve the Debian
  package notices and provide corresponding source as required by GPL/LGPL.

## Bundled chart-derived data

`app/data/billboard_music_charts.json.gz` is a compact derived chart index. Its
provenance and source commits are documented in
`app/data/CHART_SOURCES.md`. Sources include:

- `rwd-billboard-data` (MIT)
- `chartscraper` (GPL-3.0)
- `billboard-charts` parser (MIT)

The derived bundle is distributed under GPL-3.0-or-later with the project, with
the source links/commits retained in `CHART_SOURCES.md`. The chart data remains
subject to any underlying chart publisher terms; see `docs/LICENSING.md`.

## Optional external services and data

DJ-T does not bundle credentials, downloaded lyrics, production enrichment data,
music files, artist images, voice models, or provider model weights.

Optional integrations include MusicBrainz, LRCLIB, lyrics.ovh, National Weather
Service, Zippopotam, OpenAI-compatible LLM/TTS endpoints, OpenAI Realtime,
ComfyUI/Chatterbox, and other user-configured HTTP services. Their use is subject
to their own terms and the operator's configuration. See
`docs/PROVIDER_TERMS.md`.

## Excluded personal assets

The private research tree, audition recordings, voice references, App Store
screenshots, Apple signing/build artifacts, production databases, backups,
caches, credentials, and operational deployment records are not part of this
distribution.
