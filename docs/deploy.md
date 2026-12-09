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

From the workstation (the default when the short hostname is not
`$DEPLOY_HOST`):

```bash
./deploy --diff        # what differs on the server (changes no installed file)
./deploy               # install, then run the follow-ups the changes need
./deploy --no-actions  # install only; print the follow-up commands
```

`--no-actions` puts new files live without applying them: a crashed
container restarted by `on-failure` then reads them with whatever else it
had. Its follow-ups are recorded like undone ones (below), so the next plain
`./deploy` runs them even if you already did by hand. Do not use it for the
cutover.

The workstation side refuses a dirty tree (untracked files included), runs
`git fetch origin` and refuses unless `HEAD` is `origin/main`, so push first.
It then runs over `ssh -t`, in the server clone:
`git pull --ff-only`, a check that the clone is now a clean checkout of
exactly that commit, then `./deploy --local --expect-commit <sha>` with your
flags.

Every run from the workstation, `--diff` included, so fast-forwards the
server clone first: `--diff` changes no installed file, but it does update
the clone.

On the server itself (`--local`, or automatically when the short hostname
is `$DEPLOY_HOST`) it refuses to run as root, refuses a dirty clone, and
refuses a `HEAD` other than `--expect-commit`. It deploys whatever the clone
has checked out, so update the clone first (`git pull --ff-only origin
main`, on `main`). On a server whose short hostname is not `$DEPLOY_HOST`
(a replacement machine), pass `--local` there, or set `DEPLOY_HOST` on
the workstation: otherwise a bare `./deploy` on the server tries to ssh
to the old name.

| Variable | Default | Meaning |
|---|---|---|
| `DEPLOY_HOST` | `jstarr-beelink` | server to ssh to, and the hostname that means "local" |
| `DEPLOY_CLONE` | `~/Source/mediaserver` | the repo clone on the server (`~` expands there) |
| `DEPLOY_ROOT` | unset | same as `--root`: treat a directory as the server's `/`. Test suite only; requires `DEPLOY_TEST_SHIMS=1` |

### --diff

For every deployable file it prints `same`, `changed` (with a unified diff),
`new`, `mode` (wrong owner or mode on a `host/` file) or `unknown` (the
container is not running). It also prints:

- `extra`: a `*.conf` in the proxy-confs directory or a file in
  `/usr/local/bin` that the repo does not have (deploy owns both directories
  and leaves extras alone);
- `pending`: a file installed by an earlier run whose follow-ups did not
  finish;
- `shadow`: a file such as `compose.yaml` or `docker-compose.override.yml`
  in a stack directory, or a `COMPOSE_FILE`/`COMPOSE_PROJECT_NAME`/
  `COMPOSE_ENV_FILES` line in its `.env`, which would make the unit run a
  different configuration from the one deploy validates.

Exit 0 means in sync; 1 means any drift, extras, pending or shadows
included. `unknown` does not count: a stopped deluge leaves its scripts
unchecked and the exit status 0. `--diff` compares files only: it does not
check that the running containers use them, or that the services work.

**Secrets are masked, as far as deploy can recognise them.** Every value
from both `.env` files, from service `env_file`s, and from the Authelia
secret files is replaced before anything is printed: in a compose diff it
shows as the reference the repo uses (for example
`${OPENVPN_PASSWORD:?missing from .env}`), so an old hand-edited compose
file diffs cleanly against the repo. On top of that, the value of any
credential-like key (`*PASSWORD*`, `*TOKEN*`, `*SECRET*`, ...) on an
installed line that the repo file does not have is hidden, including a value
that continues onto later lines or sits on the line below its key. A diff
that differs only in masked values says "(differs only in masked secret
values)". If a stack's `.env` is missing, or a secret source cannot be read
or parsed, the diff is withheld rather than printed unmasked. `--diff` may
ask for the sudo password to read root-only files such as `/etc/nut/*.conf`.

What it cannot recognise is a secret it has no current value for, in a place
that is not a credential-like key: an old password left in a comment, or
under a key with an unremarkable name. **Treat `--diff` output of the
hand-edited files as sensitive**: read it in your own terminal; do not
record it, paste it into a review or a chat, or pipe it to a file.

### What a deploy does

1. Lists the drift as `--diff` does (without the diffs) and stops with
   "Already in sync" if there is nothing to do. It refuses if a shadow
   affects a compose file or Authelia config it would install.
