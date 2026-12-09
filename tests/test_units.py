"""Invariants between the systemd units and the scripts they run."""

from pathlib import Path
import re
import shlex


REPO = Path(__file__).resolve().parents[1]
UNITS = REPO / "host/etc/systemd/system"


def directives(unit, key):
    """The values of key= in a unit file, with continuation lines joined."""
    text = re.sub(r"\\\n", " ", (UNITS / unit).read_text())
    return [line.split("=", 1)[1].strip() for line in text.splitlines()
            if line.startswith(key + "=")]


def test_mediaserver_reload_takes_the_drain_lock():
    # A reload while a drain has the pool containers stopped would restart
    # them with files moving underneath.
    lock = re.search(r'^LOCK = "([^"]+)"',
                     (REPO / "host/usr/local/bin/drain-branch").read_text(),
                     re.M)[1]
    (reload,) = directives("mediaserver.service", "ExecReload")
    argv = shlex.split(reload)
    assert argv[:3] == ["/usr/bin/flock", "--nonblock", lock]
    assert argv[3:] == ["/usr/bin/docker", "compose", "up", "-d",
                        "--remove-orphans"]
