# Production Cutover and Rollback Template

This is a generic procedure, intentionally free of owner hostnames and paths.
Fill in the angle-bracket values in a private operational runbook. Do not
publish credentials, tokens, production paths, or database dumps.

## Preconditions

- P5A migration rehearsal passed on a consistent copy with no unexplained loss.
- The owner has approved the release image and configuration mapping.
- A copy of the current production image is retained by immutable tag/digest.
- The entire production data directory and secret/credential location are
  identified and backed up.
- The music source remains read-only and is never written by DJ-T.
- The public server has not been started against the live data path.

## Preserve rollback material

Before cutover, record and retain without modification:

```text
<OLD_IMAGE_REPOSITORY>:<OLD_TAG>  (and registry digest if available)
<OLD_CONTAINER_NAME>
<OLD_DATA_DIR>
<OLD_SECRETS_DIR>
<OLD_MUSIC_DIR>
```

Do not prune the old image or delete the old data directory after cutover.

## Final consistent backup

1. Stop the old application cleanly.
2. Confirm no old process is writing the database.
3. Copy the complete persistent application directory, including SQLite,
   artwork, commentary and transcode caches, chart evidence, settings,
   credentials, and generated audio.
4. Create a SQLite backup from the stopped database and verify
   `PRAGMA integrity_check` returns `ok`.
5. Record a pre-cutover capture with the migration checker:

```sh
python scripts/djt_migration_check.py capture \
  --db <LIVE_DATA_COPY>/djt.sqlite3 \
  --data-dir <LIVE_DATA_COPY> \
  --out <PRIVATE_VALIDATION_DIR>/pre-cutover.json
```

The backup is the rollback authority. Do not start the old image against a
database already migrated to schema 13.

## Configuration mapping

Map the old environment and persona explicitly:

- LLM endpoint/model/key file
- TTS primary/fallback/endpoint/reference/key file
- DJ display/persona settings
- commentary frequency default or per-session preservation
- weather enablement, ZIP, and timezone
- music/data directories
- PUID/PGID and volume ownership

Never place credentials in Compose, Git, or documentation. Keep key files in
the protected data/secrets location.

## Cutover

1. Stop the old container cleanly.
2. Take the final consistent backup and full data copy.
3. Start the public container on the staged data copy, initially on an isolated
   port and without public WAN exposure.
4. Verify health, schema 13, admin access, stations, queue/history, enrichment,
   lyrics, safety/manual overrides, chart evidence, commentary history/audio,
   and provider/weather configuration.
5. Verify a short playback smoke test and native-client login.
6. Only then route clients to the new instance.
7. Keep the old container stopped and its image/data untouched. Never allow both
   containers to write the same data directory.

## Rollback

Schema 13 is a one-way migration. The old image cannot safely open the migrated
database. If rollback is required:

1. Stop the public container cleanly.
2. Preserve its entire data directory and logs under a separate path for audit
   and reconciliation. Do not overwrite it.
3. Restore the pre-cutover SQLite backup and full data copy to a separate
   rollback data path.
4. Start the retained old image/container against that restored copy.
5. Verify integrity, users, stations, queues, history, enrichment, lyrics,
   safety, commentary, and providers.
6. Reconcile post-cutover writes made in the public instance manually:
   - users/passwords, station edits, settings, and queue/history records can be
     exported from the preserved public database or re-entered;
   - do not copy a schema-13 database into the old image;
   - no automatic two-way merge is provided, so keep the cutover window short
     and record writes made during it.

If rollback is needed, preserve both datasets. Never discard the newer instance
until the owner has reviewed and reconciled post-cutover changes.

## Permissions and secrets

- Data directories must be writable by the container UID/GID or by configured
  PUID/PGID.
- Music must be read-only.
- Secret files should remain mode `600` under a protected directory.
- Verify ownership before starting; the container will not create missing host
  paths with owner-specific permissions.

## Post-cutover checks

- `/api/health` healthy and schema 13.
- `scripts/djt_migration_check.py compare` reports no missing stable keys and
  no unexplained fingerprint changes.
- Setup is bypassed because an enabled administrator exists.
- Providers and weather use the intended environment/admin values.
- Native iOS clients can log in and reach `/api/validation/ios`.
