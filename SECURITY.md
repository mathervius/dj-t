# Security

DJ-T is a self-hosted hobby project. It is not designed as a hardened
multi-tenant hosting platform.

## Deployment

- Do not expose the container port directly to the internet.
- Put DJ-T behind a trusted HTTPS reverse proxy.
- Keep the admin UI and account creation on a trusted network.
- Complete first-run administrator creation before exposing the service.
- Back up `/data` and verify the SQLite database before upgrades.
- Use a dedicated non-root user and restrict `/data` permissions.
- Never commit `.env`, keys, databases, backups, or downloaded provider data.

## Known baseline limitations

Implemented safeguards:

- first-run setup uses a random one-time token in `/data/setup-token` and the
  container log; the token is removed after the first administrator exists;
- login and first-run setup attempts are rate limited in-process;
- browser requests with `Origin`/`Referer` require a matching CSRF cookie and
  `X-CSRF-Token` header for state-changing API calls;
- playback sessions have a `user_id`; cross-account access is rejected and
  stream tokens are only returned to their owner (administrators can monitor
  sessions but do not receive another user's stream token);
- stations remain intentionally shared; administrators retain Active Streamers
  and management access.

Remaining limitations:

- rate-limit state is in memory and resets on container restart;
- legacy pre-ownership sessions are adopted only when their stable client name
  matches the account or the installation had one account at upgrade time;
- the `/stream/{token}` route is a bearer capability and sits outside the API
  cookie middleware;
- no built-in TLS termination or external identity provider;
- no chart data is distributed; optional `DJT_CHART_DATA` bundles are the
  operator's responsibility.

Use a reverse proxy with request limits, TLS, and access controls appropriate to
your deployment. Do not expose an instance publicly until you have reviewed the
configuration and accepted the remaining limitations.

## Reporting

Do not include secrets, production databases, or private infrastructure details
in reports. Until a public security contact is established, open a private
report with the repository maintainer rather than a public issue.
