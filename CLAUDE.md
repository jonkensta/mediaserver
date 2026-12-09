# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository Overview

This repository contains configuration files and utilities for managing a Docker-based media server on Arch Linux. The setup uses systemd services to manage a DAS (Direct Attached Storage) system with automatic power cycling via USB relay, mergerfs for unified storage, and Docker Compose for running media services.

## Architecture

### Storage Layer (3-tier dependency chain)

1. **DAS Management** (`mount-das.service`)
   - Controls power to the DAS via USB relay at `/dev/ttyUSB0`
   - Uses `host/usr/local/bin/relay` Python script to send serial commands to power relay
   - Uses `host/usr/local/bin/await-block-devices` to wait for all 4 drives (by UUID) to appear
   - Mounts 4 data drives to `/mnt/00`-`/mnt/02` and `/mnt/05` (`/mnt/06` is
     retired: the two failed 4TB HGSTs are gone and a 12TB WD took slot 05;
     `/mnt/07`, `/mnt/04` and `/mnt/03`, 4TB 7200 rpm drives, were drained
     and pulled 2026-10-13, 2026-10-19 and 2026-10-23)
   - The DAS power supply is suspect: cold starts often need several relay
     attempts (drives drop ~3s after power-on, at spin-up) before all drives
     appear. Seen 2026-10-11 (4 tries) and 2026-10-13 (3 tries).
   - Auto-retries on failure by power cycling the DAS (60s restart, 5 attempts in 30min)

