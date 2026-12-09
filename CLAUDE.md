# CLAUDE.md

Guidance for Claude Code (claude.ai/code) in this repository.

## What this repo is

Configuration and tools for a Docker-based media server on Arch Linux
(`jstarr-beelink`): a DAS powered through a USB relay, pooled with mergerfs
at `/mnt/merged`, a Docker Compose stack behind SWAG and Authelia, and
Pi-hole. The repo is a verbatim mirror of what is installed on the server.

## Layout: every file has one destination

| Repo path | Installed at |
|---|---|
| `stacks/mediaserver/` | `/opt/mediaserver/` (`docker-compose.yml` keeps its name) |
| `stacks/pihole/` | `/opt/pihole/` |
| `host/` | `/` (`host/etc/systemd/system/`, `host/etc/smartd.conf`, `host/etc/nut/`, `host/usr/local/bin/`) |
| `containers/deluge/usr/local/bin/` | `docker cp` into the deluge container |
| `deploy` | not deployed: the deploy script |
| `tools/` | not deployed: one-time migration helpers |
| `docs/`, `tests/` | not deployed |

Every tracked file under `stacks/`, `host/` and `containers/` is installed
byte-for-byte at the same relative path, **except `*.example` files, which
are never deployed**. No hand edits on the server: change the repo, then
deploy. Comments in installed files name host paths (`/etc/smartd.conf`),
not repo paths.

## Deploying

```bash
./deploy --diff   # how the server differs (secrets masked); exit 1 on drift
./deploy          # validate, install, run only the follow-ups the changes need
```

From the workstation it needs a clean tree with `HEAD` = `origin/main`, and
runs itself on the server over ssh, after fast-forwarding the server clone
(`--diff` too: it changes no installed file, but it does update the clone). Details, follow-ups, backups and the
one-time secrets cutover: [docs/deploy.md](docs/deploy.md). Tests:
`python -m pytest tests/`.

## Never

- **Never restart `mount-das.service`** (or have tooling start/stop/restart
  `mount-das`, `mergerfs` or `mediaserver`): restarting mount-das
  power-cycles the DAS. A changed unit needs only `daemon-reload`.
- **Never start, restart or reload `mediaserver.service` during a
  drain-branch window, or while `/var/lib/drain-branch/needs-recovery` or
  `/run/drain-branch.stopped` exists**: a drain run keeps the pool
  containers stopped while files move (or after a batch it could not roll
  back). The reload refuses in those cases; start and restart are not
  guarded.
- **Never `mkdir` under `/mnt/merged` while the pool is unmounted.** The
  five containers that mount the pool (deluge radarr sonarr bazarr jellyfin)
  use long-form binds with `create_host_path: false`; with the pool absent
  their sources do not exist and dockerd refuses to start them. Any new pool
  mount must use the same syntax.
- **Never give a media-stack container `restart: unless-stopped` or
  `always`**: dockerd would start it at boot whether or not the pool is
  mounted. Use `restart: on-failure`; `mediaserver.service` is meant to be
  the only thing that starts the stack. It is not quite: after a hard power
  loss dockerd counts the containers as failed and `on-failure` restarts
  them at boot, before the pool is up (and mount-das restarts an existing
  scrutiny container). The bind guard above is what actually protects the
  pool, so never weaken it on the strength of the restart policy.
- Never order `docker.service` after the DAS chain (`After=`/`Wants=` on
  mergerfs): it protects nothing, pihole must run with the DAS down, and
  combined with a docker call in mount-das it deadlocks boot. Keep
  `mount-das.service`'s docker call guarded by `systemctl is-active
  docker.service`.
- Never drop `cache.files=partial` from mergerfs (Deluge uses mmap), and
  keep the `epmfs` create policy (hardlinks), `mspmfs` only while draining.
- Never add `/etc/fstab` entries for `/mnt/0X`; never prefix mount-das's
  mounts with `-` (a failed mount must fail the unit). Keep its stop
  sequence gated: a failed unmount must stop it before the relay opens, so
  the DAS keeps power rather than being cut from under a live filesystem.
- Keep the explicit start timeouts: `TimeoutStartSec=300` on mount-das (the
  DAS spin-up budget) and `1800` on mediaserver (`docker compose pull`).
  The 90 s default kills both mid-start.
- Keep the root NVMe listed **before** the `DEFAULT` line in `smartd.conf`:
  after it, the NVMe would inherit the DAS thermal-shutdown hook.
- **Authelia is the only gate for Radarr, Sonarr, Prowlarr, Bazarr and the
  IBP demo** (their own logins are off or absent). Never remove the
  Authelia includes from their proxy confs or publish their ports. Edit the
  \*arr apps' own settings only with the container stopped: they rewrite
  their config on shutdown. Do not put Jellyfin or FoundryVTT behind
  Authelia (their clients cannot follow the redirect).
- Keep Authelia's `server.address` path prefix `/authelia`: SWAG's stock
  `authelia-server.conf`/`authelia-location.conf` snippets require it.
- Keep the Authelia forward auth on Memos' SignIn endpoints in
  `notes.subdomain.conf`: Memos exempts admins from "disallow password
  auth", so without it the admin password login stays open.
- Never write a double brace in a comment in `authelia/configuration.yml`
  (the template filter parses comments). Never replace Authelia's
  `storage_encryption_key`.
- **When removing Deluge torrents, filter on a column, never the whole
  line** (`awk -F'\t' '$6 ~ /not registered/'`, not `grep`): a torrent
  whose *name* contains "not registered" would otherwise match and lose its
  data. Preview with
  `--dry-run` first. Never use `mergerfs-hardlink-downloads --no-verify`.
- **This is a public repo: never commit a real credential or token, and no
  new real email address.** Secrets live only on the server (`.env` files,
  Authelia secret files, and others listed in
  [docs/deploy.md](docs/deploy.md)); the repo holds `${VAR}` references and
  `YOUR_*` placeholders in `*.example` files. The installed files do carry
  the owner's own addresses on the server's domain (drain-branch's
  recipient, SMTP login and sender; Authelia's and Healthchecks' senders;
  SWAG's certificate contact), because they are installed byte-for-byte;
  changing one means changing the tracked file. Never add another real
  address: the other logins and addresses live in `.env`.
- Keep scrutiny's `devices:` list in the compose file in sync with
  `host/etc/smartd.conf` when drives change.

## Where to read more

- [docs/storage.md](docs/storage.md): DAS power and mounts, mergerfs,
  `mediaserver.service`, restart policy and bind guard, thermal shutdown,
  drain-branch, drive history and incidents
- [docs/power.md](docs/power.md): UPS (NUT), shutdown and killpower
- [docs/network.md](docs/network.md): Docker networks, Gluetun VPN, SWAG
  proxy confs, Authelia and OIDC
- [docs/services.md](docs/services.md): one section per service
- [docs/operations.md](docs/operations.md): runbooks for `relay`,
  `await-block-devices`, `cf-dns`, `update-deluge-port`, the Deluge
  scripts, `mergerfs-hardlink-downloads`, `rebalance-branches`
- [docs/deploy.md](docs/deploy.md): `./deploy`, secrets, cutover
- [README.md](README.md): bootstrapping a fresh host
