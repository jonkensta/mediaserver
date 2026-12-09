# Deploying: the repo is a mirror of the server

This repo is a verbatim mirror of what is installed on the server
(`jstarr-beelink`). `./deploy` installs it; `./deploy --diff` shows where the
server differs. There are no hand edits on the server, so "diff repo vs
server" is always meaningful.

## Layout

| Repo path | Installed at |
|---|---|
| `stacks/mediaserver/` | `/opt/mediaserver/` |
| `stacks/pihole/` | `/opt/pihole/` |
| `host/` | `/` (`host/etc/...` is `/etc/...`, `host/usr/local/bin/...` is `/usr/local/bin/...`) |
| `containers/<name>/<path>` | `<path>` inside the running container `<name>` (`docker cp`) |

Not deployed: `deploy` itself, `tools/` (one-time migration helpers),
`docs/`, `tests/`, and every `*.example` file.

**Rule: every tracked file under `stacks/`, `host/` and `containers/` is
installed byte-for-byte at the same relative path, except `*.example`
files, which are never deployed.** Consequences:

- Change the server by changing the repo and deploying. If you had to fix
  something on the server by hand, copy the fix back into the repo straight
  away.
- Files installed on the server name their host paths in comments
  (`/etc/smartd.conf`, not `host/etc/smartd.conf`), because they are read
  there.
- Per-service state (`/opt/mediaserver/<service>/...` databases, configs the
  apps write) is not in the repo; only files the repo tracks are touched.

## Secrets never enter the repo

This is a public repo. Secrets live only on the server:

| Secret | Where |
|---|---|
| compose variables for the mediaserver stack | `/opt/mediaserver/.env` (mode 0600) |
| compose variables for pihole | `/opt/pihole/.env` (mode 0600) |
| Authelia JWT, session and storage keys | `/opt/mediaserver/authelia/secrets/` (0640, group media) |
| Authelia SMTP password, OIDC keys | `/opt/mediaserver/authelia/smtp_password`, `oidc/` (0640, group media) |
| Authelia users | `/opt/mediaserver/authelia/users_database.yml` |
| Austin Calendar keys | `/opt/mediaserver/austin-calendar/.env` (0600) |
| health collector settings | `/opt/mediaserver/health/.env` |
| Healthchecks superuser password | `/opt/mediaserver/healthchecks/config/superuser_password` (0600) |
| FoundryVTT credentials | `/opt/mediaserver/foundryvtt/secrets.json` |
| Gluetun API key for `update-deluge-port` | `/etc/mediaserver/gluetun-api-key` (0600) |
| Cloudflare token for `cf-dns` (optional) | `/etc/mediaserver/cloudflare-api-token` |
| NUT upsd password | `/etc/nut/upsmon.conf` (not in the repo at all) |
| Deluge daemon password | `/config/auth` inside the deluge container |

