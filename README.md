# Media server configuration

Configuration and tools for a Docker-based media server on Arch Linux: a
relay-powered DAS pooled with mergerfs, a Docker Compose stack behind SWAG
and Authelia, and Pi-hole. The repo mirrors what is installed on the server;
`./deploy` installs it.

This README covers bootstrapping a fresh host. Everything else is in
[`docs/`](docs/):

- [docs/deploy.md](docs/deploy.md): the layout, `./deploy`, secrets, and the
  one-time cutover from hand-edited files
- [docs/storage.md](docs/storage.md): DAS power, mounts, mergerfs, the
  Docker stack unit, thermal shutdown, draining disks
- [docs/power.md](docs/power.md): UPS and power loss
- [docs/network.md](docs/network.md): Docker networks, VPN, SWAG, Authelia
- [docs/services.md](docs/services.md): notes per service
- [docs/operations.md](docs/operations.md): runbooks for the utility scripts

## 0. What is specific to the original server

The tracked files describe one machine. On other hardware, or another
domain, change these **in the repo** first (the server must match it):

- **DAS drives**: the filesystem UUIDs and mount lines in
  `host/etc/systemd/system/mount-das.service`, the branch list in
  `mergerfs.service`, the drive ids in `host/etc/smartd.conf`, and
  scrutiny's `devices:` in `stacks/mediaserver/docker-compose.yml` (which
  also lists the original root NVMe). Wrong UUIDs make mount-das use up its
  retries; a missing device makes compose fail.
- **Relay**: `/dev/ttyUSB0` in `mount-das.service` (its `dev-ttyUSB0.device`
  dependency and `--relay-device`).
- **GPU**: jellyfin's `/dev/dri` device. Drop it on a host without one.
- **Domain** `jstarr.me`: SWAG's `URL` and `EMAIL`, FoundryVTT's hostname,
  Memos' URL and cloudflare-ddns' `DOMAINS` in the compose file; the
  cookie domain, access rules, redirect and OIDC URLs in
  `authelia/configuration.yml`; the proxy confs; `ZONE` in `cf-dns`; and
  the notification addresses in the drain-branch units. Changing only
  SWAG's `site-confs/default.conf` does not move the stack to another
  domain.

## 1. Packages

```bash
sudo pacman -S python-pyudev python-pyserial
```

The host also needs Docker with the compose plugin, mergerfs, smartmontools
and NUT, plus `git`, `python` and `openssl`. Start Docker now: the steps
below run containers to generate secrets, and `./deploy` validates with it.

```bash
sudo systemctl enable --now docker.service
```

## 2. Users and groups

Most services run as PUID/PGID or `user:` `1012`, the `media` user, so
create it with that id (or change every `1012` in the compose files):

```bash
sudo groupadd -g 1012 media
sudo useradd -u 1012 -g media media
id media    # uid=1012(media) gid=1012(media)

# ./deploy runs as you (it refuses root): it writes into the stack
# directories through the media group and runs docker commands itself.
sudo usermod -aG media,docker "$USER"   # then log out and back in
```

Several of the separately deployed apps run as `1000:1000` instead (see
[docs/services.md](docs/services.md)).

## 3. Mountpoints

`mount-das.service` mounts the data drives; there are no `/etc/fstab`
entries for them.

```bash
sudo mkdir -p /mnt/00 /mnt/01 /mnt/02 /mnt/05 /mnt/merged
```

These are only the empty mountpoints. The data filesystems themselves are
set up in step 6, once they are mounted.

