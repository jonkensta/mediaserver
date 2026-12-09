# Storage: the DAS chain, thermal protection and draining branches

The media library lives on a DAS (direct-attached storage enclosure) whose
power is switched by a USB relay. Three systemd units bring it up in order,
smartd watches its temperature, and `drain-branch` empties disks that are
being retired. All unit files are in `host/etc/systemd/system/`, installed to
`/etc/systemd/system/` by `./deploy` (see [deploy.md](deploy.md)).

```
mount-das.service  ->  mergerfs.service  ->  mediaserver.service
 (relay on, wait,       (/mnt/merged)         (docker compose, /opt/mediaserver)
  mount /mnt/0X)
```

Check the whole chain with:

```bash
sudo systemctl status mount-das.service mergerfs.service mediaserver.service
```

**Never restart `mount-das.service` from tooling or as part of a routine
deploy: restarting it power-cycles the enclosure.** A changed unit file only
needs `systemctl daemon-reload`, which `./deploy` runs.

## 1. mount-das.service: power and mounts

- Powers the DAS through the USB relay at `/dev/ttyUSB0`
  (`/usr/local/bin/relay`, pyserial) and waits for all 4 data drives, by
  filesystem UUID, with `/usr/local/bin/await-block-devices` (pyudev;
  `--relay-device /dev/ttyUSB0 --timeout 180`).
- Mounts them at `/mnt/00`, `/mnt/01`, `/mnt/02` and `/mnt/05` (`noatime`).
  Each mount line is guarded with `mountpoint -q`, so it is idempotent
  across retries.
- The data drives are mounted by this unit, **not** `/etc/fstab`. Do not add
  fstab entries for `/mnt/00`-`/mnt/07`: two owners of the same mountpoints
  is how you end up with a half-mounted pool that still looks healthy.
- **Mount failures are fatal.** The mounts are not prefixed with `-`: a
  failed mount fails the unit, so `Restart=on-failure` power-cycles the DAS,
  instead of leaving a silently degraded pool that looks healthy.
- **Retry by power cycle.** A failed start runs `ExecStopPost`, which opens
  the relay (power off); the `Restart=on-failure` attempt 60 s later
  (`RestartSec=60`) closes it again (power on). At most 5 attempts in 30
  minutes (`StartLimitBurst=5`, `StartLimitIntervalSec=30min`).
- **Unmounts on stop are gated.** `ExecStopPost` unmounts only what is
  mounted, but fails on a busy or failed unmount; that aborts the remaining
  `ExecStopPost` lines, so the relay is not opened and the DAS keeps power
  rather than being cut out from under a live filesystem.
- `TimeoutStartSec=300`. The systemd default of 90 s is shorter than the
  DAS spin-up budget (`await-block-devices --timeout 180`).