2. Checks that you can write every `stacks/` target and the backup
   directories (preflight; proxy confs only while swag runs, since they
   wait for it anyway). `host/` files are not checked: `sudo install` can
   still fail later, which stops the install there (see "NOT DONE" below).
   Then it validates:
   - each changed compose file with `docker compose config -q` against the
     server's `.env` (shell variables the compose file names, and every
     `COMPOSE_*` variable, are removed first, because a shell variable
     overrides `.env`). A missing `.env` stops the run and points at
     `tools/migrate-secrets`;
   - a changed `configuration.yml` or mediaserver compose file with
     `authelia validate-config`, run in a throwaway container from the
     candidate compose file;
   - then asks for the sudo password (`sudo -v`) before anything is
     written. It may already have asked while comparing root-only files
     (`/etc/nut/*.conf`), and the mediaserver reload asks again (`sudo -v`)
     right before its guard checks if the cached credential has expired.
3. Installs the proxy confs first and tests them with `nginx -t` inside
   swag. If that fails, or cannot run (dockerd stopped meanwhile), it
   restores the old confs (moving new ones into the
   backup run's `rejected/` directory) and aborts before installing anything
   else. If swag is not running the proxy confs are not installed.
4. Installs the other files:
   - `stacks/` files are rewritten in place as your user, keeping owner,
     group, mode and inode (a new file is 0644, new directories 0755). It
     refuses to write through a symlink (the file itself, or any directory
     between `/opt/<stack>` and it) or into a file with other hard links, and holds Ctrl-C/SIGHUP/SIGTERM until a file is whole.
   - `host/` files go through `sudo install`: root:root, 0755 under
     `/usr/local/bin`, 0644 elsewhere. `/etc/nut` files keep their existing
     owner, group and mode (new ones: root, the group of `/etc/nut`, 0640).
   - `authelia/configuration.yml` and `/opt/mediaserver/docker-compose.yml`
     go in together: the new YAML needs the compose file's `*_FILE`
     secrets, and Authelia refuses a secret set both inline and from a
     file. If the install stops after one of them and before the other, the
     one already written is put back.
   - The old copy of every file whose content it replaces goes to
     `/opt/<stack>/.deploy-backups/<YYYYmmddTHHMMSS>/` (directories 0700,
     files 0600; host files under mediaserver's run, in `host/`). Only the
     last 5 runs are kept. An owner/mode fix on a `host/` file and a script
     copied into a container leave no backup.
5. Runs the follow-ups for files whose content changed:

| Changed | Follow-up |
|---|---|
| a systemd unit | `sudo systemctl daemon-reload` and a list of the units. Restarting them is a manual decision |
| `smartd.conf`, `conf.d/smartd`, `das-thermal-shutdown` | `sudo systemctl try-restart smartd.service` (a stopped smartd stays stopped) |
| `/etc/nut/*` | notice only; restart `nut.target` by hand |
| a proxy conf | `docker exec swag nginx -s reload`, then a check that nginx started new workers |
| `/opt/mediaserver/docker-compose.yml` | `sudo systemctl reload mediaserver.service` (guarded, below): `docker compose up -d --remove-orphans`, which recreates changed containers and **removes** containers the compose file no longer has |
| `authelia/configuration.yml` | `docker restart authelia`, only once its container was created from the validated compose definition |
| `scrutiny/config/collector.yaml` | `docker restart scrutiny` if it is running |
| `/opt/pihole/docker-compose.yml` | `sudo systemctl reload docker-compose@pihole.service` if active: `docker compose pull` (a newer `:latest` image comes with it) then `up -d --remove-orphans` |
| `containers/deluge/...` | `docker cp` into the running container |
| `/usr/local/bin/*` | nothing; scripts take effect on their next run |

The mediaserver reload only runs while `mediaserver.service` is `active`,
`/mnt/merged` is a mountpoint, `drain-branch.service` is not running and
neither drain flag file exists (see [storage.md](storage.md#5-drain-branch-retiring-a-disk)).
Otherwise the file stays installed, the reasons are listed, and the command
to run later is printed. A new Authelia config is not even installed while
the running authelia container predates the compose definition it needs and
the reload is blocked.

Anything not done (a blocked reload, a failed command, an install that
stopped partway) is listed under "NOT DONE", makes the exit status 1, and is
recorded in `/opt/mediaserver/.deploy-backups/pending-follow-ups`; the next
`./deploy` redoes those follow-ups even though the files are in sync. The
follow-ups a `--no-actions` run printed are recorded the same way.

### What deploy will never do

Its single command runner refuses anything outside a small allow-list:

- never starts, stops or restarts `mount-das`, `mergerfs` or `mediaserver`
  (restarting `mount-das` power-cycles the DAS); `mediaserver.service` is
  only ever reloaded;
- never runs `docker compose up` or `down`, never restarts a container other
  than authelia or scrutiny, and never restarts a stopped container (that
  would start it outside `mediaserver.service`);
- never wakes dockerd: no docker command that talks to the daemon runs
  while `docker.service` is inactive (`docker compose config` only reads
  files, so validation still runs);
- never deletes a file on the server except backup runs beyond the last 5,
  and never chowns or chmods an existing directory. The reloads it triggers
  are another matter: `--remove-orphans` removes any container (and its
  writable layer) that the new compose file no longer defines.

## Fresh host

See the [README](../README.md): create users and directories, write the two
`.env` files from the examples, then `./deploy`.

## One-time cutover from hand-edited files

For a server that still runs the old hand-edited compose files and
`configuration.yml`, with the credentials pasted in. The new compose files and
`configuration.yml` must go out together (deploy installs that pair together
or not at all), and only after the secrets have been copied out of the old
ones: the deploy overwrites them. Do it outside a drain-branch window, with
neither drain flag present (see [storage.md](storage.md#5-drain-branch-retiring-a-disk)),
and with plain `./deploy`, never `--no-actions`.

1. **Update the clone** on the server, to exactly what you mean to deploy:

   ```bash
   cd ~/Source/mediaserver && git switch main && git pull --ff-only origin main
   ```

2. **Clear leftovers of the old setup** before extracting anything:
   - Shadows: `./deploy --local --diff | grep '^shadow'` (its diffs are
     withheld while the `.env` files are missing). A
     `docker-compose.override.yml`, `compose.yaml` and the like, or a
     `COMPOSE_FILE` setting, means the units run more than
     `docker-compose.yml`: fold any live values into `docker-compose.yml`
     by hand, then move the shadow away. `tools/migrate-secrets` refuses to
     write while one exists, since it reads `docker-compose.yml` alone.
   - The old Docker ordering drop-in: if
     `/etc/systemd/system/docker.service.d/after-mergerfs.conf` exists (the
     old README installed it), remove it and run
     `sudo systemctl daemon-reload`. It holds Docker, and so Pi-hole, back
     until the DAS chain is up (see
     [storage.md](storage.md#docker-itself-stays-independent-of-the-das)).
     deploy does not manage that directory, so `--diff` never shows it.

3. **Check write access.** deploy rewrites the stack files in place as you,
   and migrate-secrets creates files as you, so you must be able to write
   every file deploy changes and every directory it adds files to. The old
   README left these `media:media` with mode 0644/0755. List what is not
   writable:

   ```bash
   for p in /opt/mediaserver /opt/pihole /opt/mediaserver/authelia \
            /opt/mediaserver/docker-compose.yml /opt/pihole/docker-compose.yml \
            /opt/mediaserver/authelia/configuration.yml \
            /opt/mediaserver/scrutiny/config/collector.yaml \
            /opt/mediaserver/swag/nginx/proxy-confs \
            /opt/mediaserver/swag/nginx/proxy-confs/*.conf; do
     [ -w "$p" ] || echo "not writable: $p"
   done
   ```

   Fix a listed file with `sudo chgrp media FILE && sudo chmod g+w FILE`,
   a directory with `sudo chgrp media DIR && sudo chmod g+ws DIR` (owners
   stay as they are, so the containers still read them; you must be in
   group `media`). deploy's preflight also refuses before writing anything
   if a target is not writable.

4. **Back up the old Authelia config** privately, outside the repo and
   outside `/opt/mediaserver`. It holds the JWT secret, session secret and
   storage encryption key, and a lost key makes `db.sqlite3` unreadable:

   ```bash
   install -d -m 0700 ~/authelia-cutover
   install -m 0600 /opt/mediaserver/authelia/configuration.yml ~/authelia-cutover/
   ```

   (`install -m 0600` makes a private copy; `cp` would keep the original's
   0644.)

5. **Extract the secrets** on the server, as your user (so `cf-dns`, run as
   you, can read the 0600 `.env`):

   ```bash
   tools/migrate-secrets --dry-run
   tools/migrate-secrets
   ```

   It reads `/opt/mediaserver/docker-compose.yml`,
   `/opt/pihole/docker-compose.yml` and
   `/opt/mediaserver/authelia/configuration.yml` (compose files through
   `docker compose config --no-interpolate`, which needs no daemon), and
   writes `/opt/mediaserver/.env`, `/opt/pihole/.env` (0600) and
   `/opt/mediaserver/authelia/secrets/{jwt_secret,session_secret,storage_encryption_key}`
   (0640, the group of the authelia directory). It never prints a value,
   writes nothing while a shadow (step 2) exists, writes nothing unless
   every value is found (each is reported as found, missing, empty,
   placeholder, inconsistent or unsupported; the Kimai DB password and
   Fastmail login must agree across their two sources), and never replaces
   an existing file: an existing target is checked (format, mode, and that
   it holds the same value the deployed files still hold, so a file left by
   an earlier rehearsal is caught) and left alone.

   Exit 0: every target exists and passed its checks, or was written. With
   `--dry-run`, 0 only means the missing ones would be written; nothing is.
   1: a problem (listed). Problems found before writing stop it from
   writing anything. A write that fails partway (say a directory you cannot
   write) leaves the targets already written in place: fix the cause and
   run it again, which checks those and writes the rest. 2: usage error.

6. **Review the drift**: `./deploy --diff`, in your own terminal (see
   [--diff](#--diff): its output of the hand-edited files is sensitive).
   The compose files should show "(differs only in masked secret values)"
   or only intended changes. Every `changed` or `new` line must be intended,
   or fixed in the repo first. An `extra` or `shadow` line cannot stay:
   add the extra file to the repo or remove it from the server (deploy
   leaves extras alone, and `--diff` exits 1 while one exists); remove a
   shadow by hand.

7. **Deploy**: `./deploy`. Watch the Authelia validation, the mediaserver
   reload and the authelia restart. If a guard blocks the reload, run
   `./deploy` again once it clears. If it goes wrong, see
   [Rolling back the cutover](#rolling-back-the-cutover).

8. **Verify** everything the new files feed, not just the files (a zero
   `--diff` only says they match):
   - `docker logs authelia`; log in through a protected site with 2FA, and
     into Memos through Authelia.
   - `docker compose ps` in `/opt/mediaserver` and in `/opt/pihole`: every
     service up, none restarting.
   - Pi-hole answers DNS (`dig @127.0.0.1 example.com`, or any LAN client).
   - Kimai: log in (it reaches its database with the migrated password).
   - `update-deluge-port` succeeds (the Gluetun API key).
   - `docker exec deluge deluge-list-torrents | head -1` (the helper
     scripts are in the recreated container).
   - `./deploy --diff` exits 0 and prints no `unknown` line.

   Keep the backups until all of these pass.

9. **Clean up**: in `/opt/mediaserver/.deploy-backups/` and
   `/opt/pihole/.deploy-backups/`, delete the cutover deploy's run (the
   path on its `Backups:` line) and every older one: they hold the old files
   with the secrets pasted in. Then `rm -r ~/authelia-cutover`.

### Rolling back the cutover

The old compose file and `configuration.yml` only work together, like the
new ones: restoring just one of them leaves authelia unable to start. To go
back, restore **both** from the backup run the cutover deploy made (its
path is on the `Backups:` line it printed), then recreate the containers:

```bash
cd /opt/mediaserver
run=.deploy-backups/YYYYmmddTHHMMSS      # the cutover deploy's run
cat "$run/docker-compose.yml" > docker-compose.yml
cat "$run/authelia/configuration.yml" > authelia/configuration.yml
sudo systemctl reload mediaserver.service
docker logs authelia
```

`cat >` rewrites each file in place, keeping its owner and mode. For
Pi-hole, restore `/opt/pihole/.deploy-backups/<run>/docker-compose.yml` the
same way and `sudo systemctl reload docker-compose@pihole.service`. The
`.env` and secret files can stay: the old files do not read them. This is
an emergency exit, so `./deploy --diff` shows drift afterwards; fix the
problem in the repo and deploy again.

## Tests

`python -m pytest tests/` from the repo root. `tests/test_deploy.py` runs
`deploy` against a throwaway git repo and a fake server root, with one shim
standing in for sudo, systemctl, docker, mountpoint and ssh that logs every
call; every logged call is also checked against the DAS-chain units.
`tests/test_migrate_secrets.py` skips without the docker compose CLI (no
daemon needed) and fails if commit `ed317cf`, the last one with the old
placeholder files, is not in the clone.
