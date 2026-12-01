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

The following are documented for the next milestone rather than silently
considered complete:

- first-admin bootstrap does not yet have a one-time setup token;
- login/bootstrap rate limiting is not built in;
- CSRF protection is not explicit beyond cookie SameSite behavior;
- authenticated users currently share station/session visibility in the
  household model, and session payloads include legacy stream tokens;
- the legacy `/stream/{token}` route sits outside the `/api` auth middleware;
- no built-in TLS termination.

Use a reverse proxy with request limits, TLS, and access controls appropriate to
your deployment. Do not expose the current baseline publicly until the setup and
session-ownership hardening milestone is complete.

## Reporting

Do not include secrets, production databases, or private infrastructure details
in reports. Until a public security contact is established, open a private
report with the repository maintainer rather than a public issue.
