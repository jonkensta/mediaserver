# Power: UPS and power loss

The server and the DAS run from a CyberPower CP850PFCLCDa UPS on USB,
managed by NUT in `standalone` mode (`nut.target`). The goal: shut down
cleanly on a real outage, which stops the DAS chain in order (see
[storage.md](storage.md)), and boot again by itself when mains returns.

Files in the repo (installed by `./deploy`, see [deploy.md](deploy.md)):

| Repo path | Installed at | Role |
|---|---|---|
| `host/etc/nut/nut.conf` | `/etc/nut/nut.conf` | `MODE=standalone`, `POWEROFF_WAIT=5m` |
| `host/etc/nut/ups.conf` | `/etc/nut/ups.conf` | driver, low-battery overrides, killpower delays |
| `host/etc/nut/upssched.conf` | `/etc/nut/upssched.conf` | the 5-minute on-battery timer |
| `host/usr/local/bin/ups-sched-cmd` | `/usr/local/bin/ups-sched-cmd` | upssched `CMDSCRIPT` |

`./deploy` keeps the owner, group and mode the `/etc/nut` files already have
(NUT's daemons read them as group `nut`) and never restarts NUT: after a
change it prints a notice, and you restart `nut.target` by hand when
convenient.

## When it shuts down

- After **5 minutes on battery**: `upssched` starts the `onbatt-shutdown`
  timer on `ONBATT` and cancels it on `ONLINE`, so flickers and short
  outages are ridden out. When it fires, `ups-sched-cmd` runs
  `upsmon -c fsd`.
- **Earlier** if charge drops below 50% or estimated runtime below 10
  minutes. `ups.conf` sets `ignorelb` with
  `override.battery.charge.low = 50` and `override.battery.runtime.low = 600`,
  because the UPS's own low-battery signal fires around 10%, too late for an
  ageing battery.
- Either way it goes through `upsmon` FSD, then `shutdown -h`, which stops
  the DAS chain cleanly.

## Killpower and coming back

- `POWERDOWNFLAG /etc/killpower` (in `upsmon.conf`) makes the stock
  `nutshutdown` hook cut the UPS outlets 60 s after halt (`offdelay = 60`)
  and restore them 120 s after mains returns (`ondelay = 120`; CyberPower
  wants `ondelay` > `offdelay`).
- The BIOS "AC power lost policy" is `Power on`, so the outlets coming back
  is what boots the machine.
- `POWEROFF_WAIT=5m` (`nut.conf`): if mains came back mid-shutdown, the UPS
  may never cut the outlets, which would leave the machine off for good.
  After commanding killpower the hook waits this long and, if still alive,
  reboots.

## upsmon.conf is not in the repo

It holds the upsd password, so it stays host-only. Its additions over the
stock file are:

```
NOTIFYCMD /usr/bin/upssched
NOTIFYFLAG ONBATT SYSLOG+WALL+EXEC
NOTIFYFLAG ONLINE SYSLOG+WALL+EXEC
```

(`POWERDOWNFLAG /etc/killpower` was already set.)

## A fresh host

The repo's files assume NUT is already commissioned: a monitor logged in to
upsd, watching the UPS that `ups.conf` defines. On a new host, after
`./deploy` has installed `nut.conf`, `ups.conf` and `upssched.conf`:

1. `/etc/nut/upsd.users` gets a primary account for upsmon (pick a random
   password; both files below hold it, so neither goes in the repo):

   ```
   [upsmon]
       password = <password>
       upsmon primary
   ```

2. `/etc/nut/upsmon.conf` monitors `cyberpower` with that account, plus
   the additions above and `POWERDOWNFLAG /etc/killpower`:

   ```
   MONITOR cyberpower@localhost 1 upsmon <password> primary
   ```

   Both files root, group `nut`, mode 0640.
3. upssched keeps its pipe and lock in `/var/lib/nut/upssched`
   (`upssched.conf`); it runs as upsmon's user and must be able to create
   them there:

   ```bash
   sudo install -d -o nut -g nut -m 0750 /var/lib/nut/upssched
   ```

   (`nut` is the user upsmon runs as on Arch; check with
   `ps -o user= -C upsmon`.)
4. `sudo systemctl enable --now nut.target`, then check that it really
   works, not just that the target is active:
   - `upsc cyberpower@localhost ups.status` says `OL`;
   - `journalctl -u nut-monitor` shows upsmon logged in, with no "login
     failed" or "Data stale";
   - pull the UPS's mains plug for a minute: the journal shows upssched
     starting the `onbatt-shutdown` timer, then cancelling it when the plug
     goes back. Nothing shuts down unless the outage lasts 5 minutes.

## Testing

A full test power-cycles everything, DAS included:

```bash
sudo upsmon -c fsd
```
