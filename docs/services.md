# Services: per-container notes

One section per service in `stacks/mediaserver/docker-compose.yml` (installed
as `/opt/mediaserver/docker-compose.yml`) and `stacks/pihole/docker-compose.yml`
(`/opt/pihole/docker-compose.yml`). Each service keeps its state in
`/opt/mediaserver/<service>/`, which is not in the repo. For networks, SWAG
and Authelia in general see [network.md](network.md); for secrets and
deploying see [deploy.md](deploy.md).

Common to the media stack: containers are started only by
`mediaserver.service` (see [storage.md](storage.md#3-mediaserverservice-the-docker-stack))
and use `restart: on-failure`, **except FoundryVTT, which has no restart
policy**: after a crash it stays down until the stack is next started or
reloaded. Who they run as varies, which matters for who may write their
state directories:

- `media` (1012): the linuxserver images through PUID/PGID (the \*arrs,
  deluge, gluetun, jellyfin, heimdall, endlessh, healthchecks, swag), and
  `user: 1012:1012` for authelia, foundryvtt and cloudflare-ddns;
- `1000:1000` (jstarr): whisker, austin-calendar, piano-trainer, health,
  health-collector, and memos (`MEMOS_UID`/`MEMOS_GID`);
- the image's own user: kimai-db (MySQL's `mysql`), kimai, scrutiny (root,
  for raw disk access), bookportal (nobody), radioambulante, ibp and
  ibp-backend.
"Behind Authelia" means the proxy conf includes the Authelia snippets.

Several apps are built from separate repos and deployed by those repos' own
`deploy/deploy.sh`, not by this repo's `./deploy`: whisker, austin-calendar,
bookportal, radioambulante (content only), piano-trainer and health. The
IBP website demo is built on the host too. This repo's `./deploy` only
installs their compose definition and proxy conf.

## Deluge and Gluetun

- Deluge's traffic goes through Gluetun (PIA OpenVPN) with
  `network_mode: "service:gluetun"`, so its proxy conf points at `gluetun`
  (see [network.md](network.md#vpn-routing-for-deluge)).
- Gluetun's control server is protected by `GLUETUN_API_KEY` (in `.env`,
  inside the `HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE` JSON).
  `update-deluge-port` uses the same key (see
  [operations.md](operations.md#update-deluge-port)).
- Gluetun is pinned to a release, not `latest` (a rolling dev build): the
  2026-11-19 build broke PIA port forwarding, after which gluetun exited 0
  and took Deluge offline for 4 days.
- Deluge uses `mmap`, which is why mergerfs must keep `cache.files=partial`.
- Mounts the pool with a long-form bind and `create_host_path: false`.
- Management scripts: [operations.md](operations.md#deluge-management-scripts).
- Behind Authelia.

## Radarr, Sonarr, Prowlarr, Bazarr

- Radarr and Sonarr use hardlinks (see mergerfs' `epmfs` policy in
  [storage.md](storage.md#2-mergerfsservice-one-pool-at-mntmerged)).
- Radarr, Sonarr and Bazarr mount the pool with long-form binds and
  `create_host_path: false`.
- Radarr, Sonarr and Prowlarr use `AuthenticationMethod` `External` and
  Bazarr `auth.type: null`: **Authelia is their only gate**. Never remove
  the Authelia includes from their proxy confs or publish their ports. Edit
  their configs with the container stopped (they rewrite them on shutdown).
- The `/api` locations in their proxy confs stay outside Authelia so API-key
  clients keep working.

## Jellyfin

- Mounts the pool (long-form bind, `create_host_path: false`).
- **Not** behind Authelia: its native mobile/TV clients cannot follow a
  forward-auth redirect. It keeps its own login.
- See the 2026-10-11 power-loss incident in
  [storage.md](storage.md#only-this-unit-may-start-the-media-containers).

## FoundryVTT

- Requires `/opt/mediaserver/foundryvtt/secrets.json` (the FoundryVTT
  account credentials), passed to the container as the Docker secret
  `foundry_config_json`.
- **Not** behind Authelia, like Jellyfin: its player clients cannot follow a
  forward-auth redirect.

## Heimdall, endlessh, cloudflare-ddns

- Heimdall: the start page (`heimdall.jstarr.me`, behind Authelia), and
  Authelia's default redirect after login.
- endlessh: SSH tarpit on port 2222, on the `frontend` network only.
- cloudflare-ddns (`favonia/cloudflare-ddns`, replacing the archived
  `oznu/cloudflare-ddns`): keeps `jstarr.me` pointed at this host, DNS-only
  (`PROXIED=false`), IPv4 only (`IP6_PROVIDER=none`). Takes a scoped API
  token (`CLOUDFLARE_API_TOKEN` in `.env`: Zone.DNS:Edit + Zone.Zone:Read on
  the zone), not a Global API key. Read-only container, all capabilities
  dropped.

## Pi-hole

- Separate stack: `/opt/pihole`, run by `docker-compose@pihole.service`
  (the template unit `host/etc/systemd/system/docker-compose@.service`). It
  shares the external `mediaserver` network and must keep working with the
  DAS down, so it keeps `restart: unless-stopped` and has no dependency on
  the DAS chain.
- Admin password: `PIHOLE_PASSWORD` in `/opt/pihole/.env`, set as
  `FTLCONF_webserver_api_password`. Pi-hole v6 renamed this from
  `WEBPASSWORD`; on v6 the old variable is ignored and the password is
  randomised into the container log on first start.
- Behind Authelia.

## Kimai

Time tracking (`kimai` + `kimai-db`). `kimai-db` is on the compose-managed
`kimai` network, which is `internal: true`: only the kimai app can reach it
and it has no route out.

- `.env` variables: `KIMAI_DB_PASSWORD` (used twice: `MYSQL_PASSWORD` and
  inside `DATABASE_URL`, so keep it URL-safe or also set
  `KIMAI_DB_PASSWORD_URL`), `KIMAI_DB_ROOT_PASSWORD`, `KIMAI_ADMIN_EMAIL`,
  `KIMAI_ADMIN_PASSWORD`. `ADMINMAIL`/`ADMINPASS` create the superadmin on
  first start only.
- The `kimai/kimai2:apache` image listens on 8001, not 80, so
  `kimai.subdomain.conf` is the SWAG sample with `upstream_port` 8001.
- Behind Authelia.

## Authelia

See [network.md](network.md#authelia-forward-auth-and-2fa).

## Scrutiny

SMART history and disk-health UI at `scrutiny.jstarr.me`, behind Authelia.
Omnibus image (web UI + InfluxDB + collector in one container), run as root
(smartctl needs raw device access). Observability only: smartd stays the
thermal actor (`/etc/smartd.conf`); Scrutiny is the historian and alerter.

- Monitors the same drives as smartd: the `devices:` list in the compose
  file maps each `/dev/disk/by-id` name to a fixed container-side node.
  **Keep this list in sync with `host/etc/smartd.conf`** when drives are
  swapped.
- Needs `SYS_RAWIO` (SATA SMART) and `SYS_ADMIN` (NVMe), and `/run/udev:ro`
  (drive identity by WWN, so sdX shuffles do not corrupt the history).
- Docker resolves the by-id symlinks at container start, so after a DAS
  power cycle the container holds dead device nodes. `mount-das.service`
  restarts scrutiny in `ExecStartPost` to fix that.
- Collector config: `stacks/mediaserver/scrutiny/config/collector.yaml`
  (`./deploy` restarts scrutiny when it changes).
- The collector runs on the container's internal cron (default: hourly).
  Manual run:
  `docker exec scrutiny /opt/scrutiny/bin/scrutiny-collector-metrics run`.

## Healthchecks

Self-hosted Healthchecks (`lscr.io/linuxserver/healthchecks`) at
`healthchecks.jstarr.me`: a dead man's switch for scheduled jobs. A job
pings its check URL on start and with its exit status; Healthchecks emails
when a job fails or misses its cron schedule plus grace. First user: the
ibp-server `data.db` backup (check `ibp-backup`, Mon/Fri 13:00, 2 h grace;
the Pi reads its ping URL from `~/.config/ibp-backup/ping-url`).

- The UI is behind Authelia, and `REMOTE_USER_HEADER=HTTP_REMOTE_EMAIL`
  makes the Authelia login the Healthchecks login (accounts are matched by
  email; `SUPERUSER_EMAIL`, from `HEALTHCHECKS_SUPERUSER_EMAIL` in `.env`,
  is the Authelia user's email, so they map to the admin).
- `/ping/` bypasses Authelia so unattended jobs can report in; the check
  UUID in the URL is the credential. That location blanks `Remote-Email` so
  a client cannot impersonate a user through it.
- Mail goes through Fastmail with Authelia's app password: the compose file
  mounts `/opt/mediaserver/authelia/smtp_password` read-only and the
  container reads it via `FILE__EMAIL_HOST_PASSWORD`; the login is
  `FASTMAIL_LOGIN` in `.env`.
- The superuser password lives in
  `/opt/mediaserver/healthchecks/config/superuser_password` (mode 0600, **no
  trailing newline**: the image pastes it into a Python string literal, so a
  newline breaks init). Only Django `/admin` needs it.
- Like everything in this stack it stops when `mediaserver.service` does, so
  it cannot alert about outages of this host (DAS, power, internet).

## Whisker (Litter-Robot dashboard)

Pet weight and litter box dashboard at `whisker.jstarr.me`, behind Authelia.
Source: the private repo `github.com/jonkensta/whisker`.

- `/opt/mediaserver/whisker/app` is a git clone of it, and the compose
  service builds from that directory (`build:`, no published image). The
  whisker repo's `deploy/deploy.sh` refuses unpushed work, fast-forwards the
  clone to `origin/main`, and runs `docker compose up -d --build whisker`.
  Building straight from the GitHub URL was rejected: the repo is private,
  so every build would need GitHub auth (see the whisker README's
  "Deploying" section). `git -C /opt/mediaserver/whisker/app log -1` shows
  the deployed commit.
- Polls the Whisker cloud every 30 minutes into SQLite at
  `/opt/mediaserver/whisker/data` (mode 0700). Whisker keeps only about a
  week of history, so a container outage longer than that loses readings.
- Runs as `1000:1000` (jstarr), not `media`: the data directory holds
  Whisker login tokens and has nothing to do with the media pool.
- Login tokens (`data/tokens.json`) refresh themselves. The account
  credentials live in Bitwarden, never in this repo.

## Radio Ambulante (Spanish study player)

Static React player for Radio Ambulante episodes (ad-free audio, word-synced
transcript, tap-to-translate) at `radioambulante.jstarr.me`, behind Authelia
(`one_factor` for `group:radioambulante`). Source: a separate private repo
(`~/Source/radioambulante` on the workstation,
github.com/jonkensta/radioambulante-study). Episodes are built there (Whisper
on the workstation GPU), and its `deploy/deploy.sh` rsyncs the build to
`/opt/mediaserver/radioambulante/site` and the nginx config to
`/opt/mediaserver/radioambulante/conf/default.conf`, then reloads nginx.

- Plain `nginx:1.30-alpine`; nothing is built on this host.
- `conf/` is mounted as a directory (not a single file) so a replaced
  `default.conf` is seen by `nginx -s reload`.
- Audio files carry a content hash in their name and are cached privately
  for 30 days; `index.html` and `data/` are `no-cache`.
- The icons and `manifest.webmanifest` **bypass Authelia** in
  `radioambulante.subdomain.conf`: browsers fetch the manifest without
  cookies, so behind auth, home-screen shortcuts get a blank icon.

## Austin Calendar (events calendar with Claude picks)

Austin events calendar at `calendar.jstarr.me`, behind Authelia
(`one_factor` for the read-only `group:calendar` guests; the app gates votes
to jstarr). It replaces the austin-mailer and movie-mailer Cloudflare
Workers. Source: the private repo `github.com/jonkensta/austin-calendar`. It
deploys the same way as whisker: `/opt/mediaserver/austin-calendar/app` is a
git clone, the compose service builds from it, and that repo's
`deploy/deploy.sh` fast-forwards the clone and rebuilds.

- Scrapes the sources every 6 hours into SQLite at
  `/opt/mediaserver/austin-calendar/data` (mode 0700), then has Claude score
  the new events against a taste profile that is tuned by thumbs up/down
  votes in the UI.
- Runs as `1000:1000` (jstarr). Secrets are in
  `/opt/mediaserver/austin-calendar/.env` (mode 0600), passed with
  `env_file`: the Anthropic, OMDb and Fastmail keys, plus `ICS_TOKEN`. None
  of them are in this repo.
- `/cal/<ICS_TOKEN>.ics` (the picks feed) **bypasses Authelia** in
  `calendar.subdomain.conf`, because calendar clients cannot follow a
  forward-auth redirect. The token is the credential, as with Healthchecks'
  `/ping/`. The location regex matches only that path.
- Manual refresh: `docker exec austin-calendar node dist/cli.js`.

## Memos (quick notes, Google Keep replacement)

Memos (`neosmemo/memos`, upstream github.com/usememos/memos) at
`notes.jstarr.me`. Single Go binary, SQLite at `/opt/mediaserver/memos/data`
(`memos_prod.db` plus attachments).

- Pinned to a release tag: read the upstream release notes before bumping,
  since some releases carry schema migrations (back up `memos/data` first).
- REST lives under `/api/...` (`/api/v1` was removed in 26.x); there is a
  built-in MCP server at `/mcp`.
- Runs as `1000:1000` (jstarr) via `MEMOS_UID`/`MEMOS_GID`: the entrypoint
  starts as root, chowns `/var/opt/memos`, then drops privileges.
- `MEMOS_INSTANCE_URL=https://notes.jstarr.me`. Trusted proxies default to
  the private ranges, so SWAG's forwarding headers are honoured.
- **No forward auth.** Authelia is Memos' login instead: OIDC client `memos`
  in `stacks/mediaserver/authelia/configuration.yml` (policy
  `admins_two_factor`), set up in Memos as the identity provider "Authelia"
  with `sub` as the identifier. In Memos settings, registration and password
  login are both disabled, so SSO is the only way to sign in. Phone apps,
  scripts and MCP clients use Memos personal access tokens, so nothing needs
  to bypass a proxy gate.
- **Except sign-in**: Memos exempts admins from "disallow password auth"
  (lockout protection), so `notes.subdomain.conf` puts just the SignIn
  endpoints (`/api/auth/signin`, `/memos.api.AuthService/SignIn`) behind
  Authelia forward auth. The SSO flow already has an Authelia session there;
  a bare password attempt is redirected away.
- An SSO login only signs in to an existing Memos account if that account
  has linked the Authelia identity (Settings, while signed in). With
  registration disabled, an unlinked Authelia user is refused rather than
  given a new account.
- If SSO breaks and you need password login back:
  `sqlite3 /opt/mediaserver/memos/data/memos_prod.db` is the escape hatch
  (stop the container first), or temporarily re-enable it through the API
  with an admin access token.

## Book Portal mock (IBP extension demo)

Public mock of the TDCJ Book Portal shipment pages at `bookportal.jstarr.me`,
used to demo and test the IBP book-portal browser extension.

- **No Authelia on purpose**: it holds only made-up inmates and keeps at
  most 200 shipments in memory (a restart or its "Reset demo" button wipes
  them).
- Source: `mock-portal/` in the private repo
  `github.com/jonkensta/ibp-book-portal-extension`.
  `/opt/mediaserver/bookportal/app` is a git clone, and the compose service
  builds `./bookportal/app/mock-portal` (stdlib Python, read-only container,
  runs as nobody).
- Deploy with that repo's `deploy/deploy.sh`, the same pattern as whisker.
  The clone needs GitHub auth to fetch (agent forwarding, or this host's key
  once Bitwarden is unlocked).

## IBP website demo

Demo of the Inside Books Project website at `ibp.jstarr.me`, behind
Authelia. Not the same thing as the Book Portal mock above.

- `ibp-backend` (built from `./ibp/backend`, image `ibp-backend:local`)
  keeps its SQLite database in `/opt/mediaserver/ibp/data/data.db`.
- `ibp` (built from `./ibp/frontend`) is nginx serving the frontend and
  proxying to the backend, with its config bound from
  `/opt/mediaserver/ibp/nginx.conf`. That file must exist before the stack
  starts: a missing file bind is created as an empty directory.
- `ibp/VERSIONS` on the host records which commits of the IBP repos the
  build contexts hold.
- The backend has no login of its own on this demo: **Authelia is its only
  gate**. Never drop the includes from `ibp.subdomain.conf` or publish its
  ports.

## Piano Trainer (sight-reading practice)

Sight-reading trainer for the Roland piano (Web MIDI via a UM-ONE adapter)
at `piano.jstarr.me`, behind Authelia. Source: a separate repo
(`~/Source/piano-trainer` on pop-os). Its `deploy/deploy.sh` rsyncs the
source to `/opt/mediaserver/piano-trainer/app` (with `--delete`) and runs
`docker compose up -d --build piano-trainer`; nothing is fetched from GitHub
on this host.

- Bun server (`oven/bun:1.4.5-alpine`) serving the built app plus a small
  JSON API (`/api/state`, `/api/results`, `/api/health`). SQLite at
  `/opt/mediaserver/piano-trainer/data/piano.db` holds the skill model,
  settings and every exercise result.
- Runs as `1000:1000` (jstarr).
- Web MIDI only works in a secure context, so it must be reached through
  SWAG over HTTPS, never on a bare port.
- DNS record: `cf-dns add piano`.
- The laptop launcher (in the piano-trainer repo, `deploy/laptop/`) opens it
  with `--autoplay-policy=no-user-gesture-required`, because MIDI input does
  not count as a user gesture and the metronome would otherwise need a
  click.

## Health dashboard

Scale and blood-pressure dashboard at `health.jstarr.me`, admins only via
Authelia. Source: `~/Source/health` on pop-os, copied to
`/opt/mediaserver/health/app` and built there (`health:local`).

- `health` runs as `1000:1000` with its data in
  `/opt/mediaserver/health/data`.
- `health-collector` reuses the `health:local` image (`pull_policy: never`)
  and reads the Renpho scale through the ESP32 bluetooth proxy at
  192.168.1.111 (a static lease on the router), posting to `health:8080`
  directly rather than through SWAG. Its settings are in
  `/opt/mediaserver/health/.env` (`env_file`, host-only).
