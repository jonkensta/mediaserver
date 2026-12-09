# Media Center Configuration

This repo contains the rough steps that I used to create my media center using docker.

## Groups, Files, Folders

Create a user and group for each docker container:

```bash
sudo useradd media
```

The data drives (currently four, `/mnt/00` through `/mnt/02` plus `/mnt/05`) are mounted by `mount-das.service` and combined using mergerfs:

```bash
cd /mnt
sudo mkdir -p 00 01 02 03 04 05 06 07 merged
sudo chown -R media:media 00 01 02 03 04 05 06 07 merged
```

Set the `PUID` and `PGID` given by `id media` as the environment variables used within the `docker-compose.yml`.
The compose files currently hardcode `1012` for both.
There might be a less manual way to set the user, but I haven't gotten anything else to work.

Create the config folders for each service:

```bash
# Create directories for services
sudo mkdir -p /opt/mediaserver/{radarr,sonarr,bazarr,prowlarr,deluge,heimdall,jellyfin,endlessh,gluetun,foundryvtt,cloudflare-ddns,swag}
sudo mkdir -p /opt/mediaserver/kimai/{data,plugins,mysql}
sudo mkdir -p /opt/pihole/config

# Set permissions. The stack directories belong to media; you write into
# them through the group, because ./deploy runs as your own user (it
# refuses root) and creates the .env files and stack files there.
sudo chown -R media:media /opt/mediaserver
sudo chown -R media:media /opt/pihole
sudo chmod 0775 /opt/mediaserver /opt/pihole
sudo usermod -aG media "$USER"   # then log out and back in
# Authelia's directory: yours, group media (the container runs as media),
# setgid so new files there stay group media.
sudo install -d -o "$USER" -g media -m 2770 /opt/mediaserver/authelia
```