**Never create anything under `/mnt/merged` while the pool is not mounted**:
the containers' binds rely on those paths being absent then (see
[docs/storage.md](docs/storage.md#the-real-guard-binds-that-fail-when-the-pool-is-absent)).

## 4. Stack directories

```bash
sudo mkdir -p /opt/mediaserver/{radarr,sonarr,bazarr,prowlarr,deluge,heimdall,jellyfin,endlessh,gluetun,foundryvtt,cloudflare-ddns}
sudo mkdir -p /opt/mediaserver/swag/nginx/proxy-confs
sudo mkdir -p /opt/mediaserver/kimai/{data,plugins,mysql}
sudo mkdir -p /opt/pihole/config

# The stack directories belong to media; you write into them through the
# group. ./deploy writes the files it installs as you, so the directories
# it writes into must be group-writable: the stack roots and SWAG's
# proxy-confs (setgid, so new confs stay group media).
sudo chown -R media:media /opt/mediaserver /opt/pihole
sudo chmod 0775 /opt/mediaserver /opt/pihole
sudo chmod 2775 /opt/mediaserver/swag/nginx/proxy-confs

# Authelia's directory: yours, group media (the container runs as media),
# setgid so new files there stay group media.
sudo install -d -o "$USER" -g media -m 2770 /opt/mediaserver/authelia
```

Clone this repo on the server at `~/Source/mediaserver` (the default
`DEPLOY_CLONE`).

## 5. Secrets

Never commit any of these: this is a public repo. Where each secret lives is
listed in [docs/deploy.md](docs/deploy.md#secrets-never-enter-the-repo).

**Compose `.env` files.** They must exist before the compose files are
installed: `./deploy` refuses to install a compose file whose `.env` is
missing.

```bash
install -m 0600 stacks/mediaserver/.env.example /opt/mediaserver/.env
install -m 0600 stacks/pihole/.env.example /opt/pihole/.env
# now replace every YOUR_* value in both files
```

The examples list every variable and the quoting rules. They cover the VPN
login, the Gluetun API key, Kimai's database and admin credentials, the
Healthchecks superuser email, the Fastmail login, the Cloudflare API token
(a *scoped* token with Zone.DNS:Edit + Zone.Zone:Read, not a Global API key)
and the Pi-hole admin password.

On a server that still runs hand-edited compose files with the credentials
pasted in, do not do this: follow the
[cutover procedure](docs/deploy.md#one-time-cutover-from-hand-edited-files)
instead.

**Authelia.** See [docs/network.md](docs/network.md#authelia-forward-auth-and-2fa)
for what each file is. The container runs as `1012:1012`, so every file
here must be group `media` (the setgid directory sees to that) and group
readable; secrets are 0640, nothing is world-readable.

```bash
cd /opt/mediaserver/authelia
install -d -g media -m 2750 secrets oidc
(umask 027
 for f in jwt_secret session_secret storage_encryption_key; do
   openssl rand -hex 64 | tr -d '\n' > "secrets/$f"
 done)

# Authelia reads and rewrites the user database: group media, writable.
install -g media -m 0660 ~/Source/mediaserver/stacks/mediaserver/authelia/users_database.yml.example \
  users_database.yml
# now replace the YOUR_* values (the hash: see docs/network.md)
```

- `smtp_password` (the Fastmail app password) and the `oidc/` files
  (`hmac_secret`, `jwks_rsa.key`, `memos_client_secret.digest`): create
  them under `umask 027` too, so they come out 0640, group media. How to
  generate each is in [docs/network.md](docs/network.md#files).

Authelia refuses to start on any config error, so a mistake fails loudly.

**Other host-only files:**

- `/opt/mediaserver/foundryvtt/secrets.json`: the FoundryVTT credentials.
- `/opt/mediaserver/healthchecks/config/superuser_password`: mode 0600, no
  trailing newline.
- `/opt/mediaserver/austin-calendar/.env` and `/opt/mediaserver/health/.env`:
  from those apps' repos. Compose reads them as `env_file`s, so they must
  exist (empty is enough at first) before `./deploy` validates the compose
  file.
- The Gluetun API key for `update-deluge-port` (the same value as
  `GLUETUN_API_KEY`). The script runs as you, so the file is yours, mode
  0600. The prompt does not echo the key, and it never lands on a command
  line:

  ```bash
  sudo -v
  bash -c 'read -rsp "Gluetun API key: " key && printf "%s\n" "$key"' \
    | sudo install -D -o "$USER" -m 600 /dev/stdin /etc/mediaserver/gluetun-api-key
  ```

- NUT's `upsd.users` and `upsmon.conf`, which hold the upsd password (see
  [docs/power.md](docs/power.md#a-fresh-host)).

## 6. First deploy and first start

```bash
docker network create mediaserver   # shared with the pihole stack
./deploy
```

`./deploy` installs the units, scripts and configs (see
[docs/deploy.md](docs/deploy.md)). On a fresh host it ends with "NOT DONE"
items: the proxy confs wait for swag to run (they are tested with `nginx -t`
inside it), and `mediaserver.service` is not running yet to be reloaded.

Start the services that do not need the pool, then bring the pool up on its
own. Do not enable `mediaserver.service` yet: mount-das starts it as soon
as the DAS is up if it is enabled, before the pool is ready for it.

```bash
sudo systemctl enable --now docker-compose@pihole.service smartd.service nut.target
sudo systemctl start mergerfs.service    # powers the DAS on, mounts branches and pool
mountpoint /mnt/merged                   # must say "/mnt/merged is a mountpoint"
```

Only now, with the pool mounted, prepare the data filesystems. The
containers that mount the pool need `Movies`, `TV` and `Downloads` to exist,
and new filesystems are owned by root:

```bash
sudo chown media:media /mnt/00 /mnt/01 /mnt/02 /mnt/05   # the mounted roots
sudo install -d -o media -g media /mnt/merged/{Movies,TV,Downloads}
# Drives carried over from another host with other ids: also
#   sudo chown -R media:media /mnt/00 /mnt/01 /mnt/02 /mnt/05
```

The compose file builds several images on this host and binds files that
the other repos provide. Put each in place before the stack starts, or
`docker compose up` fails (a missing file bind such as `./ibp/nginx.conf`
is created as an empty directory, which breaks its container):

- `whisker/app`, `austin-calendar/app`, `bookportal/app`: clones of their
  repos;
- `piano-trainer/app`, `health/app`, `radioambulante/site` and
  `radioambulante/conf/default.conf`: copied there by those repos' deploy
  scripts;
- `ibp/backend`, `ibp/frontend` and `ibp/nginx.conf`: the IBP website demo.

See [docs/services.md](docs/services.md) for each. Then enable and start
the stack:

```bash
sudo systemctl enable mount-das.service mergerfs.service mediaserver.service
sudo systemctl start mediaserver.service
```

## 7. After the first start

- **SWAG** gets its certificate by DNS validation, so its first start fails
  to: it only writes its config tree. Put the scoped Cloudflare token in
  `/opt/mediaserver/swag/dns-conf/cloudflare.ini` (the
  `dns_cloudflare_api_token` line; `sudoedit`, the file is media's), then
  `docker restart swag` and watch `docker logs -f swag` until it reports
  the server ready. See the
  [SWAG documentation](https://docs.linuxserver.io/general/swag/).
- Run `./deploy` again: with swag up it installs and tests the proxy confs.
- Create a DNS record for each subdomain: `cf-dns add <name>`. The default
  target, `home.jstarr.me`, must already point at this server
  (cloudflare-ddns keeps only `jstarr.me` itself up to date): check with
  `cf-dns list`.
- **Deluge scripts**: create the venv they need inside the container, then
  `./deploy` copies the scripts in:

  ```bash
  docker exec deluge python3 -m venv /config/venv
  docker exec deluge /config/venv/bin/pip install deluge-client
  ./deploy
  ```

- `./deploy --diff` should now exit 0.
