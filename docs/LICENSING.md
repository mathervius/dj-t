# Licensing Review

## Project license

DJ-T is distributed as **GPL-3.0-or-later**. See `LICENSE` and `NOTICE`.

This is a deliberate choice to keep the public server and its Docker image
compatible with the GPL-licensed components in the current stack. It is not a
legal opinion; the owner should have the final distribution reviewed before the
first public release.

## Verified compatibility

- **Mutagen 1.47.0 — GPL-2.0-or-later.** The “or later” option permits use under
  GPLv3. Mutagen is imported by the scanner and lyrics code and is part of the
  runtime image.
- **FFmpeg Debian package — GPL-2.0+ default binaries.** Debian’s copyright file
  states that most FFmpeg is LGPL-2.1-or-later, some optional parts are
  GPL-2.0-or-later, and the default Debian packages are effectively GPL-2.0+.
  GPLv2+ can be used under GPLv3. The image does not enable non-free external
  FFmpeg libraries.
- **chartscraper-derived chart data — GPL-3.0.** Compatible with the project
  license. Source links, pinned commits, and provenance are retained in
  `app/data/CHART_SOURCES.md`.
- **rwd-billboard-data and billboard-charts parser — MIT.** Compatible; notices
  retained.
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
3. The chart-data source references and pinned commits documented in
   `app/data/CHART_SOURCES.md`.
4. `LICENSE`, `NOTICE`, and `THIRD_PARTY_NOTICES.md` inside the image and in the
   source repository.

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

## Chart data caveat

The code-level provenance is compatible with GPLv3, but the underlying chart
facts may be subject to chart-publisher terms independent of the source
repository's software license. The current bundle is retained for the baseline;
before a public image is published, the owner should either:

- keep the bundle with the documented source/notice obligations and obtain any
  required publisher permission, or
- move chart data to an optional, separately licensed data pack.

Do not describe the chart bundle as legal advice or as a blanket permission to
redistribute Billboard content.

## Optional provider data

Optional metadata and TTS/LLM integrations are operator-configured. The public
distribution does not include provider credentials, downloaded lyrics, provider
responses, production enrichment, or model weights. See
`docs/PROVIDER_TERMS.md`.
