# Production Migration Notes

For the cutover and rollback sequence, see `docs/CUTOVER.md`. For the native
client checklist, see `docs/P5_VALIDATION.md`.

These notes describe how to move an existing DJ-T installation onto the public
baseline **without changing the live installation** until the copy has been
validated. The project maintainer should perform the cutover.

## Before changing anything

1. Stop the old service or quiesce writes.
2. Copy the entire `/data` volume to a separate location.
3. Copy the music mount or use the same read-only mount for validation.
4. Start the new image against the copied database and music library, on a
   different port, with a copied secret set.
5. Keep the old container and image available for rollback.

Never test a migration by pointing the new image at the live database.

## Schema and accounts

The public baseline upgrades the copied database from schema 12 to schema 13.
The upgrade adds a nullable `sessions.user_id` column and an index; it does not
delete or rewrite tracks, stations, queues, history, commentary, users, or
existing auth sessions. Back up first and verify the copied database opens
cleanly before cutover.

Existing administrator accounts bypass the first-run setup screen. The setup
token is only generated when no enabled administrator exists.

## DJ personality, prompt behavior, and frequency

The original station personality/name was not stored as a generic configuration
field in older releases. Set the public baseline values explicitly when
migrating:

```text
DJT_AI_DJ_NAME=<existing DJ name>
DJT_AI_PERSONALITY=<existing personality instructions>
DJT_AI_SPEAKING_STYLE=<existing speaking style and boundaries>
DJT_AI_FREQUENCY=
```

An empty `DJT_AI_FREQUENCY` preserves each session's existing frequency. Set it
to `low`, `normal`, or `high` only when a global override is intentional.

Existing commentary history and audio files remain in place. New text/audio
cache entries may be created because cache identity now includes provider,
model, voice, endpoint, and persona information. Do not delete the old cache or
history rows.

Previously imported chart evidence lives in SQLite and is preserved by the
schema upgrade even though the public image no longer bundles chart data. If a
local chart bundle is still desired, mount it separately and set
`DJT_CHART_DATA`; do not copy the old bundle into the public repository or
image.

## Voice configuration

Legacy environment names are accepted as migration aliases. The safest path is
to keep the old variables during validation and confirm the effective values in
the admin **AI providers** screen.

For a Chatterbox/ComfyUI voice, the legacy values map as follows:

```text
DJT_COMMENTARY_TTS_PRIMARY=chatterbox_reference
DJT_COMMENTARY_TTS_FALLBACK=openai_marin
DJT_COMMENTARY_TTS_URL=<existing ComfyUI base URL>
DJT_COMMENTARY_CHATTERBOX_REFERENCE=<existing reference filename>
DJT_OPENAI_KEY_FILE=<existing protected key file>
DJT_OPENAI_VOICE=<existing realtime voice>
DJT_OPENAI_MODEL=<existing realtime model>
```

`chatterbox_reference` maps to the generic `chatterbox` adapter; `openai_marin` maps to
`openai_realtime`. The reference voice file is provider-side and is not bundled
in the public repository. If the existing reference file is required, keep it
outside Git and provision it to the TTS service.

For an OpenAI-compatible speech service or Kokoro, set:

```text
DJT_TTS_ENABLED=1
DJT_TTS_PROVIDER=openai_speech   # or kokoro
DJT_TTS_BASE_URL=<service base URL>
DJT_TTS_MODEL=<model>
DJT_TTS_VOICE=<voice>
DJT_TTS_KEY_FILE=<protected key file, if required>
```

## Weather

Preserve the existing location and timezone:

```text
DJT_WEATHER_ENABLED=1
DJT_WEATHER_ZIP=<existing ZIP>
DJT_WEATHER_TIMEZONE=<existing IANA timezone>
```

A legacy `DJT_WEATHER_ZIP` also seeds weather as enabled when no explicit
`DJT_WEATHER_ENABLED` is present, but setting both is clearer for migration.
Session-level weather ZIP values already in the database remain.

## Playback sessions after upgrade

New sessions are owned by the authenticated account. Existing pre-ownership
sessions are adopted only when:

- the stable client name identifies the account (for example,
  `DJ-T iOS · user · device · vendor`), or
- the installation had one account at the time of adoption.

Generic web sessions from a multi-account installation may need to be recreated;
the old database rows remain for history and admin inspection. Administrators can
monitor all sessions in **Active Streamers**, but do not receive another user's
stream token.

## Cutover checklist

- [ ] Copied database upgrades to schema 13.
- [ ] Existing administrator can log in.
- [ ] Existing stations, queues, play history, commentary, and lyrics load.
- [ ] Existing voice/provider configuration appears in the admin AI screen.
- [ ] Weather and DJ personality match the old station.
- [ ] A normal web client can play; a native iOS client can reclaim/login.
- [ ] A second account cannot control the first account's playback session.
- [ ] Old image remains available for rollback.