Do not copy the compose files yet. They read their credentials from a `.env`
beside them, which must exist first: see [Credentials](#credentials). On a
host that still runs hand-edited compose files with the credentials pasted in,
run `tools/migrate-secrets` **before** anything replaces those files, or the
credentials in them are lost. Then install the compose files (and everything
else under `stacks/` and `host/`) with `./deploy`, which refuses to install a
compose file whose `.env` is missing.

## Utility Scripts

Install the host utility scripts to `/usr/local/bin`:

```bash
sudo install -m755 host/usr/local/bin/relay /usr/local/bin/
sudo install -m755 host/usr/local/bin/await-block-devices /usr/local/bin/
sudo install -m755 host/usr/local/bin/update-deluge-port /usr/local/bin/
sudo install -m755 host/usr/local/bin/mergerfs-hardlink-downloads /usr/local/bin/
```

Install required dependencies:

```bash
sudo pacman -S python-pyudev python-pyserial
```

`update-deluge-port` needs the Gluetun API key out-of-band (never in this repo):

```bash
sudo install -Dm600 /dev/stdin /etc/mediaserver/gluetun-api-key <<< 'your-gluetun-api-key'
```

The three `deluge-*` scripts run *inside* the deluge container and need
`deluge-client` in a venv at `/config/venv`:

```bash
docker exec deluge python3 -m venv /config/venv
docker exec deluge /config/venv/bin/pip install deluge-client
for s in deluge-list-torrents deluge-remove-torrent deluge-update-tracker; do
  docker cp "containers/deluge/usr/local/bin/$s" "deluge:/usr/local/bin/$s"
done
```

## Service Files

Install and enable the systemd service files in dependency order:

Create the external docker network first, or `mediaserver.service` will fail to start:

```bash
docker network create mediaserver
```

```bash
sudo cp host/etc/systemd/system/mount-das.service /etc/systemd/system/
sudo cp host/etc/systemd/system/mergerfs.service /etc/systemd/system/
sudo cp host/etc/systemd/system/mediaserver.service /etc/systemd/system/

# Keeps dockerd from auto-starting `restart: unless-stopped` containers before
# the pool is mounted - see the note below.
sudo install -Dm644 systemd/docker.service.d/after-mergerfs.conf \
  /etc/systemd/system/docker.service.d/after-mergerfs.conf

sudo systemctl daemon-reload
sudo systemctl enable mount-das.service mergerfs.service mediaserver.service
```

The service dependency chain is:
1. `mount-das.service` - Powers on the DAS using a USB relay and mounts all drives
2. `mergerfs.service` - Creates a merged view of all drives at `/mnt/merged`
3. `mediaserver.service` - Starts the main Docker containers.

The docker drop-in matters because containers are declared `restart: unless-stopped`.
dockerd starts them by itself at boot, independently of `mediaserver.service`, and
it is ready in seconds while the DAS can take minutes. Without the drop-in the
containers bind-mount `/mnt/merged` while it is still an empty directory on the
root filesystem.

The `pihole` service is now managed separately. It can be enabled and started using a systemd template service. For instructions on creating the necessary template file, see the [Arch Linux Wiki](https://wiki.archlinux.org/title/Docker#Start_Docker_Compose_projects_on_boot).

```bash
sudo systemctl enable --now docker-compose@pihole
```

## Configuration

### FoundryVTT Secrets

Create the FoundryVTT secrets file before starting the services:

```bash
sudo mkdir -p /opt/mediaserver/foundryvtt
# Create the secrets.json file with your FoundryVTT credentials
sudo nano /opt/mediaserver/foundryvtt/secrets.json
```

### Credentials

The compose files hold no credentials: they read `${VAR}` from a `.env`
beside them on the host (`/opt/mediaserver/.env`, `/opt/pihole/.env`, mode
0600). Create these before the compose files are installed or any stack is
started. On a fresh host, copy `stacks/mediaserver/.env.example` and
`stacks/pihole/.env.example` there and fill them in. On a host still running
the old hand-edited compose files, run `tools/migrate-secrets` on the host
first, while those files still hold the values; it writes the `.env` files and
the Authelia secret files, and leaves the compose files alone. They cover:
- PiHole admin password (`PIHOLE_PASSWORD`, set as `FTLCONF_webserver_api_password`)
- VPN credentials (`OPENVPN_USER`, `OPENVPN_PASSWORD`)
- Gluetun control-server API key (`GLUETUN_API_KEY`) — the
  same key must go in `/etc/mediaserver/gluetun-api-key` for `update-deluge-port`
- Cloudflare API token (`CLOUDFLARE_API_TOKEN`) — a *scoped* token with
  Zone.DNS:Edit + Zone.Zone:Read on the zone, not a Global API key
- Kimai database/admin credentials and email addresses

Never commit a real `.env` (`.gitignore` excludes them); this is a public repo.

### SWAG Reverse Proxy

SWAG (Secure Web Application Gateway) provides reverse proxy and SSL termination for the services. Configuration requires several steps:

1. **Update domain in site configuration**:
   ```bash
   # Edit the default site configuration
   sudo nano /opt/mediaserver/swag/nginx/site-confs/default.conf
   # Update all domain references to match your domain
   ```

2. **Enable proxy configurations for each service**:
   ```bash
   cd /opt/mediaserver/swag/nginx/proxy-confs
   # Copy sample configs for each service you want to proxy
   sudo cp bazarr.subdomain.conf.sample bazarr.subdomain.conf
   sudo cp deluge.subdomain.conf.sample deluge.subdomain.conf
   sudo cp foundryvtt.subdomain.conf.sample foundryvtt.subdomain.conf
   sudo cp heimdall.subdomain.conf.sample heimdall.subdomain.conf
   sudo cp jellyfin.subdomain.conf.sample jellyfin.subdomain.conf
   sudo cp pihole.subdomain.conf.sample pihole.subdomain.conf
   sudo cp prowlarr.subdomain.conf.sample prowlarr.subdomain.conf
   sudo cp radarr.subdomain.conf.sample radarr.subdomain.conf
   sudo cp sonarr.subdomain.conf.sample sonarr.subdomain.conf
   ```

3. **Special configuration for Deluge**:
   Since Deluge uses Gluetun's network interface, edit `deluge.subdomain.conf` and change the `upstream_app` from `deluge` to `gluetun`:
   ```nginx
   set $upstream_app gluetun;
   ```

4. **Kimai**:
   Do not copy the sample — use the conf from this repo, which sets
   `upstream_port` to 8001 (the `kimai/kimai2:apache` image listens on 8001,
   not 80 as the SWAG sample assumes):
   ```bash
   sudo cp stacks/mediaserver/swag/nginx/proxy-confs/kimai.subdomain.conf /opt/mediaserver/swag/nginx/proxy-confs/
   docker exec swag nginx -s reload
   ```

See the [SWAG documentation](https://docs.linuxserver.io/general/swag/) for more details.

## Connecting Services

There are two networks:

- `mediaserver` — the backend. All the application containers, plus `pihole`
  from the other compose file. Created out-of-band (see the service-files step)
  because two compose projects share it.
- `frontend` — the internet-facing tier: `swag` and `endlessh`. Managed by
  compose itself, no manual step.

`swag` is the only container on both, so it terminates TLS on `frontend` and
proxies through to the backend. `endlessh` is frontend-only and therefore cannot
reach Deluge's RPC port, the \*arr APIs, or Gluetun's control server.

For any non-hostmode service, they can talk to each other using the container name as a DNS name.

This limits blast radius but is not authentication: any proxy-conf you enable
without auth still publishes that admin UI to the internet.

## Notes

- `deluge` uses `mmap`, so it's important to keep `cache.files=partial` enabled using `mergerfs`.
- You can run `docker system prune` to clean any unused networks, volumes, or containers.
- Most images are on `:latest` and `mediaserver.service` runs `docker compose pull`
  on every start, so a reboot can deploy a new major version unattended. This is
  a deliberate choice; if something breaks after a reboot, suspect an image bump
  first and check `docker compose logs`.
- The data drives are mounted by `mount-das.service`, **not** `/etc/fstab`. Don't
  add fstab entries for `/mnt/00`–`/mnt/07`; two owners of the same mountpoints
  is how you end up with a half-mounted pool that still looks healthy.
- Hardlinks **are** enabled in `radarr`/`sonarr`. `mergerfs` uses the `epmfs`
  create policy so new files land on the same branch as their parent directory,
  which is what makes hardlinks work across the pool. `host/usr/local/bin/mergerfs-hardlink-downloads`
  retroactively de-duplicates copies made before this was set up.
- The `mount-das.service` will automatically retry mounting the DAS by power cycling it via the USB relay if it fails to mount: a failed start runs `ExecStopPost`, which opens the relay (power off), and the `Restart=on-failure` attempt 60s later closes it again (power on).
- PIA hands out a new forwarded port on every VPN reconnect. Nothing schedules
  `update-deluge-port`, so run it after a reconnect or Deluge keeps announcing a
  dead port.
