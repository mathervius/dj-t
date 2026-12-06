# Licensing Review

## Project license

DJ-T is distributed as **GPL-3.0-or-later**. See `LICENSE` and `NOTICE`.

This is a deliberate choice to keep the public server and its Docker image
compatible with the GPL-licensed components in the current stack. It is not a
legal opinion; the owner should have the final distribution reviewed before the
first public release.

## Verified compatibility

- **Base image pinned:** `python:3.12-slim-bookworm` at digest
  `sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df`
  (Python 3.12.16, Debian bookworm, libc6 2.36-9+deb12u14).
- **Mutagen 1.47.0 — GPL-2.0-or-later.** The “or later” option permits use under
  GPLv3. Mutagen is imported by the scanner and lyrics code and is part of the
  runtime image.
- **FFmpeg Debian package 7:5.1.9-0+deb12u1 — GPL-2.0+ default binaries.** Debian’s copyright file
  states that most FFmpeg is LGPL-2.1-or-later, some optional parts are
  GPL-2.0-or-later, and the default Debian packages are effectively GPL-2.0+.
  GPLv2+ can be used under GPLv3. The image does not enable non-free external
  FFmpeg libraries.
- **Chart data — not distributed.** The public repository, image, and Git
  history exclude the Billboard-derived bundle. Source/provenance notes remain
  in `app/data/CHART_SOURCES.md`; operators may supply optional local data
  under their own rights. See `docs/CHART_DATA.md`.
- **FastAPI, Starlette, Pydantic, Uvicorn, AnyIO, h11, Click, idna, certifi,
  websockets, uvloop, httptools, watchfiles, python-dotenv, PyYAML** — MIT, BSD,
  PSF/MPL-compatible licenses. See `THIRD_PARTY_NOTICES.md`.
- **pytest, httpx/httpcore** — development-only MIT/BSD dependencies. They are
  not installed in the runtime image.

## Corresponding-source obligations

GPLv3 distribution of the Docker image requires corresponding source for the
GPL-covered binaries. The release process must provide:

1. The complete DJ-T source and Dockerfile used to build the published image,
   at the same version/tag.
2. The Debian source package references (or a written offer) for FFmpeg and
   other GPL/LGPL-covered Debian packages in the image.
3. `LICENSE`, `NOTICE`, and `THIRD_PARTY_NOTICES.md` inside the image and in the
   source repository.
4. `SOURCE_OFFER.md` inside the image and repository records the source
   locations for DJ-T, Debian/base-image components, FFmpeg, and Mutagen.
5. If an operator supplies optional chart data outside the public image, that
   data is not part of the distributed corresponding source.

The public repository is not yet published. No image may be pushed until this
source/notice process is part of the release workflow.

## Assets that cannot be redistributed here

The following are excluded from the public server repository and image:

- owner-recorded voice references and audition audio
- private `.research/` material
- production databases, backups, caches, enrichment, lyrics, and play history
- App Store / App Review screenshots and notes
- Apple signing, provisioning, archive, and IPA artifacts
- production deployment records and owner infrastructure paths
- downloaded lyrics and metadata-provider response caches

The public source contains no personal voice assets, credentials, production
data, or infrastructure details.

## Chart data status

The disputed Billboard-derived dataset has been removed from the public
repository, container image, and public Git history. DJ-T supports optional
operator-supplied local chart bundles through `DJT_CHART_DATA`; those bundles
are not redistributed by the project and remain the operator's responsibility.

The importer preserves existing SQLite chart evidence during upgrades even when
no bundle is present. See `docs/CHART_DATA.md`. Do not treat source provenance as a blanket permission to redistribute Billboard content.

## Optional provider data

Optional metadata and TTS/LLM integrations are operator-configured. The public
distribution does not include provider credentials, downloaded lyrics, provider
responses, production enrichment, or model weights. See
`docs/PROVIDER_TERMS.md`.
