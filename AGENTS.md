# DJ-T Project Instructions

## Canonical codebase

`/Users/macbookpro/Downloads/DJ-T-Public` is the canonical DJ-T server
codebase. It tracks `mathervius/dj-t` on GitHub.

All future DJ-T development, testing, deployment, and release work must start
from this repository. Do not develop, test, build, deploy, or publish from the
legacy workspace.

## Legacy workspace

`/Users/macbookpro/Downloads/DJ-T-DeepSeek` is a legacy reference workspace
only. It is not a Git repository and is not canonical. Do not edit, test,
build, deploy, publish from, or delete it unless the owner explicitly asks.

## Current release state

- Public stable release: `v1.0.0` on `main`.
- `v1.0.1` is prepared on branch `release/1.0.1` and is on hold pending the
  owner's listening feedback.
- Do not merge `release/1.0.1` to `main`, create a `v1.0.1` tag, publish a GHCR
  image, or create a GitHub release until the owner explicitly approves.
- Production `dj-t-deepseek` currently runs the local `dj-t-public:1.0.1`
  image. Preserve its data, settings, credentials, stations, queues, and
  history. Make no further production changes without an explicit request.

## Working rules

- Keep changes focused and consistent with the existing project conventions.
- Run the public regression suite. Use the real-catalog suite when the change
  touches station selection, catalog metadata, or playback.
- Preserve public-release sanitization: no chart dataset, credentials, private
  data, owner paths, or private voice assets in the public repository/image.
- Keep GPL-3.0-or-later licensing and corresponding-source notices current.
- The native iOS app and Apple review demo are maintained separately. Do not
  modify them unless explicitly requested.
