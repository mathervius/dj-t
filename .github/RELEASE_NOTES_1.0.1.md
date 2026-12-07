# DJ-T 1.0.1

**Your music. Your AI. Your radio.**

Maintenance release for the self-hosted DJ-T server. It fixes artist-based
stations drifting into a two-artist loop during long playback. No iOS app or
Apple review demo changes are included.

<a href="https://apps.apple.com/us/app/dj-t/id6836889176">Download DJ-T on the App Store</a>

The iOS app is free and connects to your own DJ-T server.

## Fixes

- **Artist stations stay varied over time.** A station built from one or more
  artists now keeps its named artists regularly represented without letting them
  take over. The previous behavior could alternate only the seed artists after
  the first queue drained.
- **Single-track queue top-ups respect rotation.** Server queue refills are often
  one track. That case no longer becomes a 100% seed-artist quota.
- **Related artists are more musically compatible.** Broad family membership is
  no longer enough to relate two artists. Specific shared styles such as
  post-grunge, nu metal, thrash metal, alternative metal, and skate punk still
  count.
- **One stray metadata tag no longer creates a relationship.** Enrichment genre
  tags need repeated support before they can affect station relationships.
- **Multi-artist stations keep both neighbourhoods.** One seed's related artists
  no longer crowd the other seed's artists out of the combined pool.
- **Existing stations keep their settings on upgrade.** A similarity-model
  refresh updates related artists without re-parsing and losing saved era,
  genre, artist exclusions, lanes, or custom names.

Genre, era, Work Safe, and explicit-exclusion behavior is unchanged.

## Install or upgrade

The Compose quick start is unchanged. For an existing installation:

```sh
cd dj-t
curl -O https://raw.githubusercontent.com/mathervius/dj-t/main/compose.yaml
# keep your existing MUSIC_DIR / DATA_DIR settings, then:
docker compose pull
docker compose up -d
```

Back up `/data` before upgrading. Schema is unchanged at 13, so the 1.0.1 image
opens an existing 1.0.0 database directly.

## Validation

- Full public regression suite: 235 passed, 5 skipped.
- Real-catalog suite: 5 passed.
- Five-hour replay of the reported station on a production database copy:
  seed share 20.8% after vs 92.9% before, unique artists 31 vs 8.
- Working genre and era stations rechecked without regression.

## Licensing

DJ-T is distributed under **GPL-3.0-or-later**. Complete source and the
Dockerfile for this release are in this repository at tag `v1.0.1`.
`SOURCE_OFFER.md` records the exact base image and runtime dependency versions.