- After a successful start it also:
  - reloads smartd (`try-reload-or-restart`), so drives absent at smartd's
    startup get registered (see [Thermal protection](#4-thermal-protection));
  - restarts the `scrutiny` container, so it picks up the re-enumerated
    device nodes (see [services.md](services.md#scrutiny)). This is guarded
    with `systemctl is-active docker.service` and only runs if the
    container exists: at boot the docker CLI would otherwise socket-activate
    dockerd, and any ordering of docker after the DAS chain turns that into
    a deadlock until `TimeoutStartSec`;
  - starts `mediaserver.service` with `--no-block` if it is enabled. A retry
    by `Restart=on-failure` re-runs only this unit; without this line, when
    the DAS missed the boot-time window, the boot jobs for mergerfs and
    mediaserver failed with result `dependency` and nothing re-queued them,
    so the stack stayed down after every slow boot.

### Drive history

- 4-drive layout since 2026-10. `/mnt/06` is retired: the two failed 4 TB
  HGSTs (old `/mnt/05` and `/mnt/06`) are gone, and a 12 TB WD (WD120EMFZ)
  took the `/mnt/05` slot (2026-08).
- `/mnt/07`, `/mnt/04` and `/mnt/03`, 4 TB 7200 rpm drives (the hot ones),
  were drained with `drain-branch` and pulled on 2026-10-13, 2026-10-19 and
  2026-10-23.
- When drives change, update together: the UUIDs and mount lines in
  `mount-das.service`, the branch list in `mergerfs.service`, the drive list
  in `host/etc/smartd.conf`, and scrutiny's `devices:` list in
  `stacks/mediaserver/docker-compose.yml`.

### The power supply is suspect

Cold starts often need several relay attempts before all drives appear: the
drives drop about 3 s after power-on, at spin-up. Seen 2026-10-11 (4 tries)
and 2026-10-13 (3 tries). The retry loop above absorbs this.

## 2. mergerfs.service: one pool at /mnt/merged

- `Requires=`/`After=mount-das.service`.
- Merges the branches `/mnt/00:/mnt/01:/mnt/02:/mnt/05` into `/mnt/merged`.
- `cache.files=partial` is **required**: Deluge uses `mmap`, which needs it.
- Create policy `category.create=epmfs` (existing path, most free space): new
  files land on the branch that already holds their parent directory. That
  is what makes hardlinks work across the pool, and Radarr and Sonarr do use
  hardlinks. Use `mspmfs` (falls back to the nearest existing parent) while
  a branch is NC (no-create) for `drain-branch`.
- `ExecStartPost` waits until `/mnt/merged` is actually a mountpoint before
  dependants start (with `Type=simple` systemd would otherwise consider the
  unit started the moment it forks).
- `ExecStop` is `fusermount -u`, not a lazy `-uz`: a lazy unmount detaches
  while file descriptors are still open, leaving a stray FUSE process holding
  the branches, and mount-das's unmounts then fail.
- No parity: the data can be re-downloaded, so there is no snapraid or
  parity drive.
- `mergerfs-hardlink-downloads` retroactively de-duplicates copies made
  before hardlinks were set up (see [operations.md](operations.md)).

## 3. mediaserver.service: the Docker stack

- Runs `docker compose` in `/opt/mediaserver` (the compose file is
  `stacks/mediaserver/docker-compose.yml` in the repo). `ExecStart` is
  `docker compose up --remove-orphans` in the foreground; `ExecStop` is
  `docker compose down`.
- `BindsTo=mergerfs.service` (stronger than `Requires=`): if the pool goes
  away the stack stops, rather than writing into an empty `/mnt/merged` on
  the root filesystem. Trade-off: after a mergerfs failure the stack stays
  down until it is started again.
- `ExecStartPre` creates the external `mediaserver` network if it is missing
  and runs `docker compose pull --ignore-buildable` (the `*:local` images
  are built on the host and have no registry). Most images are on `:latest`,
  so a reboot can deploy a new major version unattended. That is deliberate;
  if something breaks after a reboot, suspect an image bump first and check
  `docker compose logs`.
- `TimeoutStartSec=1800`: `docker compose pull` runs inside the start
  timeout and can move several GB; the 90 s default would kill it mid-pull.
- `ExecReload` is `docker compose up -d --remove-orphans`, run under
  `flock --nonblock /run/lock/drain-branch.lock`: a reload while a drain run
  has the pool containers stopped would bring them back with files moving
  underneath. Whichever comes second fails (the reload exits 1; a drain
  starting mid-reload refuses to run). It also fails while
  `/var/lib/drain-branch/needs-recovery` or `/run/drain-branch.stopped`
  exists, since a drain run left the containers down on purpose.
- `ExecStart`/`ExecStop` take no lock and check no flag (a boot must not
  depend on them), so **do not start, stop or restart
  `mediaserver.service` during a drain window or while a drain flag
  exists**: a restart brings every container back.
- The containers that mount the pool run as PUID/PGID 1012, the `media`
  user; the rest vary (see [services.md](services.md)).

### Only this unit may start the media containers

The containers use `restart: on-failure` (FoundryVTT has no restart
policy at all), never `unless-stopped` or `always`.
dockerd restores those at daemon start whether or not mergerfs is up, which
is how a failed DAS mount ends with Deluge writing into the root filesystem.
`on-failure` still restarts a crashed container while dockerd runs, but does
not resurrect it at boot, **after a clean shutdown only**. After a hard power
loss dockerd still has the containers recorded as running, treats them as
failed, and `on-failure` restarts them at boot. Seen 2026-10-11: Jellyfin
came up on the empty mountpoint 12 minutes before the DAS mounted, and kept
serving it.

(Pi-hole, in the separate `/opt/pihole` stack, keeps `restart:
unless-stopped`: it does not touch the pool and must run with the DAS down.)

### The real guard: binds that fail when the pool is absent

The five containers that mount the pool (deluge, radarr, sonarr, bazarr,
jellyfin) use long-form binds with `create_host_path: false`, and the root
filesystem has **no** subdirectories under `/mnt/merged`. With the pool
absent, `/mnt/merged/TV` etc. do not exist, so dockerd's start fails with
"bind source path does not exist" instead of mounting an empty directory.

- Never `mkdir` under an unmounted `/mnt/merged`.
- Every new pool mount must use the same long-form syntax with
  `create_host_path: false`.

### Docker itself stays independent of the DAS

`docker.service` has no ordering or dependency on `mergerfs.service`. There
used to be an `After=`/`Wants=` drop-in
(`docker.service.d/after-mergerfs.conf`); it was removed because `After=` is
satisfied by a *failed* mergerfs job too, so it never protected anything.
`./deploy` does not manage `docker.service.d/`, so it neither removes nor
reports that file: on a host set up from the old README, check for it and
remove it by hand (`sudo systemctl daemon-reload` after). Pi-hole runs from `docker-compose@pihole.service` (`/opt/pihole`) and must
keep working with the DAS down.

## 4. Thermal protection

Files: `host/etc/smartd.conf`, `host/etc/conf.d/smartd`,
`host/usr/local/bin/das-thermal-shutdown`.

- smartd polls every DAS drive over SMART every 5 minutes (`-i 300` in
  `/etc/conf.d/smartd`; the 30-minute default is too slow to catch a thermal
  runaway).
- DAS drives: `-W 4,55,60` logs at 55°C and fires a warning at 60°C;
  `-n standby,q` skips polls while a drive is spun down.
- At 60°C smartd runs `das-thermal-shutdown` (`-m <nomailer> -M exec`),
  which stops `mount-das.service`: dependants stop first (mediaserver, then
  mergerfs), the branches unmount, and the relay opens, physically cutting
  DAS power rather than just idling it.
- The script ignores every smartd warning type except `Temperature`
  (Health, Usage, SelfTest, ErrorCount... are logged, not acted on).
- Drives are listed by `/dev/disk/by-id`; `-d removable` keeps smartd alive
  while the DAS is off. `mount-das.service` reloads smartd after every
  successful start so drives that were absent at smartd's startup get
  registered.
- The root NVMe is monitored too (70°C logs, 80°C warns, syslog only). It is
  listed **before** the `DEFAULT` line, so it never inherits the DAS shutdown
  hook.
- Restarting smartd never touches the mounts, so it is safe while the DAS
  is up; `./deploy` restarts it (`try-restart`) when these files change.

**Recovery is manual**: find out why a drive reached 60°C, then

```bash
sudo systemctl start mediaserver.service
```

Scrutiny keeps the SMART history; smartd stays the thermal actor (see
[services.md](services.md#scrutiny)).

## 5. drain-branch: retiring a disk

`host/usr/local/bin/drain-branch` empties retiring branches onto the rest of
the pool, slowly, so the disks can be pulled. Paths under `/mnt/merged` never
change, so the applications do not notice files moving between branches.

**Current state: idle.** `drain-branch.timer` is disabled; `/mnt/07`,
`/mnt/04` and `/mnt/03` finished on 2026-10-13, 2026-10-19 and 2026-10-23
and were pulled.

How it runs:

- `drain-branch.timer` fires at 00:30 Mon-Fri (no catch-up after a missed
  night) and starts `drain-branch.service` (oneshot, `Nice=19`, idle I/O).
  The source branch is the argument in its `ExecStart`.
- 20 MiB/s, inside the window 00:30-06:30. rsync is paused at 55°C
  (`--max-temp 55`): smartd warns at 55 and cuts DAS power at 60; the drives
  idle at 47-52°C.
- Each run stops the five containers that mount `/mnt/merged` (deluge radarr
  sonarr bazarr jellyfin), because moving files under live apps can lose
  data, and `--restore` (`ExecStopPost`) restarts them, only if
  `mediaserver.service` is still active.
- Hardlink groups move together; an unfinished batch is rolled back.
- Emails on branch empty, all done, stuck, and failure
  (`drain-branch-failed.service`, via `OnFailure=`).
- `Requisite=mergerfs.service`: a timer firing while the DAS is down (say,
  after a thermal shutdown) fails rather than powering it back on.

Preconditions for `--execute` (all enforced by the script):

- it runs as root, with `--window`, inside that window
  (`drain-branch.service` passes both);
- every source branch is NC and `category.create` is `mspmfs` in the live
  mergerfs. The `branches` value replaces the whole list, so give every
  branch, in the order `getfattr -n user.mergerfs.branches
  /mnt/merged/.mergerfs` shows it, marking only the retiring one `NC`.
  For example, to retire `/mnt/02` from today's pool:

  ```bash
  sudo setfattr -n user.mergerfs.branches \
    -v '/mnt/00=RW:/mnt/01=RW:/mnt/02=NC:/mnt/05=RW' /mnt/merged/.mergerfs
  sudo setfattr -n user.mergerfs.category.create -v mspmfs /mnt/merged/.mergerfs
  ```

  (Runtime only: make the same change in `mergerfs.service` and deploy it,
  or a restart of mergerfs undoes it.)
- once its `--stop` containers are down, **no** running container may
  bind-mount anything under `/mnt`: one that is not in the `--stop` list
  (say a newly added service) makes the run abort. Add it to `--stop`.

- Do not start, restart or reload `mediaserver.service` during the window.
  (A reload takes drain-branch's lock and fails while a run holds it; a
  restart is not guarded at all.)
- If `/var/lib/drain-branch/needs-recovery` or `/run/drain-branch.stopped`
  exists, a previous run needs attention: the containers stay down and new
  runs refuse until it is resolved. `mediaserver.service` refuses a reload
  while either exists, so `./deploy` cannot bring the containers back.

For the next retirement (from the unit's own comment): set the source in
`drain-branch.service`, make it NC with `category.create=mspmfs` (see
`mergerfs.service`, and the live settings above), deploy, and re-enable
`drain-branch.timer`.

```bash
drain-branch /mnt/0X -v                  # dry-run plan
journalctl -u drain-branch.service       # nightly progress
```
