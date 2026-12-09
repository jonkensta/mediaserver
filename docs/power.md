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

## Testing

A full test power-cycles everything, DAS included:

```bash
sudo upsmon -c fsd
```