The compose files contain no secrets: they use `${VAR:?missing from .env}`
references that compose fills from the `.env` beside them, so a missing
variable makes compose fail instead of passing an empty string.
`stacks/*/.env.example` lists every variable, what uses it, and the quoting
rules (single-quote values; a value containing `'` or ending in `\` goes in
double quotes with `\\`, `\"` and `\$`). Two values have extra limits:

- `GLUETUN_API_KEY` sits inside a JSON string, so it must not contain `"` or
  `\`.
- `KIMAI_DB_PASSWORD` is also pasted into Kimai's `DATABASE_URL`, which is
  percent-decoded. Keep it URL-safe, or also set `KIMAI_DB_PASSWORD_URL` to
  its percent-encoded form (`.env.example` shows how to append it from a
  hidden prompt).

### Changing a secret

The `.env` and secret files are not deployed files, so `./deploy` does not
notice a change to one and runs no follow-up for it. Apply it yourself:

- `/opt/mediaserver/.env`: `sudo systemctl reload mediaserver.service`
  (compose recreates the containers whose environment changed). Only while
  the pool is mounted and no drain-branch run is active or needs attention
  (see [storage.md](storage.md#5-drain-branch-retiring-a-disk)).
- `/opt/pihole/.env`: `sudo systemctl reload docker-compose@pihole.service`
  (this also pulls newer images).
- An Authelia secret file: `docker restart authelia` (it reads them at
  start). Never replace `storage_encryption_key`.
- `KIMAI_DB_PASSWORD` and `KIMAI_DB_ROOT_PASSWORD` are only read by MySQL
  when its database is first created. To rotate one, change the password
  inside MySQL as well (`ALTER USER`), or Kimai can no longer log in.
- `GLUETUN_API_KEY` has a second copy in `/etc/mediaserver/gluetun-api-key`
  for `update-deluge-port`: change both, then reload, or gluetun and the
  script disagree.

`.gitignore` excludes `.env`, `stacks/mediaserver/authelia/users_database.yml`
and `stacks/mediaserver/authelia/secrets/`. Never commit a real credential
or token: placeholders only. The only real email addresses in tracked files
are the server's own addresses in installed files (drain-branch's
recipient, SMTP login and sender; Authelia's and Healthchecks' senders;
SWAG's certificate contact). Never add another: the other logins and
addresses live in `.env`.

## Running deploy

```bash
./deploy --diff        # what differs on the server; changes nothing
./deploy --diff -v     # the same, with a diff of each changed file
./deploy               # install what differs, then run the follow-ups
./deploy --no-actions  # install only; print the follow-up commands
```

From the workstation it needs a clean tree with `HEAD` = `origin/main` (push
first), then runs itself over ssh in the server's clone after a
`git pull --ff-only` there. On the server it deploys whatever the clone has
checked out. `DEPLOY_HOST` (default `jstarr-beelink`) and `DEPLOY_CLONE`
(default `Source/mediaserver`, relative to your home on the server) pick the
server and clone.

`--diff` prints one line per file that is not in sync: `changed`, `new`, or
`unknown` (a script for a container that is not running). It exits 1 if
anything is `changed` or `new`. A proxy conf on the server that the repo does
not have is listed as `extra` and left alone.

A deploy:

1. Checks each changed compose file with `docker compose config -q` against
   the server's `.env`, and stops before installing anything if that fails or
   the `.env` is missing.
2. Copies each file that differs into place. A replaced file keeps its
   owner, group and mode; a new one is 0755 under a `bin/` directory and
   0644 elsewhere. It uses `sudo` only for files you cannot write yourself.
   Nothing is ever deleted, and no backup is kept: git has the history.
3. Runs the follow-ups for what changed:

| Changed | Follow-up |
|---|---|
| a systemd unit | `sudo systemctl daemon-reload`, and a note listing the units. Restarting them is your decision |
| `smartd.conf`, `conf.d/smartd`, `das-thermal-shutdown` | `sudo systemctl try-restart smartd.service` |
| `/etc/nut/*` | a note only; restart `nut.target` yourself |
| a proxy conf | `nginx -t` inside swag, then `nginx -s reload` if the test passes |
| `/opt/mediaserver/docker-compose.yml` | `sudo systemctl reload mediaserver.service` (`docker compose up -d --remove-orphans`) |
| `authelia/configuration.yml` | `docker restart authelia` |
| `scrutiny/config/collector.yaml` | `docker restart scrutiny` |
| `/opt/pihole/docker-compose.yml` | `sudo systemctl reload docker-compose@pihole.service` |
| `containers/deluge/...` | `docker cp` into the running container |
| `/usr/local/bin/*` | nothing; scripts take effect on their next run |

A follow-up for something that is not running is skipped with a note. One
that fails is listed as `FAILED` and makes the exit status 1; the files stay
installed, so fix the cause and run the command yourself.

deploy never starts, stops or restarts `mount-das`, `mergerfs` or
`mediaserver` (restarting `mount-das` power-cycles the DAS). The mediaserver
reload is refused by the unit itself while a drain-branch run is active or
needs attention (see [storage.md](storage.md#5-drain-branch-retiring-a-disk)).

## Fresh host

See the [README](../README.md): create users and directories, write the two
`.env` files from the examples, then `./deploy`.

## One-time cutover from hand-edited files

For a server that still runs the old compose files and `configuration.yml`
with the credentials pasted in. Run every step on the server, outside a
drain-branch window.

1. Update the clone: `cd ~/Source/mediaserver && git pull --ff-only`.
2. Keep private copies of the three old files until the end. They hold the
   secrets, and the Authelia storage key cannot be recovered if lost:

   ```bash
   install -d -m 0700 ~/cutover-backup
   install -m 0600 /opt/mediaserver/docker-compose.yml ~/cutover-backup/mediaserver.yml
   install -m 0600 /opt/pihole/docker-compose.yml ~/cutover-backup/pihole.yml
   install -m 0600 /opt/mediaserver/authelia/configuration.yml ~/cutover-backup/
   ```

3. Extract the secrets: `tools/migrate-secrets --dry-run`, then
   `tools/migrate-secrets`. It reads the three old files and writes
   `/opt/mediaserver/.env`, `/opt/pihole/.env` (0600) and
   `/opt/mediaserver/authelia/secrets/*` (0640). It never prints a value and
   never overwrites an existing file.
4. Review: `./deploy --diff`. Until the deploy, do not add `-v` anywhere a
   screen or log could be seen: the diff of the three old files shows the
   pasted secrets.
5. Deploy: `./deploy`. The new compose file and Authelia config go in
   together, and the mediaserver reload recreates the containers whose
   definition changed.
6. Check: `docker logs authelia` and a login with 2FA through a protected
   site; `docker compose ps` in `/opt/mediaserver` and `/opt/pihole`;
   Pi-hole answers DNS; Kimai logs in; `./deploy --diff` exits 0.
7. Clean up, once everything works: `rm -r ~/cutover-backup`, and delete any
   other old copy of the compose file that still has the secrets in it
   (`/opt/mediaserver/docker-compose.yml.pre-*`). Then remove
   `tools/migrate-secrets` and `tests/test_migrate_secrets.py` from the repo.

To go back, copy the backups over the three files with `cat backup > file`
(which keeps owner and mode), then `sudo systemctl reload
mediaserver.service` and `sudo systemctl reload docker-compose@pihole.service`.
The old compose file and old `configuration.yml` only work as a pair.

## Tests

`python -m pytest tests/` from the repo root. `tests/test_deploy.py` runs
`deploy` against a temporary directory with external commands recorded
instead of run. `tests/test_migrate_secrets.py` needs the docker compose CLI
(no daemon) and commit `ed317cf`, the last one with the placeholder files.
