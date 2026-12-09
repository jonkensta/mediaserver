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

## 1. Packages

```bash
sudo pacman -S python-pyudev python-pyserial
```

The host also needs Docker with the compose plugin, mergerfs, smartmontools
and NUT, plus `git` and `python` for `./deploy`.

## 2. Users and groups

The compose files hardcode PUID/PGID `1012` for the `media` user, so create
it with that id (or change every `PUID`/`PGID`/`user:` in the compose files):

```bash
sudo groupadd -g 1012 media
sudo useradd -u 1012 -g media media
id media    # uid=1012(media) gid=1012(media)

# ./deploy runs as you (it refuses root): it writes into the stack
# directories through the media group and runs docker commands itself.
sudo usermod -aG media,docker "$USER"   # then log out and back in
```

## 3. Mountpoints

`mount-das.service` mounts the data drives; there are no `/etc/fstab`
entries for them.

```bash
sudo mkdir -p /mnt/00 /mnt/01 /mnt/02 /mnt/05 /mnt/merged
sudo chown media:media /mnt/00 /mnt/01 /mnt/02 /mnt/05 /mnt/merged
```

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
for what each file is.

- Create `/opt/mediaserver/authelia/secrets/` (mode 0750, group media)
  holding `jwt_secret`, `session_secret` and `storage_encryption_key`, each
  a random value from
  `docker run --rm authelia/authelia:4.39 authelia crypto rand --length 64`.
- Create `smtp_password` (the Fastmail app password) and the `oidc/` files
  (`hmac_secret`, `jwks_rsa.key`, `memos_client_secret.digest`).
- Every secret file is mode 0640, group media.
- Create `users_database.yml` from
  `stacks/mediaserver/authelia/users_database.yml.example`.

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

- `/etc/nut/upsmon.conf` with its additions (see
  [docs/power.md](docs/power.md#upsmonconf-is-not-in-the-repo)).

## 6. First deploy

```bash
sudo systemctl enable --now docker.service
docker network create mediaserver   # shared with the pihole stack
./deploy
```

`./deploy` installs the units, scripts and configs (see
[docs/deploy.md](docs/deploy.md)). On a fresh host it ends with "NOT DONE"
items: the proxy confs wait for swag to run (they are tested with `nginx -t`
inside it), and `mediaserver.service` is not running yet to be reloaded.

Enable the services and start the stack. Starting `mediaserver.service`
pulls in mergerfs and mount-das, which powers the DAS on.

```bash
sudo systemctl enable mount-das.service mergerfs.service mediaserver.service
sudo systemctl enable --now docker-compose@pihole.service smartd.service nut.target
sudo systemctl start mediaserver.service
```

## 7. After the first start

- **SWAG**: set your domain in
  `/opt/mediaserver/swag/nginx/site-confs/default.conf`, and the Cloudflare
  credentials for DNS validation in `/opt/mediaserver/swag/dns-conf/cloudflare.ini`.
  See the [SWAG documentation](https://docs.linuxserver.io/general/swag/).
- Run `./deploy` again: with swag up it installs and tests the proxy confs.
- Create a DNS record for each subdomain: `cf-dns add <name>`.
- **Deluge scripts**: create the venv they need inside the container, then
  `./deploy` copies the scripts in:

  ```bash
  docker exec deluge python3 -m venv /config/venv
  docker exec deluge /config/venv/bin/pip install deluge-client
  ./deploy
  ```

- `./deploy --diff` should now exit 0.
