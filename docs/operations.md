# Operations: day-to-day commands and the utility scripts

Runbooks for the server. Host scripts live in `host/usr/local/bin/` and are
installed to `/usr/local/bin/` by `./deploy`; the Deluge scripts live in
`containers/deluge/usr/local/bin/` and are copied into the deluge container.
For the storage chain itself (DAS, thermal shutdown, drain-branch) see
[storage.md](storage.md).

## Services and logs

```bash
# Status of the whole storage/stack chain
sudo systemctl status mount-das.service mergerfs.service mediaserver.service

# Restart the media containers (never restart mount-das: it power-cycles the
# DAS). Not during a drain-branch window, and not while
# /var/lib/drain-branch/needs-recovery or /run/drain-branch.stopped exists:
# the restart is unguarded and brings back containers a drain stopped.
sudo systemctl restart mediaserver.service

# Logs
cd /opt/mediaserver && docker compose logs -f [service_name]
```

- Most images are on `:latest` and are pulled on every start of
  `mediaserver.service`. If something breaks after a reboot, suspect an
  image bump first.
- To reclaim disk, `docker image prune` removes dangling images (`-a`: every
  image no container uses). Avoid `docker system prune` and `docker
  container prune`: they delete stopped containers, including the ones a
  drain-branch run stopped and its `--restore` expects to restart, and with
  both stacks down `system prune` also deletes the shared `mediaserver`
  network, which `docker-compose@pihole.service` cannot start without.
- Changing a compose file, unit, proxy conf or script: edit the repo and run
  `./deploy` (see [deploy.md](deploy.md)). Do not edit files on the server.

## relay

Opens or closes the DAS power relay over serial (pyserial). Commands:
`open` (power off), `close` (power on), `test`.

```bash
/usr/local/bin/relay /dev/ttyUSB0 test
```

Do not open the relay while the pool is mounted; `mount-das.service` does it
on stop, after the branches are unmounted.

## await-block-devices

Waits for block devices to appear, by filesystem UUID (pyudev; a monotonic
deadline and one udev enumeration per poll). `mount-das.service` runs it
with `--relay-device /dev/ttyUSB0 --timeout 180`.

```bash
/usr/local/bin/await-block-devices <uuid> --timeout 30
```

## cf-dns

Manages DNS records in the Cloudflare zone `jstarr.me`.

```bash
cf-dns list
cf-dns add <name> [target]   # CNAME <name>.jstarr.me -> target
```

`add` creates a DNS-only CNAME to `home.jstarr.me` by default; run it
whenever a new SWAG subdomain needs a record. It refuses to overwrite an
existing record. That default target must itself already point at the
server: cloudflare-ddns keeps only `jstarr.me` up to date, so check
`home.jstarr.me` in `cf-dns list` on a new zone or server. The zone is
fixed in the script (`ZONE`).

The scoped API token (Zone.DNS:Edit + Zone.Zone:Read) is read from, in
order:

1. `$CLOUDFLARE_API_TOKEN`;
2. the Bitwarden item `dash.cloudflare.com`, hidden field `dns-edit-token`,
   only when the `bw-session` helper and `bw` are installed and the vault is
   already unlocked (it never prompts; otherwise this step is skipped);
3. `/etc/mediaserver/cloudflare-api-token` (skipped if unreadable or empty);
4. `CLOUDFLARE_API_TOKEN` in `/opt/mediaserver/.env` (the same token the
   cloudflare-ddns service uses).

The token never appears on a command line or in output.

## update-deluge-port

Reads the forwarded port from Gluetun and sets it as Deluge's listen port.
PIA changes the forwarded port on every VPN reconnect and **nothing
schedules this script**, so run it after a reconnect, or Deluge keeps
announcing a dead port.

