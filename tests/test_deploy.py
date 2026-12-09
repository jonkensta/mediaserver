"""deploy against a fake server root, with every external command recorded."""

from importlib.machinery import SourceFileLoader
from pathlib import Path
import subprocess
import types

import pytest

REPO = Path(__file__).resolve().parents[1]
CONF = "opt/mediaserver/swag/nginx/proxy-confs/whisker.subdomain.conf"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """The deploy module aimed at an empty root; returns (module, root, calls)."""
    mod = types.ModuleType("deploy")
    mod.__file__ = str(REPO / "deploy")
    SourceFileLoader("deploy", mod.__file__).exec_module(mod)
    calls = []

    def run(cmd):
        mod.check(cmd)
        cmd = [str(w) for w in cmd]
        calls.append(cmd)
        return subprocess.call(cmd) if cmd[0] in ("cp", "install") else 0

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "run", run)
    monkeypatch.setattr(mod, "running", lambda name: name != "deluge")
    monkeypatch.setattr(mod, "active", lambda _unit: True)
    for stack in ("mediaserver", "pihole"):
        (tmp_path / "opt" / stack).mkdir(parents=True)
        (tmp_path / "opt" / stack / ".env").write_text("X=1\n")
    return mod, tmp_path, calls


def follow_ups(calls):
    return [c for c in calls if c[0] not in ("cp", "install") and "config" not in c]


def test_install_mirrors_the_repo_and_a_second_run_does_nothing(world):
    mod, root, calls = world
    assert mod.main(["--diff"]) == 1
    assert not (root / "etc").exists()

    assert mod.main([]) == 0
    for f in mod.tracked():
        if f.dest:
            assert f.dest.read_bytes() == f.src.read_bytes(), f.rel
    assert (root / "usr/local/bin/relay").stat().st_mode & 0o777 == 0o755
    assert (root / "etc/smartd.conf").stat().st_mode & 0o777 == 0o644
    assert not list(root.rglob("*.example"))
    # A stopped container's scripts are skipped, not installed blind.
    assert not any(c[:2] == ["docker", "cp"] for c in calls)

    calls.clear()
    assert mod.main(["--diff"]) == 0
    assert mod.main([]) == 0
    assert calls == []


def test_nothing_is_deleted_and_a_replaced_file_keeps_its_mode(world):
    mod, root, _ = world
    stray = root / "opt/mediaserver/swag/nginx/proxy-confs/stray.subdomain.conf"
    state = root / "opt/mediaserver/jellyfin/state.db"
    old = root / CONF
    for p in (stray, state, old):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("old\n")
    old.chmod(0o640)

    assert mod.main([]) == 0
    assert stray.read_text() == "old\n" and state.read_text() == "old\n"
    assert old.read_bytes() == (REPO / "stacks/mediaserver/swag/nginx/proxy-confs"
                                / "whisker.subdomain.conf").read_bytes()
    assert old.stat().st_mode & 0o777 == 0o640


def test_follow_ups_match_what_changed(world):
    mod, root, calls = world
    assert mod.main([]) == 0
    first = follow_ups(calls)
    assert ["sudo", "systemctl", "daemon-reload"] in first
    assert ["sudo", "systemctl", "reload", "mediaserver.service"] in first
    assert ["docker", "restart", "authelia"] in first

    calls.clear()
    (root / CONF).write_text("drifted\n")
    assert mod.main([]) == 0
    assert follow_ups(calls) == [
        ["sh", "-c", "docker exec swag nginx -t && docker exec swag nginx -s reload"]]

    calls.clear()
    (root / CONF).write_text("drifted\n")
    assert mod.main(["--no-actions"]) == 0
    assert follow_ups(calls) == []


def test_compose_is_validated_before_anything_is_installed(world):
    mod, root, calls = world
    (root / "opt/mediaserver/.env").unlink()
    with pytest.raises(SystemExit, match="is missing"):
        mod.main([])
    assert calls == []


def test_the_das_chain_is_never_started_stopped_or_restarted(world):
    mod, _, _ = world
    for verb in ("start", "stop", "restart", "try-restart"):
        for unit in ("mount-das.service", "mergerfs.service", "mediaserver.service"):
            with pytest.raises(SystemExit, match="refusing"):
                mod.check(["sudo", "systemctl", verb, unit])
    mod.check(["sudo", "systemctl", "reload", "mediaserver.service"])
    mod.check(["sudo", "systemctl", "try-restart", "smartd.service"])
