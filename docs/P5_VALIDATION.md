# P5 Native iOS Validation Checklist

Use the isolated public instance prepared for the owner. Do not perform this
against production. Do not mark physical-device validation complete until the
owner has actually done it.

## Owner access

- Open the isolated test URL on the LAN.
- Retrieve the one-time token from the container log:
  `docker logs <ISOLATED_CONTAINER> | grep initial_setup_token`
- Complete setup in the browser, create the administrator, and index only the
  small test library.
- Configure optional providers through **AI providers** if desired. AI is not
  required for playback.

## Automated server check

After login, the released iOS client can call the authenticated read-only
endpoint:

```text
GET /api/validation/ios
```

Expected: `ok: true`, matching server/schema versions, authenticated user, and
`claim_idempotent`, `complete_idempotent`, `stable_name_reuse`, and
`stream_token_bearer` set to true. This endpoint does not grant additional data
access and does not bypass session ownership.

## Manual checklist

Record pass/fail and the device/iOS build for each item:

- [ ] Login with a listener/admin account.
- [ ] Create or select a station.
- [ ] Start playback.
- [ ] Pause and resume.
- [ ] Skip forward.
- [ ] Automatic track transition at end of track.
- [ ] Background playback when leaving the app.
- [ ] Locked-screen playback and controls.
- [ ] Locked-screen now-playing metadata.
- [ ] Network interruption and recovery without duplicate advance.
- [ ] Reconnect with the same stable client name and recover the session.
- [ ] Station selection/shared-station behavior.
- [ ] Unauthorized user cannot control another account's playback session.
- [ ] Administrator can monitor Active Streamers without receiving another
      user's stream token.
- [ ] Playback continues when configured commentary/TTS is unavailable.

## Notes

- Existing pre-ownership sessions named
  `DJ-T iOS · <username> · <device> · <vendor>` can be adopted when the same
  user signs in.
- Sessions with no username in the stable name are administrator-only until the
  client creates a new session.
- The web and iOS clients use the same API contract; native app source is not
  modified or rebuilt for this validation.