- The Gluetun API key comes from `$GLUETUN_API_KEY`, or the file named by
  `$GLUETUN_API_KEY_FILE` (default `/etc/mediaserver/gluetun-api-key`, mode
  0600, **owned by the user who runs the script**: it says so if it cannot
  read the file). Only the whitespace around the key is dropped. It is the
  same value as `GLUETUN_API_KEY` in `/opt/mediaserver/.env`; if you rotate
  it, change both and recreate gluetun (see
  [deploy.md](deploy.md#changing-a-secret)).
- The Deluge daemon password is read inside the container from
  `/config/auth`.
- Neither is on the script's command line or the `docker` commands it
  runs, and the key reaches the gluetun container over stdin. Inside the
  containers they do become arguments for a moment (`wget --header` in
  gluetun, `deluge-console -P` in deluge), and container processes are
  host processes, so a local user running `ps` at that moment could see
  them.

## Deluge management scripts

`deluge-list-torrents`, `deluge-remove-torrent` and `deluge-update-tracker`
run **inside** the deluge container via `docker exec`. They talk to the
Deluge daemon over RPC with `/config/venv/bin/python3` (a venv in the
container's config volume with `deluge-client` installed; see the README for
creating it) and read the daemon credentials from `/config/auth`.

`./deploy` copies them into the container when they differ. They live in the
container's filesystem, not a volume, so a recreated container (an image
update, a compose change) loses them: `./deploy --diff` then shows them as
`new`, and `./deploy` puts them back.

- `deluge-list-torrents`: all torrents as TSV, columns
  `1=hash 2=name 3=size 4=label 5=tracker 6=tracker_status`.
- `deluge-remove-torrent`: removes torrents **and their data**; reads hashes
  from stdin, one per line. It validates every hash as 40 hex characters,
  resolves names, prints what it will delete, and aborts the whole batch if
  any hash is unknown (a hash that does not resolve usually means the filter
  was wrong). `--dry-run` previews; `--yes` is required to delete, because
  stdin is the hash list and there is no terminal left to prompt on.
- `deluge-update-tracker`: forces a tracker re-announce; reads hashes from
  stdin.

**Filter on a column, never the whole line.** `grep "not registered"` also
matches a torrent whose *name* contains "not registered", which then gets
its data deleted.

```bash
# List all torrents
docker exec deluge deluge-list-torrents

# Preview first: removal is irreversible
docker exec deluge deluge-list-torrents | awk -F'\t' '$6 ~ /not registered/' | cut -f1 \
  | docker exec -i deluge deluge-remove-torrent --dry-run

# Remove unregistered torrents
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

## mergerfs-hardlink-downloads

Finds files duplicated between `/mnt/merged/Downloads` and the media library
(Movies/TV) and replaces the media copies with hardlinks to the Downloads
copy, moving files to the same branch if needed. It de-duplicates copies
made before hardlinks were set up (see
[storage.md](storage.md#2-mergerfsservice-one-pool-at-mntmerged)).

Candidates are shortlisted by size and then **compared byte-for-byte**
before anything is touched; size alone is not a match. `--fast-verify`
compares only the head, the tail and sampled blocks (about 24 MB per file)
instead: two same-size files that differ only outside the samples would be
taken for identical. Use the default full comparison unless you accept
that.

Safety behaviour:

- Refuses `--execute` while `mediaserver.service` is active (`--force`
  overrides).
- Skips pairs that are already the same inode, and reports them separately
  so the dry run's savings figure is honest.
- Skips any path present on more than one branch (removing one copy would
  expose a stale duplicate).
- Verifies each new link with `os.path.samefile` before deleting the old
  copy.
- Per-pair error handling: a failure is reported and the run continues,
  ending with a summary and a non-zero exit.
- Branches come from mergerfs' own `user.mergerfs.srcmounts`, with no
  fallback: it refuses to run unless `/mnt/merged` is mounted.

```bash
# Dry run (safe, default)
mergerfs-hardlink-downloads

# Execute: stop the stack first (mergerfs stays mounted: it needs the pool),
# run it as root (the library directories are media's and not
# group-writable), fix ownership after
sudo systemctl stop mediaserver.service
sudo mergerfs-hardlink-downloads --execute
sudo chown -R media:media /mnt/00 /mnt/01 /mnt/02 /mnt/05
sudo systemctl start mediaserver.service

# Clean up leftover .hlnk_tmp files from an interrupted run
sudo mergerfs-hardlink-downloads --clean-tmp
```

`--no-verify` restores the old size-only matching. **Do not use it**: two
different files of identical size would silently overwrite each other.

## drain-branch

Empties a retiring branch onto the rest of the pool over several nights.
Fully described in [storage.md](storage.md#5-drain-branch-retiring-a-disk).

```bash
drain-branch /mnt/0X -v                  # dry-run plan
journalctl -u drain-branch.service       # nightly progress
```

## rebalance-branches

Not installed on the host: it is rarely needed, so run it from the clone as
`tools/rebalance-branches`. Works on the branches directly, in two modes. Both scan the top-level items
of `Movies`, `TV`, `Downloads` and `Music` on each branch.

- **Rebalance** (`--sources <branches> --target <branch>`): moves whole
  items (`Movies/<dir>`, `TV/<dir>`, `Downloads/<item>`, `Music/<item>`)
  from the sources to the target until every branch is at roughly the same
  percent used.
- **Consolidate** (`--consolidate --sources <every branch>`): merges each
  item that is split across branches onto the branch holding most of it. A
  fragment file identical to the copy already there is deleted from the
  source (that is the stale-duplicate cleanup; identical is judged by
  sampled blocks, after path, name and size already match); a group with
  any differing collision is skipped.

Items joined by hardlinks move together in one `rsync -aHAX` run; a group
whose links cannot all be accounted for, or (rebalance) with any item
already on the target, is skipped. A no-op `rsync -aHAXn` verify pass must
report nothing before any source is deleted, and free space on the target
is checked before each group. Nothing schedules it.

Dry run by default. `--execute` needs root, `mediaserver.service`
stopped, `/mnt/merged` **unmounted** and every named branch mounted; it
refuses otherwise. Stopping `mergerfs.service` does all three (the stack
stops with it, and the branches stay mounted by `mount-das.service`):

```bash
cd ~/Source/mediaserver
tools/rebalance-branches --sources /mnt/00 /mnt/01 --target /mnt/05     # dry run
sudo systemctl stop mergerfs.service
sudo tools/rebalance-branches --sources /mnt/00 /mnt/01 --target /mnt/05 --execute
sudo systemctl start mediaserver.service     # brings mergerfs back too
```

## UPS

Force a full shutdown test (power-cycles everything, DAS included):
`sudo upsmon -c fsd`. See [power.md](power.md).