2. **Filesystem Unification** (`mergerfs.service`)
   - Depends on `mount-das.service`
   - Merges the 4 branches (`/mnt/00`-`/mnt/02`, `/mnt/05`) into `/mnt/merged`
   - Uses `cache.files=partial` (critical for deluge's mmap usage)
   - Category create policy: `epmfs` (existing path, most free space). Use
     `mspmfs` (falls back to the nearest existing parent) while a branch is
     NC (no-create) for `drain-branch`
   - `ExecStartPost` waits for `/mnt/merged` to actually be a mountpoint before
     dependants start

3. **Docker Services** (`mediaserver.service`)
   - `BindsTo=mergerfs.service`, so the stack stops if the pool disappears
     rather than writing into an empty `/mnt/merged` on the root filesystem
   - Runs from `/opt/mediaserver/docker-compose.yml`
   - All services use PUID/PGID=1012 (`media` user)
   - **This unit is the only thing that starts the media containers.** They
     use `restart: on-failure`, never `unless-stopped`/`always`: dockerd
     restores those at daemon start regardless of whether mergerfs is up,
     which is how a failed DAS mount ends with Deluge writing into the root
     filesystem. `on-failure` still restarts a crashed container while dockerd
     runs, but does not resurrect it at boot — **after a clean shutdown
     only**. After a hard power loss dockerd still has them recorded as
     running, treats them as failed, and `on-failure` restarts them at boot
     (seen 2026-10-11: Jellyfin came up on the empty mountpoint 12 minutes
     before the DAS mounted, and kept serving it).
   - The real guard: the five containers that mount the pool (deluge
     radarr sonarr bazarr jellyfin) use long-form binds with
     `create_host_path: false`, and the root filesystem has **no**
     subdirectories under `/mnt/merged`. With the pool absent, `/mnt/merged/TV`
     etc. do not exist, so dockerd's start fails with "bind source path does
     not exist" instead of mounting an empty directory. Never `mkdir` under an
     unmounted `/mnt/merged`, and new pool mounts must use the same syntax.

4. **Thermal protection** (`host/etc/smartd.conf` + `host/usr/local/bin/das-thermal-shutdown`)
   - smartd polls every DAS drive over SMART every 5 minutes (`host/etc/conf.d/smartd`)
   - At 60°C it runs `das-thermal-shutdown`, which stops `mount-das.service`:
     dependents stop first, branches unmount, and the relay opens — physically
     cutting DAS power. Recovery is manual (find the cause, then
     `systemctl start mediaserver.service`).
   - Drives are listed by `/dev/disk/by-id`; `-d removable` tolerates the DAS
     being off. `mount-das.service` reloads smartd after a successful start so
     drives absent at smartd startup get registered.
   - The root NVMe is monitored too (70/80°C, syslog only) and is listed
     before the `DEFAULT` line so it can never trigger a DAS shutdown.
   - The script ignores every smartd warning type except `Temperature`
     (other failures are logged, not acted on).

5. **UPS / power loss** (NUT, `host/etc/nut/` + `host/usr/local/bin/ups-sched-cmd`)
   - CyberPower CP850PFCLCDa on USB, NUT `standalone` (`nut.target`).
   - Shutdown after 5 minutes on battery (`upssched` timer, cancelled when
     mains returns), or earlier if charge < 50% / runtime < 10 min
     (`ignorelb` + overrides in `ups.conf`). Either way it goes through
     `upsmon` FSD → `shutdown -h`, which stops the DAS chain cleanly.
   - Killpower: `POWERDOWNFLAG` makes the stock `nutshutdown` hook cut the
     UPS outlets 60s after halt and restore them 120s after mains returns.
     BIOS "AC power lost policy" is `Power on`, so the outlets returning
     boots the machine. `POWEROFF_WAIT=5m` (nut.conf) reboots instead if mains
     came back mid-shutdown and the UPS never cut power.
   - `upsmon.conf` holds the upsd password, so it is not in the repo; the
     additions are `NOTIFYCMD /usr/bin/upssched` and `NOTIFYFLAG
     ONBATT|ONLINE SYSLOG+WALL+EXEC` (`POWERDOWNFLAG /etc/killpower` was
     already set).
   - Full test (power-cycles everything): `sudo upsmon -c fsd`.

6. **Docker daemon stays independent of the DAS.** `docker.service` has no
   ordering or dependency on `mergerfs.service` (there used to be an
   `After=`/`Wants=` drop-in; it was removed because `After=` is satisfied by
   a *failed* mergerfs job too, so it never actually protected anything).
   pihole runs from `docker-compose@pihole.service` (`/opt/pihole`, template
   unit outside this repo) and must keep working with the DAS down.
   - `mount-das.service`'s `docker restart scrutiny` is guarded with
     `systemctl is-active docker.service`. At boot the docker CLI would
     otherwise socket-activate dockerd, and any ordering of docker after the
     DAS chain turns that into a deadlock until `TimeoutStartSec`.

### Network Architecture

- **VPN Routing**: Deluge traffic routes through Gluetun VPN container using `network_mode: "service:gluetun"`
  - This affects reverse proxy setup: deluge's nginx config must set `upstream_app` to `gluetun` instead of `deluge`
- **Reverse Proxy**: SWAG handles SSL termination and reverse proxying for 18 services (austin-calendar, bazarr, bookportal, deluge, foundryvtt, healthchecks, heimdall, jellyfin, kimai, memos, piano-trainer, pihole, prowlarr, radarr, radioambulante, scrutiny, sonarr, whisker), plus the Authelia portal
- **Forward Auth**: Authelia sits in front of the browser-facing admin UIs via SWAG's `auth_request` snippets (see the Authelia section below). Jellyfin and FoundryVTT keep their native auth only.
- **Two networks**: `frontend` (compose-managed) holds the internet-facing tier — swag and endlessh. `mediaserver` (external, shared with the pihole compose file) holds everything else. `swag` is the only container on both, bridging TLS termination to the backend. `endlessh` is frontend-only, so a compromise there cannot reach Deluge RPC, the \*arr APIs, or Gluetun's control server. This limits blast radius but is not auth: a proxy-conf without auth still exposes an admin UI.
- **Service Communication**: Non-host-mode containers communicate via Docker DNS using container names

### Utility Scripts

Located in `host/usr/local/bin/` and deployed to `/usr/local/bin/`:

- `relay` - Python script using pyserial to control USB relay (commands: open, close, test)
- `await-block-devices` - Python script using pyudev to wait for block devices by UUID (monotonic deadline, one udev enumeration per poll)
- `cf-dns` - Manages DNS records in the Cloudflare zone (`list`, `add <name>
  [target]`). `add` creates a DNS-only CNAME to `home.jstarr.me` by default —
  run it whenever a new SWAG subdomain needs a record. Refuses to overwrite an
  existing record. Reads the scoped API token from `$CLOUDFLARE_API_TOKEN`,
  the Bitwarden item `dash.cloudflare.com` (hidden field `dns-edit-token`,
  only when the vault is already unlocked - never prompts),
  `/etc/mediaserver/cloudflare-api-token`, or `CLOUDFLARE_API_TOKEN` in
  `/opt/mediaserver/.env`; the token never appears on a command
  line.
- `update-deluge-port` - Reads the forwarded port from Gluetun and sets it as Deluge's listen port. Reads the Gluetun API key from `$GLUETUN_API_KEY` or `/etc/mediaserver/gluetun-api-key` (mode 0600) and pipes it in over stdin; the Deluge password is read inside the container from `/config/auth`. Neither ever appears on the host command line. Nothing schedules this - run it after a VPN reconnect (PIA changes the forwarded port each time).

#### Deluge management scripts (run inside the container via `docker exec`)

These scripts connect to the Deluge daemon over RPC. They use `/config/venv/bin/python3` (a venv inside the deluge container's config volume with `deluge-client` installed). All read daemon credentials automatically from `/config/auth`.

- `deluge-list-torrents` - Lists all torrents as TSV: `hash`, `name`, `size`, `label`, `tracker`, `tracker_status`
- `deluge-remove-torrent` - Removes torrents and their data; reads hashes from stdin (one per line)
- `deluge-update-tracker` - Forces a tracker re-announce; reads hashes from stdin (one per line)

```bash
# Copy scripts into the container after modifying
docker cp containers/deluge/usr/local/bin/deluge-list-torrents deluge:/usr/local/bin/deluge-list-torrents
docker cp containers/deluge/usr/local/bin/deluge-remove-torrent deluge:/usr/local/bin/deluge-remove-torrent
docker cp containers/deluge/usr/local/bin/deluge-update-tracker deluge:/usr/local/bin/deluge-update-tracker

# List all torrents
docker exec deluge deluge-list-torrents

# Filter on a COLUMN, never the whole line. `grep "not registered"` also matches
# a release *named* "Not.Registered.2024" - which then gets its data deleted.
# Columns: 1=hash 2=name 3=size 4=label 5=tracker 6=tracker_status

# Preview first - removal is irreversible
docker exec deluge deluge-list-torrents | awk -F'\t' '$6 ~ /not registered/' | cut -f1 \
  | docker exec -i deluge deluge-remove-torrent --dry-run

# Remove unregistered torrents (--yes required: stdin is the hash list, so
# there is no terminal left to prompt on)
docker exec deluge deluge-list-torrents | awk -F'\t' '$6 ~ /not registered/' | cut -f1 \
  | docker exec -i deluge deluge-remove-torrent --yes

# Re-announce unreachable torrents
docker exec deluge deluge-list-torrents | awk -F'\t' '$6 ~ /unreachable/' | cut -f1 \
  | docker exec -i deluge deluge-update-tracker

# Remove all non-HDBits torrents (match the tracker column)
docker exec deluge deluge-list-torrents | awk -F'\t' '$5 !~ /hdbits\.org/' | cut -f1 \
  | docker exec -i deluge deluge-remove-torrent --yes

# Interactive removal with fzf (tab to multi-select)
docker exec deluge deluge-list-torrents | fzf -m --with-nth=2.. | cut -f1 \
  | docker exec -i deluge deluge-remove-torrent --yes
```

`deluge-remove-torrent` validates every hash as 40 hex chars, resolves names,
prints what it will delete, and aborts the whole batch if any hash is unknown -
a hash that does not resolve usually means the filter was wrong.

#### mergerfs utility scripts

- `mergerfs-hardlink-downloads` - Finds files duplicated between `/mnt/merged/Downloads` and the media library (Movies/TV). Candidates are shortlisted by size and then **compared byte-for-byte** before anything is touched; size alone is not a match. Replaces media copies with hardlinks to the Downloads copy, moving files to the same branch if needed.

Safety behaviour:
- Refuses to run with `--execute` while `mediaserver.service` is active (`--force` overrides)
- Skips pairs that are already the same inode, and reports them separately so the dry-run's savings figure is honest
- Skips any path present on more than one branch (removing one copy would expose a stale duplicate)
- Verifies each new link with `os.path.samefile` before deleting the old copy
- Per-pair error handling: one failure is reported and the run continues, with a summary and non-zero exit
- Branches come from mergerfs' own `user.mergerfs.srcmounts`, falling back to `/mnt/0[0-7]`

```bash
# Dry-run (safe, default)
host/usr/local/bin/mergerfs-hardlink-downloads

# Execute (stop mediaserver.service first, fix ownership after)
sudo systemctl stop mediaserver.service
host/usr/local/bin/mergerfs-hardlink-downloads --execute
sudo chown -R media:media /mnt/0{0..7}
sudo systemctl start mediaserver.service

# Clean up leftover .hlnk_tmp files from an interrupted run
host/usr/local/bin/mergerfs-hardlink-downloads --clean-tmp
```

`--no-verify` restores the old size-only matching. Do not use it: two different
files of identical size will silently overwrite each other.

- `drain-branch` - Empties retiring branches onto the rest of the pool, slowly,
  so disks can be pulled (currently idle and `drain-branch.timer` disabled:
  `/mnt/07`, `/mnt/04` and `/mnt/03`, the hot 7200 rpm drives, finished
  2026-10-13, 2026-10-19 and 2026-10-23 and were pulled). Run by `drain-branch.timer` (00:30 Mon-Fri) through
  `drain-branch.service`: 20 MiB/s, window 00:30-06:30, pauses rsync at 55°C (smartd warns at 55, cuts
  DAS power at 60; the drives idle at 47-52°C).
  Each run stops the five containers that mount `/mnt/merged` (deluge radarr
  sonarr bazarr jellyfin) and `--restore` (ExecStopPost) restarts them -
  moving files under live apps can lose data. Hardlink groups move together;
  an unfinished batch is rolled back. Emails on branch empty / all done /
  stuck / failure (`drain-branch-failed.service`).

  Preconditions (enforced): sources set NC and `category.create=mspmfs` in
  the live mergerfs. Do not start or reload `mediaserver.service` during the
  window (its `ExecReload` takes drain-branch's lock, so a reload during a
  run fails rather than bring the stopped containers back). If `/var/lib/drain-branch/needs-recovery` or
  `/run/drain-branch.stopped` exists, a previous run needs attention: the
  containers stay down and new runs refuse until it is resolved.

  ```bash
  host/usr/local/bin/drain-branch /mnt/0X -v    # dry-run plan
  journalctl -u drain-branch.service             # nightly progress
  ```

## Key Configuration Points

### Docker Compose Structure

The compose files contain no secrets. They use `${VAR:?...}` references that
compose fills from a `.env` beside them on the host (`/opt/mediaserver/.env`,
`/opt/pihole/.env`, mode 0600, never in git). `stacks/*/.env.example` lists
every variable and the quoting rules. A missing variable makes compose fail
instead of passing an empty string.

### SWAG Reverse Proxy Setup

After first run, SWAG generates sample subdomain configs. Enable services by:
```bash
cd /opt/mediaserver/swag/nginx/proxy-confs
cp <service>.subdomain.conf.sample <service>.subdomain.conf
```

**Critical**: Deluge config requires manual edit to change `upstream_app` from `deluge` to `gluetun` due to network_mode sharing.

### Kimai

Time tracking (`kimai` + `kimai-db` services). `kimai-db` lives on the
compose-managed `kimai` network, which is `internal: true` — only the kimai app
can reach it and it has no route out. `.env` variables:
`KIMAI_DB_PASSWORD` (used twice: MYSQL_PASSWORD and inside DATABASE_URL, so
keep it URL-safe, or also set `KIMAI_DB_PASSWORD_URL` to its percent-encoded
form), `KIMAI_DB_ROOT_PASSWORD`, `KIMAI_ADMIN_EMAIL`,
`KIMAI_ADMIN_PASSWORD` (ADMINMAIL/ADMINPASS create the superadmin on
first start only). The proxy conf in `stacks/mediaserver/swag/nginx/proxy-confs/kimai.subdomain.conf`
is the SWAG sample with `upstream_port` changed to 8001 — the
`kimai/kimai2:apache` image listens on 8001, not 80.

### Authelia (forward auth / 2FA)

Single container (`authelia`), file backend, SQLite storage — no database or
Redis. Config lives in `stacks/mediaserver/authelia/` (deployed to `/opt/mediaserver/authelia/`):

- `configuration.yml` — no secrets; deploys as is. The JWT, session and
  storage-encryption secrets are files in `/opt/mediaserver/authelia/secrets/`
  (`jwt_secret`, `session_secret`, `storage_encryption_key`; mode 0640, group
  media), read through `AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET_FILE`,
  `AUTHELIA_SESSION_SECRET_FILE` and `AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE`.
  Generate a new one with
  `docker run --rm authelia/authelia:4.39 authelia crypto rand --length 64`
  (never replace `storage_encryption_key`: it encrypts `db.sqlite3`). The SMTP
  username comes from `FASTMAIL_LOGIN` in `.env`
  (`AUTHELIA_NOTIFIER_SMTP_USERNAME`).
- `users_database.yml.example` — template for the host-only
  `users_database.yml` (Authelia rewrites it, so it is never deployed).
  Placeholders `YOUR_USERNAME`, `YOUR_DISPLAY_NAME`,
  `YOUR_EMAIL`, `YOUR_ARGON2ID_PASSWORD_HASH`. Generate the hash interactively:
  `docker run --rm -it authelia/authelia:4.39 authelia crypto hash generate argon2`.

Key invariants:

- `server.address: 'tcp://:9091/authelia'` — the `/authelia` path prefix is
  **required** by SWAG's stock `authelia-server.conf`/`authelia-location.conf`
  snippets. The portal URL is `https://authelia.jstarr.me/authelia/` (note the
  subfolder); `stacks/mediaserver/swag/nginx/proxy-confs/authelia.subdomain.conf` serves that host.
- Policy is `two_factor` (TOTP or WebAuthn/passkey). Enrollment and
  password-reset codes are emailed via Fastmail SMTP from
  `authelia@jstarr.me` to the user's `email` in `users_database.yml`. The
  SMTP password is a Fastmail app password (Bitwarden item `app.fastmail.com`,
  hidden field `authelia-app-password`) in `/opt/mediaserver/authelia/smtp_password`
  (mode 0640, group media), read via `AUTHELIA_NOTIFIER_SMTP_PASSWORD_FILE`.
  Authelia checks the SMTP login at startup and refuses to start if it fails.
- A service is protected by uncommenting the two `include` lines
  (`authelia-server.conf` in the `server` block, `authelia-location.conf` in
  the `location /` block) in its proxy-conf under
  `/opt/mediaserver/swag/nginx/proxy-confs/`, then restarting swag. Protect the
  browser admin UIs: bazarr, deluge, heimdall, kimai, pihole, prowlarr, radarr,
  sonarr (and lidarr/navidrome if enabled). The `/api` location blocks in the
  \*arr confs deliberately stay outside Authelia so API-key clients keep working.
- Radarr, Sonarr and Prowlarr use `AuthenticationMethod` `External` and
  Bazarr `auth.type: null`: their own logins are off, so **Authelia is their
  only gate**. Never drop the Authelia includes from their proxy-confs or
  publish their ports. Edit those configs with the container stopped (the
  apps rewrite them on shutdown).
- **OIDC provider**: `identity_providers.oidc` serves apps with their own
  login (currently Memos). Issuer `https://authelia.jstarr.me/authelia`.
  Secrets in `/opt/mediaserver/authelia/oidc/` (mode 0640, group media):
  `hmac_secret` (via `AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET_FILE`),
  `jwks_rsa.key`, and `<client>_client_secret.digest`. The config pulls them
  in with Authelia's template filter (`X_AUTHELIA_CONFIG_FILTERS=template`).
  That filter parses the **whole file, comments included**, so a stray
  double brace in a comment breaks startup. Validate before restarting (uses
  the service's own environment and `.env`):
  `cd /opt/mediaserver && docker compose run --rm --no-deps authelia authelia
  validate-config --config /config/configuration.yml`.
- Do **not** protect jellyfin or foundryvtt: their native mobile/TV/player
  clients cannot follow a forward-auth redirect and would break. They keep
  their own login.
- First deploy: `mkdir -p /opt/mediaserver/authelia/secrets`, copy
  `configuration.yml`, create `users_database.yml` from the example and the
  three secret files, `chown -R media:media /opt/mediaserver/authelia`
  (the container runs as `1012:1012`), then `docker compose up -d authelia`
  and check `docker logs authelia` — Authelia refuses to start on any config
  error, so a typo fails loudly, not silently.

### Scrutiny (SMART history / disk health UI)

Omnibus image (web UI + InfluxDB + collector in one container) at
`scrutiny.jstarr.me`, behind Authelia. Observability only — smartd stays the
thermal actor (`host/etc/smartd.conf`); Scrutiny is the historian/alerter.

- Monitors the same drives as smartd: the `devices:` list in the compose file
  maps each `/dev/disk/by-id` name to a fixed container-side node. **Keep this
  list in sync with `host/etc/smartd.conf`** when drives are swapped.
- Needs `SYS_RAWIO` (SATA SMART) + `SYS_ADMIN` (NVMe) and `/run/udev:ro`
  (drive identity by WWN, so sdX shuffles don't corrupt history).
- Docker resolves the by-id symlinks at container start, so after a DAS power
  cycle the container holds dead device nodes. `mount-das.service` has an
  `ExecStartPost=-docker restart scrutiny` to fix that automatically.
- Collector runs on the container's internal cron (default: hourly). Manual
  run: `docker exec scrutiny /opt/scrutiny/bin/scrutiny-collector-metrics run`.

### Healthchecks (cron job monitoring)

Self-hosted Healthchecks (`lscr.io/linuxserver/healthchecks`) at
`healthchecks.jstarr.me`: a dead man's switch for scheduled jobs. A job pings
its check URL on start and with its exit status; Healthchecks emails when a
job fails or misses its cron schedule plus grace. First user: the ibp-server
`data.db` backup (check `ibp-backup`, Mon/Fri 13:00, 2h grace; the Pi reads
its ping URL from `~/.config/ibp-backup/ping-url`).

- The UI is behind Authelia, and `REMOTE_USER_HEADER=HTTP_REMOTE_EMAIL` makes
  the Authelia login the Healthchecks login (accounts are matched by email;
  `SUPERUSER_EMAIL` is the Authelia user's email so they map to the admin).
- `/ping/` bypasses Authelia so unattended jobs can report in; the check
  UUID in the URL is the credential. That location blanks `Remote-Email` so a
  client cannot impersonate a user through it.
- Mail goes through Fastmail with Authelia's app password: the compose file
  mounts `/opt/mediaserver/authelia/smtp_password` read-only and the
  container reads it via `FILE__EMAIL_HOST_PASSWORD`. `.env` variables:
  `HEALTHCHECKS_SUPERUSER_EMAIL`, `FASTMAIL_LOGIN`.
- The superuser password lives in
  `/opt/mediaserver/healthchecks/config/superuser_password` (mode 0600, no
  trailing newline: the image pastes it into a Python string literal, so a
  newline breaks init). Only Django `/admin` needs it.
- Like everything in this stack it stops when `mediaserver.service` does, so
  it cannot alert about outages of this host (DAS, power, internet).

### Whisker (Litter-Robot dashboard)

Pet weight / litter box dashboard at `whisker.jstarr.me`, behind Authelia.
Source lives in a separate private repo (`github.com/jonkensta/whisker`).
`/opt/mediaserver/whisker/app` is a git clone of it, and the compose service
builds from that directory (`build:`, no published image). The repo's
`deploy/deploy.sh` refuses unpushed work, fast-forwards the clone to
`origin/main`, and runs `docker compose up -d --build whisker`. Building
straight from the GitHub URL was rejected: the repo is private, so every build
would need GitHub auth (see the whisker README's "Deploying" section).
`git -C /opt/mediaserver/whisker/app log -1` shows the deployed commit.

- Polls the Whisker cloud every 30 minutes into SQLite at
  `/opt/mediaserver/whisker/data` (mode 0700). Whisker keeps only about a week
  of history, so a container outage longer than that loses readings.
- Runs as `1000:1000` (jstarr), not `media`: the data dir holds Whisker
  login tokens and has nothing to do with the media pool.
- Login tokens (`data/tokens.json`) refresh themselves. The account
  credentials live in Bitwarden, never in this repo.

### Radio Ambulante (Spanish study player)

Static React player for Radio Ambulante episodes (ad-free audio, word-synced
transcript, tap-to-translate) at `radioambulante.jstarr.me`, behind Authelia.
Source lives in a separate private repo (`~/Source/radioambulante` on the
workstation, github.com/jonkensta/radioambulante-study); episodes are built there
(Whisper on the workstation GPU) and its `deploy/deploy.sh` rsyncs the build to
`/opt/mediaserver/radioambulante/site` and the nginx config to
`/opt/mediaserver/radioambulante/conf/default.conf`, then reloads nginx.

- Plain `nginx:1.30-alpine`; nothing is built on this host.
- `conf/` is mounted as a directory (not a single file) so a replaced
  `default.conf` is seen by `nginx -s reload`.
- Audio files carry a content hash in their name and are cached privately for
  30 days; `index.html` and `data/` are `no-cache`.
- The icons and `manifest.webmanifest` **bypass Authelia** in
  `stacks/mediaserver/swag/nginx/proxy-confs/radioambulante.subdomain.conf`: browsers fetch the manifest
  without cookies, so behind auth, home-screen shortcuts get a blank icon.

### Austin Calendar (events calendar with Claude picks)

Austin events calendar at `calendar.jstarr.me`, behind Authelia. It replaces
the austin-mailer and movie-mailer Cloudflare Workers. Source lives in a
separate private repo (`github.com/jonkensta/austin-calendar`). It deploys
the same way as whisker: `/opt/mediaserver/austin-calendar/app` is a git
clone, the compose service builds from it, and the repo's `deploy/deploy.sh`
fast-forwards the clone and rebuilds.

- Scrapes the sources every 6 hours into SQLite at
  `/opt/mediaserver/austin-calendar/data` (mode 0700), then has Claude
  score the new events against a taste profile that is tuned by thumbs
  up/down votes in the UI.
- Runs as `1000:1000` (jstarr). Secrets are in
  `/opt/mediaserver/austin-calendar/.env` (mode 0600), passed with
  `env_file`: the Anthropic, OMDb and Fastmail keys, plus `ICS_TOKEN`.
  None of them are in this repo.
- `/cal/<ICS_TOKEN>.ics` (the picks feed) **bypasses Authelia** in
  `stacks/mediaserver/swag/nginx/proxy-confs/calendar.subdomain.conf`, because calendar clients can't
  follow a forward-auth redirect. The token is the credential, as with
  healthchecks' `/ping/`. The location regex matches only that path.
- Manual refresh: `docker exec austin-calendar node dist/cli.js`.

### Memos (quick notes, Google Keep replacement)

Memos (`neosmemo/memos`, upstream github.com/usememos/memos) at
`notes.jstarr.me`. Single Go binary, SQLite at `/opt/mediaserver/memos/data`
(`memos_prod.db` plus attachments). Pinned to a release tag: read the upstream
release notes before bumping, since some releases carry schema migrations
(back up `memos/data` first). REST lives under `/api/...` (`/api/v1` was
removed in 26.x) and there is a built-in MCP server at `/mcp`.

- Runs as `1000:1000` (jstarr) via `MEMOS_UID`/`MEMOS_GID`: the entrypoint
  starts as root, chowns `/var/opt/memos`, then drops privileges.
- `MEMOS_INSTANCE_URL=https://notes.jstarr.me`. Trusted proxies default to
  the private ranges, so SWAG's forwarding headers are honoured.
- **No forward auth.** Authelia is Memos' login instead: OIDC client
  `memos` in `stacks/mediaserver/authelia/configuration.yml` (policy `admins_two_factor`), set
  up in Memos as the identity provider "Authelia" with `sub` as the
  identifier. In Memos settings, registration and password login are both
  disabled, so SSO is the only way to sign in. Phone apps, scripts and MCP
  clients use Memos personal access tokens, so nothing needs to bypass a
  proxy gate.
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

### Book Portal mock (IBP extension demo)

Public mock of the TDCJ Book Portal shipment pages at `bookportal.jstarr.me`,
used to demo and test the IBP book-portal browser extension. **No Authelia on
purpose**: it holds only made-up inmates and keeps at most 200 shipments in
memory (a restart or its "Reset demo" button wipes them). Source is
`mock-portal/` in the private repo `github.com/jonkensta/ibp-book-portal-extension`;
`/opt/mediaserver/bookportal/app` is a git clone and the compose service
builds `./bookportal/app/mock-portal` (stdlib Python, read-only container,
runs as nobody). Deploy with that repo's `deploy/deploy.sh`, the same pattern
as whisker. The clone needs GitHub auth to fetch (agent forwarding, or this
host's key once Bitwarden is unlocked).

### Piano Trainer (sight-reading practice)

Sight-reading trainer for the Roland piano (Web MIDI via a UM-ONE adapter) at
`piano.jstarr.me`, behind Authelia. Source lives in a separate repo
(`~/Source/piano-trainer` on pop-os). Its `deploy/deploy.sh` rsyncs the source
to `/opt/mediaserver/piano-trainer/app` (with `--delete`) and runs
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
  not count as a user gesture and the metronome would otherwise need a click.

### FoundryVTT

Requires secrets file at `/opt/mediaserver/foundryvtt/secrets.json` (referenced via Docker secrets).

## Common Operations

### Managing Services

```bash
# View service status (check dependency chain)
sudo systemctl status mount-das.service mergerfs.service mediaserver.service

# Restart media services
sudo systemctl restart mediaserver.service

# View Docker logs
cd /opt/mediaserver && docker compose logs -f [service_name]
```

### Deploying Configuration Changes

```bash
# After modifying systemd service files
sudo cp host/etc/systemd/system/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart <service_name>

# After modifying the smartd thermal config (safe while the DAS is up;
# restarting smartd never touches the mounts)
sudo install -m755 host/usr/local/bin/das-thermal-shutdown /usr/local/bin/das-thermal-shutdown
sudo install -m644 host/etc/smartd.conf /etc/smartd.conf
sudo install -m644 host/etc/conf.d/smartd /etc/conf.d/smartd
sudo systemctl restart smartd.service
# mount-das.service also gained an ExecStartPost smartd reload — deploy it with
# daemon-reload only; do NOT restart mount-das (that power-cycles the DAS).

# After modifying docker-compose.yml
cd /opt/mediaserver
docker compose down
docker compose up -d
```

### Testing Utility Scripts

```bash
# Test relay communication
/usr/local/bin/relay /dev/ttyUSB0 test

# Test awaiting specific drive
/usr/local/bin/await-block-devices <uuid> --timeout 30
```

## Important Constraints

- **No parity**: Data can be re-downloaded, so no snapraid/parity drive is used
- **Hardlinks enabled**: Radarr/sonarr use hardlinks. mergerfs uses `epmfs` (existing path, most free space; `mspmfs` during the drain, see above) create policy so new files land on the same branch as their parent directory, making hardlinks work correctly across the pool.
- **mergerfs cache setting**: Must keep `cache.files=partial` for deluge's mmap usage
- **Mount failures are fatal**: `mount-das.service` no longer prefixes its mounts with `-`. A failed mount fails the unit so `Restart=on-failure` power-cycles the DAS, instead of leaving a silently degraded pool that looks healthy. Unmounts on stop are likewise gated: if one fails, the relay is not opened, so the DAS keeps power rather than being cut out from under a live filesystem.
- **Start timeouts**: `TimeoutStartSec` is set explicitly on `mount-das.service` (300s) and `mediaserver.service` (1800s). The systemd default is 90s, which is shorter than the DAS spin-up budget and shorter than a large `docker compose pull`.
- **Credentials**: This is a public repo - never commit real credentials, use placeholders only. Runtime secrets live outside the repo: `/etc/mediaserver/gluetun-api-key` (mode 0600), `/opt/mediaserver/foundryvtt/secrets.json`, and Deluge's own `/config/auth`.
