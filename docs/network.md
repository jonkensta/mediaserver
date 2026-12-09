# Network: Docker networks, VPN, SWAG and Authelia

How traffic reaches the services, and what stands in front of them. The
per-service details (which paths bypass auth and why) are in
[services.md](services.md).

## Docker networks

- **`mediaserver`**: the backend. Every application container except
  `endlessh`, `kimai-db` and `deluge` (below), plus `pihole` from the other
  compose file. It is declared `external`, because two compose projects
  (`/opt/mediaserver` and `/opt/pihole`) share it, so it must exist before
  either starts: `mediaserver.service`'s `ExecStartPre` runs
  `docker network create mediaserver` on every start and ignores the error
  when it already exists, and a fresh host creates it once by hand (see
  the [README](../README.md)).
- **`frontend`**: the internet-facing tier, `swag` and `endlessh`. Managed
  by compose itself.
- **`kimai`**: compose-managed and `internal: true`; only `kimai` and
  `kimai-db` are on it (see [services.md](services.md#kimai)).

`swag` is the only container on both `frontend` and `mediaserver`: it
terminates TLS on `frontend` and proxies through to the backend. `endlessh`
(an SSH tarpit on port 2222) is frontend-only, so a compromise there cannot
reach Deluge's RPC port, the \*arr APIs, or Gluetun's control server.

This limits blast radius but is **not** authentication: any proxy conf
without auth still publishes that admin UI to the internet.

Containers that share a network reach each other by Docker DNS, using the
container name as the host name. Two exceptions: `deluge` has no network of
its own (it lives in gluetun's network namespace, below), so it is reached
as `gluetun`; and `kimai-db` is only on `kimai`, so only `kimai` can
resolve it.

## VPN routing for Deluge

Deluge has `network_mode: "service:gluetun"`: all its traffic goes through
the Gluetun VPN container (PIA OpenVPN). Consequences:

- In `deluge.subdomain.conf`, `upstream_app` is `gluetun`, not `deluge`
  (the repo copy already says so; the stock SWAG sample does not).
- PIA hands out a new forwarded port on every VPN reconnect. Run
  `update-deluge-port` after a reconnect, or Deluge keeps announcing a dead
  port (see [operations.md](operations.md#update-deluge-port)).

## SWAG: TLS and reverse proxy

SWAG (`lscr.io/linuxserver/swag`) terminates TLS for `jstarr.me` with a
wildcard certificate (ZeroSSL, DNS validation through Cloudflare) and
proxies each `<name>.jstarr.me` to its container. Documentation:
<https://docs.linuxserver.io/general/swag/>.

- The proxy confs are tracked in
  `stacks/mediaserver/swag/nginx/proxy-confs/*.conf` and installed to
  `/opt/mediaserver/swag/nginx/proxy-confs/` by `./deploy`, which tests them
  with `nginx -t` inside swag before anything else is installed, rolls them
  back if it fails or cannot run, and reloads nginx afterwards (see [deploy.md](deploy.md)).
  Do not copy the `*.conf.sample` files by hand: write or edit the conf in
  the repo and deploy it.
- `./deploy --diff` reports any `*.conf` in that directory that the repo
  does not have as `extra`, so the repo is the full list.
- Services proxied: austin-calendar (`calendar.`), bazarr, bookportal,
  deluge, foundryvtt, health, healthchecks, heimdall, ibp (the IBP website
  demo), jellyfin, kimai, memos (`notes.`), piano-trainer (`piano.`),
  pihole, prowlarr, radarr,
  radioambulante, scrutiny, sonarr and whisker, plus the Authelia portal
  (`authelia.`).
- A new subdomain also needs a DNS record: `cf-dns add <name>` (see
  [operations.md](operations.md#cf-dns)).
- `kimai.subdomain.conf` is the SWAG sample with `upstream_port` 8001: the
  `kimai/kimai2:apache` image listens on 8001, not 80 as the sample assumes.
- `/opt/mediaserver/swag/nginx/site-confs/default.conf` is not in the repo;
  on a fresh host its domain references are set by hand once (see the
  [README](../README.md)).

## Authelia: forward auth and 2FA

Single container (`authelia`, `authelia/authelia:4.39`), file user backend,
SQLite storage: no database or Redis. It publishes no ports; swag reaches it
over `mediaserver`.

### Files

In the repo, `stacks/mediaserver/authelia/` (host: `/opt/mediaserver/authelia/`,
owned by your user, group `media`, mode 2770; the container runs as
`1012:1012`):

- `configuration.yml`: no secrets, installed as is by `./deploy`.
- `users_database.yml.example`: template for the host-only
  `users_database.yml`, which Authelia rewrites and so is never deployed.
  Placeholders `YOUR_USERNAME`, `YOUR_DISPLAY_NAME`, `YOUR_EMAIL`,
  `YOUR_ARGON2ID_PASSWORD_HASH`. Generate the hash interactively:
  `docker run --rm -it authelia/authelia:4.39 authelia crypto hash generate argon2`.

Host-only secrets (mode 0640, group `media`, never in git):

| File under `/opt/mediaserver/authelia/` | Read through |
|---|---|
| `secrets/jwt_secret` | `AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET_FILE` |
| `secrets/session_secret` | `AUTHELIA_SESSION_SECRET_FILE` |
| `secrets/storage_encryption_key` | `AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE` |
| `smtp_password` | `AUTHELIA_NOTIFIER_SMTP_PASSWORD_FILE` |
| `oidc/hmac_secret` | `AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET_FILE` |
| `oidc/jwks_rsa.key` | template filter in `configuration.yml` |
| `oidc/<client>_client_secret.digest` | template filter in `configuration.yml` |

- Generate a new random secret with
  `docker run --rm authelia/authelia:4.39 authelia crypto rand --length 64`.
- **Never replace `storage_encryption_key`**: it encrypts `db.sqlite3`, and
  losing it makes the database unreadable.
- The SMTP username comes from `FASTMAIL_LOGIN` in `/opt/mediaserver/.env`
  (`AUTHELIA_NOTIFIER_SMTP_USERNAME` in the compose file).
- `smtp_password` is a Fastmail app password (Bitwarden item
  `app.fastmail.com`, hidden field `authelia-app-password`). Healthchecks
  mounts the same file to send its mail.
- `jwks_rsa.key` is an RSA 2048 signing key
  (`authelia crypto pair rsa generate`); a client secret digest is a
  pbkdf2-sha512 digest (`authelia crypto hash generate pbkdf2 --random`).

### Invariants

- `server.address: 'tcp://:9091/authelia'`. The `/authelia` path prefix is
  **required** by SWAG's stock `authelia-server.conf` and
  `authelia-location.conf` snippets. The portal URL is
  `https://authelia.jstarr.me/authelia/` (note the subfolder), served by
  `authelia.subdomain.conf`.
- Policy: `default_policy: deny`; `*.jstarr.me` is `two_factor` (TOTP or
  WebAuthn/passkey) for `group:admins`. Two low-stakes apps allow
  `one_factor` for their own groups: `radioambulante.jstarr.me`
  (`group:radioambulante`) and `calendar.jstarr.me` (`group:calendar`).
- Enrollment and password-reset codes are emailed via Fastmail SMTP from
  `authelia@jstarr.me` to the user's `email` in `users_database.yml`.
  Authelia checks the SMTP login at startup and refuses to start if it
  fails.
- **Radarr, Sonarr and Prowlarr use `AuthenticationMethod` `External`, and
  Bazarr `auth.type: null`**: their own logins are off, so Authelia is
  their only gate. Never drop the Authelia includes from their proxy confs
  or publish their ports. Edit those apps' configs with the container
  stopped (the apps rewrite them on shutdown).
- **Do not protect jellyfin or foundryvtt.** Their native mobile/TV/player
  clients cannot follow a forward-auth redirect and would break. They keep
  their own login.
- Authelia refuses to start on any config error, so a typo fails loudly,
  not silently.

### Protecting a service

In its proxy conf (in the repo), uncomment the two `include` lines:
`authelia-server.conf` in the `server` block and `authelia-location.conf` in
the `location /` block. Then deploy (`./deploy` reloads nginx). Protect the
browser admin UIs: bazarr, deluge, heimdall, kimai, pihole, prowlarr, radarr,
sonarr (and lidarr/navidrome if they are ever enabled). The `/api` location
blocks in the \*arr confs deliberately stay outside Authelia so API-key
clients keep working.

### OIDC provider

`identity_providers.oidc` gives SSO to apps that have their own login
(currently Memos, client `memos`, authorization policy `admins_two_factor`).
Issuer: `https://authelia.jstarr.me/authelia`.

The config reads the OIDC secret files with Authelia's template filter
(`X_AUTHELIA_CONFIG_FILTERS=template` in the compose file). That filter
parses the **whole file, comments included**, so a stray double brace in a
comment breaks startup.

### Validating a config change

`./deploy` validates a changed `configuration.yml` (or compose file) with
`authelia validate-config` in a throwaway container, using the candidate
compose file and the host `.env`, before installing anything. By hand on the
host:

```bash
cd /opt/mediaserver && docker compose run --rm --no-deps authelia \
  authelia validate-config --config /config/configuration.yml
```

Check `docker logs authelia` after a restart.
