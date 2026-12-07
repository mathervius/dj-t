# Public Source Inventory

This is the distributable baseline for the DJ-T public server project. The
native iOS client is intentionally maintained separately for now.

## Included

| Path | Purpose | Distribution note |
|---|---|---|
| `app/` | FastAPI server, static PWA, database schema, scanner, playback, enrichment, AI provider adapters | GPL-3.0-or-later |
| `app/data/CHART_SOURCES.md` | Optional chart-data source/provenance notes | Retained; no dataset |
| `scripts/djt_backup.py` | SQLite backup/verify/restore helper | Included |
| `scripts/djt_migration_check.py` | Migration count/stable-identity/integrity comparison helper | Included |
| `scripts/m4_validate.py` | Development catalog validation helper | Included for contributors |
| `tests/` | Automated regression tests and synthetic fixtures | Included; no production data |
| `Dockerfile` | Single-container build | Included |
| `compose.yaml` | Generic release Compose deployment | Included |
| `compose.build.yaml` | Source-checkout build override | Included for contributors |
| `.env.example` | Generic configuration template | Included |
| `requirements.txt` | Runtime dependencies | Included |
| `requirements-dev.txt` | Test/development dependencies | Included for contributors |
| `pyproject.toml` | Project metadata and dependency groups | Included |
| `LICENSE`, `NOTICE`, `THIRD_PARTY_NOTICES.md`, `SOURCE_OFFER.md` | Project, dependency, and corresponding-source notices | Included |
| `README.md`, `SECURITY.md`, `docs/` | Public documentation, including setup, AI provider, chart data, cutover, native validation, security, and licensing guidance | Included |
| `docs/screenshots/` | Desktop/mobile screenshots from synthetic test data | Included |
| `.github/workflows/` | Regression, multi-arch build, and authorized-publication workflow definitions | Included; workflows are not publication authorization |
| `.github/REPOSITORY_DESCRIPTION.md` | GitHub description/topics copy | Included |
| `.github/RELEASE_NOTES_1.0.0.md` | Initial public release notes | Included |
| `.github/RELEASE_NOTES_1.0.1.md` | 1.0.1 maintenance release notes | Included |

## Excluded

| Path/pattern | Reason |
|---|---|
| `.research/` | Private research/prototype code and data |
| `auditions/` | Personal voice recordings, references, and validation artifacts |
| `AppStore/` | App Review/demo materials and hostnames |
| `ios/` | Native client is maintained separately for now |
| `ios/build/` | Archives, IPAs, signing/provisioning, App Review notes |
| `.openchamber/` | Local tool screenshots and session artifacts |
| `compose.demo.yaml` | Private demo deployment |
| `M*.md`, `STATUS.md`, `ARCHITECTURE.md`, operational records | Private/owner-specific operational history; public docs are rewritten separately |
| `*.sqlite3`, `*.db`, backups, WAL/SHM files | Production/user data |
| `.env`, `.env.*`, secrets, keys, credentials | Private configuration |
| `data/`, `music/`, `backups/`, caches, logs | Runtime/user data |
| `.venv/`, `__pycache__/`, `.pytest_cache/`, editor/tool state | Build/runtime artifacts |
| `*.wav`, private reference voices, audition audio | Personal voice assets |
| `app/data/billboard_music_charts.json.gz` | Disputed derived chart bundle; excluded from repository, image, and public history |
| Any production enrichment, lyrics, or downloaded provider caches | User/provider data and licensing risk |

## Source provenance

- Application code and static assets are original DJ-T project code except for
  documented third-party components in `THIRD_PARTY_NOTICES.md`.
- No chart dataset is included; operators may supply an optional local bundle
  through `DJT_CHART_DATA` and are responsible for its rights.
- `app/static/silence.mp3` is generated utility audio, not a music asset.
- No production database, personal library, account data, or private voice
  sample is included.

## Publication guardrails

- Fresh Git history only; do not import private operational history.
- Run secret scanning before every push.
- Keep credentials and App Review information outside the repository.
- Do not add private voice assets, screenshots, or production dumps.
- Re-run `git status --ignored` and archive/context inspection before publishing.
