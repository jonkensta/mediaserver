"""deploy against a fake server tree.

Each test builds a throwaway git repo holding a copy of deploy plus the
tracked stacks/, host/ and containers/ files, and a fake server root. Every
external command deploy runs (sudo, systemctl, docker, mountpoint, ssh) is a
PATH shim that logs its argv and answers from a state directory, so the tests
see exactly what deploy would do to the server.
"""

import errno
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import types

import pytest


REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"
MARK = "SEKRIT"
# Fake .env values; each carries MARK so a partial leak is caught too.
FAKE_ENV = {
    "mediaserver": {
        "OPENVPN_USER": "p1234SEKRIT01",
        "OPENVPN_PASSWORD": "pa$s w0rd #1 = \"dq\" \\ SEKRIT02",
        "GLUETUN_API_KEY": "k$eySEKRIT03",
        "KIMAI_DB_PASSWORD": "dbpwSEKRIT04",
        "KIMAI_DB_ROOT_PASSWORD": "root ${HOME} $$ SEKRIT05",
        "KIMAI_ADMIN_EMAIL": "admin+SEKRIT06@example.com",
        "KIMAI_ADMIN_PASSWORD": "it's: a #SEKRIT07 'test'",
        "HEALTHCHECKS_SUPERUSER_EMAIL": "me.SEKRIT08@example.com",
        "FASTMAIL_LOGIN": "o'brien.SEKRIT09@example.com",
        "CLOUDFLARE_API_TOKEN": "cftok$en SEKRIT10 #=",
    },
    "pihole": {"PIHOLE_PASSWORD": "pi $hole 'x' \"y\" #SEKRIT11"},
}
AUTHELIA_SECRETS = {
    "jwt_secret": "jwtSEKRIT12value",
    "session_secret": "sessSEKRIT13value",
    "storage_encryption_key": "storeSEKRIT14value",
}
PROTECTED = ("mount-das", "mergerfs", "mediaserver")

SHIM = r'''#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path

name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
state = Path(os.environ["SHIM_STATE"])
with open(os.environ["SHIM_LOG"], "a") as f:
    f.write(json.dumps({"argv": [name] + args,
                        "via_sudo": os.environ.get("SHIM_VIA_SUDO") == "1"})
            + "\n")


def next_result(fname):
    p = state / fname
    if not p.exists():
        return "ok"
    lines = p.read_text().splitlines()
    if not lines:
        return "ok"
    p.write_text("".join(line + "\n" for line in lines[1:]))
    return lines[0]


if name == "sudo":
    if args[:1] == ["-v"]:
        if (state / "sudo-v-stops-docker").exists():
            # The operator stops dockerd while sudo waits for a password.
            (state / "units" / "docker.service").write_text("inactive\n")
        sys.exit(1 if (state / "sudo-v-fail").exists() else 0)
    if args[:1] == ["-n"]:
        args = args[1:]
    fail = state / "sudo-install-fail"
    if args[0] == "install" and fail.exists() and \
            args[-1].endswith("/" + fail.read_text().strip()):
        sys.exit(1)
    if args[0] == "install":
        cleaned, i = [], 0
        while i < len(args):
            if args[i] in ("-o", "-g"):
                i += 2
                continue
            cleaned.append(args[i])
            i += 1
        os.execvp("install", cleaned)
    os.environ["SHIM_VIA_SUDO"] = "1"
    os.execvp(args[0], args)

if name == "systemctl":
    words = [a for a in args if not a.startswith("-")]
    if words[0] == "is-active":
        p = state / "units" / words[1]
        st = p.read_text().strip() if p.exists() else "inactive"
        print(st)
        sys.exit(0 if st == "active" else 3)
    ok = next_result("systemctl-results") == "ok"
    if ok and words[:2] == ["reload", "mediaserver.service"]:
        # compose up -d recreates containers whose definition changed.
        p = state / "compose-hash"
        (state / "container-hash").write_text(p.read_text() if p.exists() else "h1")
        if (state / "reload-recreates-deluge").exists():
            shutil.rmtree(state / "containers" / "deluge", ignore_errors=True)
    sys.exit(0 if ok else 1)

if name == "ssh" and os.environ.get("SHIM_SSH_ROOT"):
    # Run the remote command here, against the fake server root.
    os.environ["DEPLOY_ROOT"] = os.environ["SHIM_SSH_ROOT"]
    os.execvp("bash", ["bash", "-c", args[-1]])

if name == "mountpoint":
    p = state / "mountpoints"
    mps = p.read_text().splitlines() if p.exists() else []
    sys.exit(0 if args[-1] in mps else 32)

if name == "docker":
    sub = args[0]
    if sub == "inspect":
        if (state / "docker-denied").exists() or \
                (state / "inspect-denied" / args[-1]).exists():
            sys.stderr.write("permission denied while trying to connect to "
                             "the Docker daemon socket\n")
            sys.exit(1)
        if (state / "running" / args[-1]).exists():
            if "config-hash" in " ".join(args):
                p = state / "container-hash"
                print(p.read_text().strip() if p.exists() else "h1")
            else:
                print("true")
            sys.exit(0)
        sys.stderr.write("Error: No such object\n")
        sys.exit(1)
    if sub == "exec":
        cname, cmd = args[1], args[2:]
        if cmd == ["nginx", "-t"]:
            if next_result("nginx-t") == "fail":
                print("nginx: [emerg] unexpected end of file")
                sys.exit(1)
            print("nginx: configuration file test is successful")
            sys.exit(0)
        if cmd[:2] == ["nginx", "-s"]:
            p = state / "nginx-generation"
            if not (state / "nginx-keeps-old-config").exists():
                gen = int(p.read_text()) if p.exists() else 0
                p.write_text(str(gen + 1))
            sys.exit(0)
        if cmd[:1] == ["pgrep"]:
            p = state / "nginx-generation"
            gen = int(p.read_text()) if p.exists() else 0
            print(f"{1000 + 2 * gen}\n{1001 + 2 * gen}")
            sys.exit(0)
        if cmd[:1] == ["cat"]:
            p = state / "containers" / cname / cmd[1].lstrip("/")
            if p.exists():
                sys.stdout.buffer.write(p.read_bytes())
                sys.exit(0)
            sys.exit(1)
        sys.exit(0)
    if sub == "cp":
        cname, path = args[2].split(":", 1)
        dest = state / "containers" / cname / path.lstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(args[1], dest)
        sys.exit(0)
    if sub == "compose":
        if "--hash" in args:
            p = state / "compose-hash"
            print(args[-1], p.read_text().strip() if p.exists() else "h1")
            sys.exit(0)
        if "config" in args:
            p = state / "compose-config-fail"
            if p.exists():
                sys.stderr.write(p.read_text())
                sys.exit(1)
            real = os.environ.get("SHIM_REAL_DOCKER")
            if real:
                os.execv(real, [real] + args)
            sys.exit(0)
        if "run" in args:
            p = state / "authelia-validate-fail"
            if p.exists():
                print(p.read_text())
                sys.exit(1)
            print("Configuration parsed and loaded successfully without errors.")
            sys.exit(0)
    sys.exit(0)

sys.exit(0)
'''


def load_deploy():
    loader = importlib.machinery.SourceFileLoader("deploy_mod", str(DEPLOY))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


deploy = load_deploy()


def dotenv_quote(value):
    if "'" not in value and not value.endswith("\\"):
        return f"'{value}'"
    esc = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return f'"{esc}"'


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "user.name=t",
         "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True, text=True).stdout


def classify(call):
    """A short label for each call that does something, None for reads."""
    argv = call["argv"]
    if call["via_sudo"]:
        return None  # the sudo call itself is already counted
    prog, args = argv[0], argv[1:]
    if prog == "sudo":
        if args[0] == "-v":
            return None
        if args[0] == "-n":
            args = args[1:]
        if args[0] == "install":
            return "install " + args[-1].split("/root/", 1)[1]
        return "sudo " + " ".join(args)
    if prog == "systemctl":
        return None if args[0] == "is-active" else "systemctl " + " ".join(args)
    if prog == "mountpoint" or prog == "ssh":
        return None
    if prog == "docker":
        if args[0] == "inspect":
            return None
        if args[0] == "exec":
            if args[2:3] in (["cat"], ["pgrep"]):
                return None
            return "exec " + " ".join(args[1:])
        if args[0] == "cp":
            return "cp " + args[2]
        if args[0] == "restart":
            return "restart " + " ".join(args[1:])
        if args[0] == "compose":
            if "--hash" in args:
                return None
            if "config" in args:
                return "check compose " + args[args.index("-p") + 1]
            if "run" in args:
                return "check authelia"
    return "?? " + " ".join(argv)


def assert_never_touches_das_chain(calls):
    for call in calls:
        argv = call["argv"]
        if argv[0] == "sudo":
            argv = argv[1:]
            while argv and argv[0].startswith("-"):
                argv = argv[1:]
        if not argv or argv[0] != "systemctl":
            continue
        words = [a for a in argv[1:] if not a.startswith("-")]
        for unit in words[1:]:
            if unit.split(".")[0] in PROTECTED:
                assert words[0] in ("is-active", "reload"), argv
                if words[0] == "reload":
                    assert unit.startswith("mediaserver"), argv


class World:
    def __init__(self, tmp):
        self.tmp = tmp
        self.repo = tmp / "repo"
        self.root = tmp / "root"
        self.state = tmp / "state"
        self.bin = tmp / "bin"
        self.log = tmp / "calls.jsonl"
        self._make_repo()
        self._make_root()
        self._make_state()
        self._make_shims()
        self.env = dict(os.environ)
        for k in [k for k in self.env if k.startswith(("DEPLOY_", "SHIM_"))]:
            del self.env[k]
        self.env.update(
            PATH=f"{self.bin}:{os.environ['PATH']}",
            DEPLOY_ROOT=str(self.root),
            DEPLOY_TEST_SHIMS="1",
            SHIM_STATE=str(self.state),
            SHIM_LOG=str(self.log),
        )

    def _make_repo(self):
        files = subprocess.run(
            ["git", "ls-files", "-z", "--", "stacks", "host", "containers"],
            cwd=REPO, check=True, capture_output=True, text=True,
        ).stdout.split("\0")
        for rel in filter(None, files):
            dest = self.repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / rel, dest)
        shutil.copy2(DEPLOY, self.repo / "deploy")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "fixture")

    def _make_root(self):
        r = self.root
        for d in ["opt/mediaserver/swag/nginx/proxy-confs",
                  "opt/mediaserver/scrutiny/config",
                  "opt/mediaserver/authelia/secrets",
                  "opt/mediaserver/health", "opt/mediaserver/austin-calendar",
                  "opt/mediaserver/foundryvtt", "opt/pihole",
                  "etc/systemd/system", "etc/conf.d", "etc/nut",
                  "usr/local/bin", "mnt/merged", "var/lib/drain-branch",
                  "run"]:
            (r / d).mkdir(parents=True, exist_ok=True)
        for stack, values in FAKE_ENV.items():
            self.write_env(stack, values)
        for name, value in AUTHELIA_SECRETS.items():
            (r / "opt/mediaserver/authelia/secrets" / name).write_text(
                value + "\n")
        for stub in ["health/.env", "austin-calendar/.env",
                     "foundryvtt/secrets.json"]:
            (r / "opt/mediaserver" / stub).write_text("")

    def write_env(self, stack, values):
        path = self.root / "opt" / stack / ".env"
        path.write_text("".join(f"{k}={dotenv_quote(v)}\n"
                                for k, v in values.items()))
        path.chmod(0o600)

    def _make_state(self):
        s = self.state
        (s / "units").mkdir(parents=True)
        (s / "running").mkdir()
        for unit in ["mediaserver.service", "docker-compose@pihole.service",
                     "docker.service", "smartd.service"]:
            (s / "units" / unit).write_text("active\n")
        (s / "units/drain-branch.service").write_text("inactive\n")
        for name in ["swag", "deluge", "authelia", "scrutiny"]:
            (s / "running" / name).touch()
        (s / "mountpoints").write_text(f"{self.root}/mnt/merged\n")

    def _make_shims(self):
        self.bin.mkdir()
        shim = self.bin / "shim"
        shim.write_text(SHIM)
        shim.chmod(0o755)
        for name in ["sudo", "systemctl", "docker", "mountpoint", "ssh"]:
            (self.bin / name).symlink_to("shim")

    # -- helpers -----------------------------------------------------------

    def run(self, *args, env=None):
        if self.log.exists():
            self.log.unlink()
        proc = subprocess.run([str(self.repo / "deploy"), *args],
                              env=env or self.env, cwd=self.repo,
                              capture_output=True, text=True)
        calls = []
        if self.log.exists():
            calls = [json.loads(line) for line in
                     self.log.read_text().splitlines()]
        assert_never_touches_das_chain(calls)
        out = proc.stdout + proc.stderr
        return proc.returncode, out, calls

    def effects(self, calls):
        return [c for c in (classify(call) for call in calls) if c]

    def installed(self, path):
        return self.root / path.lstrip("/")

    def drift(self, path, extra=b"# drift\n"):
        p = self.installed(path)
        p.write_bytes(p.read_bytes() + extra)

    def commit(self, rel, content=None):
        p = self.repo / rel
        if content is None:
            git(self.repo, "rm", "-q", rel)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
            git(self.repo, "add", rel)
        git(self.repo, "commit", "-q", "-m", "change")

    def repo_bytes(self, rel):
        return (self.repo / rel).read_bytes()

    def all_files(self):
        return {str(p.relative_to(self.root)) for p in self.root.rglob("*")
                if p.is_file() and ".deploy-backups" not in p.parts}


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def synced(world):
    rc, out, _ = world.run()
    assert rc == 0, out
    return world


CONF = "/opt/mediaserver/swag/nginx/proxy-confs/sonarr.subdomain.conf"
COMPOSE = "/opt/mediaserver/docker-compose.yml"
DELUGE = "/usr/local/bin/deluge-list-torrents"


# --------------------------------------------------------------------------
# First install and idempotence.


def test_first_install_puts_every_file_in_place(world):
    rc, out, calls = world.run()
    assert rc == 0, out
    # The shim drops -o/-g (it cannot chown), so check what deploy asked for.
    for argv in [c["argv"] for c in calls if c["argv"][:2] == ["sudo", "install"]]:
        target = argv[-1]
        mode = "0755" if "/usr/local/bin/" in target else \
            "0640" if "/etc/nut/" in target else "0644"
        assert argv[2:6] == ["-o", str(os.getuid()), "-g", str(os.getgid())] \
            and argv[6:8] == ["-m", mode], argv
    for rel in subprocess.run(["git", "ls-files"], cwd=world.repo,
                              capture_output=True, text=True).stdout.split():
        if rel.endswith(".example") or not rel.startswith(("stacks/", "host/")):
            continue
        if rel.startswith("stacks/"):
            stack, rest = rel.split("/", 2)[1:]
            target = f"opt/{stack}/{rest}"
        else:
            target = rel[len("host/"):]
        assert (world.root / target).read_bytes() == world.repo_bytes(rel)
    for name in ["users_database.yml", "users_database.yml.example"]:
        assert not (world.root / "opt/mediaserver/authelia" / name).exists()
    assert not (world.root / "opt/mediaserver/.env.example").exists()
    # host files: 0755 in /usr/local/bin, 0640 in /etc/nut, 0644 elsewhere
    for p in (world.root / "usr/local/bin").iterdir():
        assert stat.S_IMODE(p.stat().st_mode) == 0o755, p
    for p in (world.root / "etc").rglob("*"):
        if p.is_file():
            want = 0o640 if p.parent.name == "nut" else 0o644
            assert stat.S_IMODE(p.stat().st_mode) == want, p
    # the deluge scripts went into the container
    assert (world.state / "containers/deluge" / DELUGE.lstrip("/")
            ).read_bytes() == world.repo_bytes("containers/deluge" + DELUGE)


def test_second_run_changes_nothing_and_runs_no_actions(synced):
    before = {p: p.stat().st_mtime_ns for p in synced.root.rglob("*")}
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert "Already in sync" in out
    assert synced.effects(calls) == []
    assert not any(c["argv"][0] == "sudo" for c in calls)
    assert {p: p.stat().st_mtime_ns for p in synced.root.rglob("*")} == before


# --------------------------------------------------------------------------
# --diff


def test_diff_in_sync_exits_0(synced):
    rc, out, calls = synced.run("--diff")
    assert rc == 0, out
    assert "changed" not in out.replace("0 changed", "")
    assert f"same     {CONF}" in out
    assert synced.effects(calls) == []


def test_diff_reports_drift_and_exits_1(synced):
    synced.drift(CONF, b"# hand edit\n")
    synced.installed("/etc/smartd.conf").unlink()
    synced.installed("/usr/local/bin/relay").chmod(0o644)
    (synced.installed("/opt/mediaserver/swag/nginx/proxy-confs")
     / "stray.subdomain.conf").write_text("x\n")
    (synced.installed("/usr/local/bin") / "other-tool").write_text("x\n")
    snapshot = synced.all_files()
    rc, out, calls = synced.run("--diff")
    assert rc == 1, out
    assert f"changed  {CONF}" in out
    assert f"--- {CONF} (installed)" in out
    assert "+++ stacks/mediaserver/swag/nginx/proxy-confs/sonarr.subdomain.conf (repo)" in out
    assert "\n-# hand edit\n" in out
    assert "new      /etc/smartd.conf" in out
    assert "mode     /usr/local/bin/relay (is 0644, want 0755)" in out
    assert "extra    /opt/mediaserver/swag/nginx/proxy-confs/stray.subdomain.conf" in out
    assert "extra    /usr/local/bin/other-tool" in out
    assert synced.effects(calls) == []
    assert synced.all_files() == snapshot


def test_diff_reports_extras_alone_as_drift(synced):
    (synced.installed("/usr/local/bin") / "other-tool").write_text("x\n")
    rc, out, _ = synced.run("--diff")
    assert rc == 1, out


def test_diff_shows_container_drift(synced):
    p = synced.state / "containers/deluge" / DELUGE.lstrip("/")
    p.write_text("old\n")
    rc, out, _ = synced.run("--diff")
    assert rc == 1, out
    assert f"changed  deluge:{DELUGE}" in out
    (synced.state / "running/deluge").unlink()
    rc, out, _ = synced.run("--diff")
    assert rc == 0, out
    assert f"unknown  deluge:{DELUGE} (deluge is not running)" in out


def test_diff_never_wakes_a_stopped_dockerd(synced):
    (synced.state / "units/docker.service").write_text("inactive\n")
    rc, out, calls = synced.run("--diff")
    assert rc == 0, out
    assert f"unknown  deluge:{DELUGE} (docker is not running)" in out
    assert not any(c["argv"][0] == "docker" for c in calls)


def test_deploy_never_wakes_a_stopped_dockerd(synced):
    (synced.state / "units/docker.service").write_text("inactive\n")
    synced.drift("/opt/mediaserver/authelia/configuration.yml")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "docker.service is not running" in out
    assert not any(c["argv"][0] == "docker" for c in calls)
    synced.drift(CONF)
    synced.installed("/opt/mediaserver/authelia/configuration.yml").write_bytes(
        synced.repo_bytes("stacks/mediaserver/authelia/configuration.yml"))
    rc, out, calls = synced.run("--no-actions")
    assert "swag is not running" in out
    assert not any(c["argv"][0] == "docker" for c in calls)


def hand_edited_compose(world):
    """The repo compose with secrets pasted in, as at cutover: $ doubled,
    one value inside a YAML double-quoted string."""
    text = world.repo_bytes("stacks/mediaserver/docker-compose.yml").decode()
    for name, value in FAKE_ENV["mediaserver"].items():
        ref = deploy.compose_ref("mediaserver", name)
        pasted = value.replace("$", "$$")
        if name == "OPENVPN_PASSWORD":
            line = f"      - OPENVPN_PASSWORD={ref}"
            pasted_line = '      - "OPENVPN_PASSWORD=' + pasted.replace(
                "\\", "\\\\").replace('"', '\\"') + '"'
            assert line in text
            text = text.replace(line, pasted_line)
        text = text.replace(ref, pasted)
    return text


def test_diff_masks_secrets_from_env_files(synced):
    old = hand_edited_compose(synced)
    assert MARK in old
    synced.installed(COMPOSE).write_text(old)
    rc, out, _ = synced.run("--diff")
    assert rc == 1, out
    assert MARK not in out
    assert f"changed  {COMPOSE}" in out
    # Only the OPENVPN_PASSWORD line's quoting differs once values are masked.
    assert '-      - "OPENVPN_PASSWORD=${OPENVPN_PASSWORD:?missing from .env}"' in out
    assert "+      - OPENVPN_PASSWORD=${OPENVPN_PASSWORD:?missing from .env}" in out
    assert "CLOUDFLARE_API_TOKEN" not in out


def test_diff_says_when_only_masked_values_differ(synced):
    text = synced.repo_bytes("stacks/pihole/docker-compose.yml").decode()
    ref = deploy.compose_ref("pihole", "PIHOLE_PASSWORD")
    secret = FAKE_ENV["pihole"]["PIHOLE_PASSWORD"].replace("$", "$$")
    synced.installed("/opt/pihole/docker-compose.yml").write_text(
        text.replace(ref, secret))
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert "(differs only in masked secret values)" in out
    assert MARK not in out


def test_diff_masks_authelia_secret_files(synced):
    p = synced.installed("/opt/mediaserver/authelia/configuration.yml")
    p.write_text(p.read_text() + "jwt_secret: '"
                 + AUTHELIA_SECRETS["jwt_secret"] + "'\n")
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert MARK not in out
    assert "<secret:/opt/mediaserver/authelia/secrets/jwt_secret>" in out


def test_diff_hides_a_rotated_password(synced):
    # The installed file still holds an old password that .env no longer has.
    text = synced.repo_bytes("stacks/pihole/docker-compose.yml").decode()
    ref = deploy.compose_ref("pihole", "PIHOLE_PASSWORD")
    synced.installed("/opt/pihole/docker-compose.yml").write_text(
        text.replace(ref, "old-pw-SEKRIT90"))
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert MARK not in out
    assert "-      - FTLCONF_webserver_api_password= <value not shown>" in out


def test_diff_hides_escaped_and_unmigrated_authelia_secrets(synced):
    p = synced.installed("/opt/mediaserver/authelia/configuration.yml")
    # A YAML escape that decodes to the current key, a key whose secret file
    # does not exist yet, a flow mapping, and a block scalar.
    p.write_text(p.read_text()
                 + 'storage_key_escaped: "\\x73toreSEKRIT14value"\n'
                 + "storage: {encryption_key: 'unmigrated-SEKRIT91', local: {}}\n"
                 + "private_key: |\n  -----BEGIN-SEKRIT92\n  body-SEKRIT92\n"
                 + "after: plain\n")
    synced.installed("/opt/mediaserver/authelia/secrets/session_secret").unlink()
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert MARK not in out
    assert "+after: plain" not in out and "-after: plain" in out


def test_mask_secret_lines_keeps_repo_lines_and_refs():
    repo = "a:\n  - PASSWORD=${P}\n  user: x\n"
    installed = ("a:\n  - \"PASSWORD=${P}\"\n  user: y\n  token: '<secret:/f>'\n"
                 "  token2: '<secret:/f>' extra\n")
    got = deploy.mask_secret_lines(installed, repo, {"<secret:/f>", "${P}"})
    assert got == ("a:\n  - \"PASSWORD=${P}\"\n  user: <value not shown>\n"
                   "  token: '<secret:/f>'\n  token2: <value not shown>\n")


def test_mask_secret_lines_follows_values_over_several_lines():
    repo = "e:\n  - TZ=x\n  - A=${A}\n"
    installed = (
        "e:\n"
        # compose 5.8 reads each of these as one value; the second line of a
        # quoted one may sit at any indentation.
        '  password: "oldpw-a\n  SEKRIT93-b"\n'
        "  - \"PASSWORD=old-a\n  - SEKRIT94\"\n"
        "  token: 'it''s\n'' SEKRIT95'\n"
        "  pass: plain-a\n    SEKRIT96-b\n"
        "  user: don 't\n"
        "  - TZ=x\n")
    got = deploy.mask_secret_lines(installed, repo, set())
    assert "SEKRIT" not in got
    assert got.endswith("  user: <value not shown>\n  - TZ=x\n")


def test_mask_secret_lines_masks_a_value_below_its_key():
    # compose reads "OPENVPN_PASSWORD:" over a deeper line as that value.
    repo = "environment:\n  TZ: x\n"
    installed = (
        "environment:\n"
        "  OPENVPN_PASSWORD:\n    SEKRIT90-old\n    SEKRIT91-more\n"
        "  TOKEN: # rotated\n\n    SEKRIT92\n"
        "  TZ: x\n"
        "authelia:\n  image: a\n  - name: b\n")
    got = deploy.mask_secret_lines(installed, repo, set())
    assert "SEKRIT" not in got
    # A nested mapping under a credential-like key is still shown.
    assert got.endswith("  TZ: x\nauthelia:\n  image: a\n  - name: b\n")


def test_diff_hides_a_password_below_its_key(synced):
    text = synced.repo_bytes("stacks/pihole/docker-compose.yml").decode()
    ref = deploy.compose_ref("pihole", "PIHOLE_PASSWORD")
    line = next(x for x in text.splitlines() if ref in x)
    indent = line[:len(line) - len(line.lstrip())]
    synced.installed("/opt/pihole/docker-compose.yml").write_text(text.replace(
        line, f"{indent}FTLCONF_webserver_api_password:\n"
              f"{indent}  old-SEKRIT89"))
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert MARK not in out


def test_diff_hides_a_rotated_password_split_over_lines(synced):
    text = synced.repo_bytes("stacks/pihole/docker-compose.yml").decode()
    ref = deploy.compose_ref("pihole", "PIHOLE_PASSWORD")
    line = next(x for x in text.splitlines() if ref in x)
    indent = line[:len(line) - len(line.lstrip())]
    synced.installed("/opt/pihole/docker-compose.yml").write_text(text.replace(
        line, f'{indent}- "FTLCONF_webserver_api_password=old-a\n'
              f'{indent}  SEKRIT97-b"'))
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert MARK not in out


def test_diff_withheld_when_env_missing(synced):
    text = synced.repo_bytes("stacks/pihole/docker-compose.yml").decode()
    ref = deploy.compose_ref("pihole", "PIHOLE_PASSWORD")
    synced.installed("/opt/pihole/docker-compose.yml").write_text(
        text.replace(ref, "hand-pasted-SEKRIT"))
    synced.installed("/opt/pihole/.env").unlink()
    synced.drift(CONF)
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert MARK not in out
    assert "diff withheld: /opt/pihole/.env is missing" in out
    assert "tools/migrate-secrets" in out
    # Other stacks still diff.
    assert "+++ stacks/mediaserver/swag/nginx/proxy-confs/sonarr" in out


def test_diff_withheld_when_secret_unreadable(synced):
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    synced.drift(CONF)
    p = synced.installed("/opt/mediaserver/authelia/secrets/jwt_secret")
    p.chmod(0)
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert "diff withheld: cannot read /opt/mediaserver/authelia/secrets/jwt_secret" in out
    assert "+++" not in out


# --------------------------------------------------------------------------
# Install rules.


def test_nothing_is_ever_deleted(synced):
    (synced.installed("/usr/local/bin") / "other-tool").write_text("x\n")
    (synced.installed("/opt/mediaserver/swag/nginx/proxy-confs")
     / "stray.subdomain.conf").write_text("x\n")
    (synced.root / "opt/mediaserver/jellyfin").mkdir()
    (synced.root / "opt/mediaserver/jellyfin/state.db").write_text("x")
    snapshot = synced.all_files()
    synced.commit("stacks/mediaserver/swag/nginx/proxy-confs/whisker.subdomain.conf")
    synced.commit("host/usr/local/bin/rebalance-branches")
    synced.drift(CONF)
    synced.drift("/etc/smartd.conf")
    rc, out, _ = synced.run()
    assert rc == 0, out
    assert snapshot <= synced.all_files()
    assert "extra    /opt/mediaserver/swag/nginx/proxy-confs/whisker.subdomain.conf" in out
    assert "extra    /usr/local/bin/rebalance-branches" in out


def test_replaced_stack_file_keeps_owner_mode_and_inode(synced):
    p = synced.installed(CONF)
    p.chmod(0o640)
    synced.drift(CONF)
    before = p.stat()
    rc, out, _ = synced.run()
    assert rc == 0, out
    after = p.stat()
    assert p.read_bytes() == synced.repo_bytes(
        "stacks/mediaserver/swag/nginx/proxy-confs/sonarr.subdomain.conf")
    assert (after.st_ino, after.st_uid, after.st_gid) == \
        (before.st_ino, before.st_uid, before.st_gid)
    assert stat.S_IMODE(after.st_mode) == 0o640


def test_backups_hold_the_old_copy_privately(synced):
    synced.drift(CONF, b"# old local edit\n")
    old = synced.installed(CONF).read_bytes()
    synced.drift("/etc/smartd.conf", b"# old etc edit\n")
    old_etc = synced.installed("/etc/smartd.conf").read_bytes()
    rc, out, _ = synced.run()
    assert rc == 0, out
    base = synced.root / "opt/mediaserver/.deploy-backups"
    assert stat.S_IMODE(base.stat().st_mode) == 0o700
    (run_dir,) = list(base.iterdir())
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
    saved = run_dir / "swag/nginx/proxy-confs/sonarr.subdomain.conf"
    assert saved.read_bytes() == old
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert (run_dir / "host/etc/smartd.conf").read_bytes() == old_etc
    for d in [p for p in run_dir.rglob("*") if p.is_dir()]:
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d


def test_backups_keep_the_last_five_runs(synced):
    for i in range(7):
        synced.drift(CONF, f"# edit {i}\n".encode())
        rc, out, _ = synced.run()
        assert rc == 0, out
    base = synced.root / "opt/mediaserver/.deploy-backups"
    runs = sorted(base.iterdir())
    assert len(runs) == 5
    # The newest run holds the last edit.
    last = runs[-1] / "swag/nginx/proxy-confs/sonarr.subdomain.conf"
    assert last.read_bytes().endswith(b"# edit 6\n")


def test_mode_drift_is_fixed_without_actions(synced):
    synced.installed("/usr/local/bin/das-thermal-shutdown").chmod(0o644)
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls) == ["install usr/local/bin/das-thermal-shutdown"]
    assert stat.S_IMODE(synced.installed(
        "/usr/local/bin/das-thermal-shutdown").stat().st_mode) == 0o755


def test_nut_files_keep_their_mode_and_group(synced):
    p = synced.installed("/etc/nut/ups.conf")
    p.chmod(0o600)
    synced.drift("/etc/nut/ups.conf")
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    (install,) = [c["argv"] for c in calls if c["argv"][:2] == ["sudo", "install"]]
    st = (synced.root / "etc/nut").stat()
    assert install[2:8] == ["-o", str(p.stat().st_uid), "-g", str(st.st_gid),
                            "-m", "0600"]
    rc, out, _ = synced.run("--diff")
    assert rc == 0, out


def test_host_files_install_as_root(world):
    env = dict(world.env)
    del env["DEPLOY_TEST_SHIMS"]
    del env["DEPLOY_ROOT"]
    env["DEPLOY_HOST"] = "elsewhere"
    proc = subprocess.run(
        [sys.executable, "-c", "import runpy, sys; m = runpy.run_path(sys.argv[1]);"
         " print(m['HOST_OWNER'])", str(DEPLOY)],
        env=env, capture_output=True, text=True)
    assert proc.stdout.strip() == "(0, 0)", proc.stderr


def test_owner_drift_is_drift(synced, monkeypatch):
    # The shims cannot chown, so check compare() itself with root wanted.
    monkeypatch.setattr(deploy, "HOST_OWNER", (0, 0))
    entries = [e for e in deploy.discover() if e.target == "/usr/local/bin/relay"]
    deploy.compare(deploy.Host(synced.root), entries)
    (e,) = entries
    if os.getuid() == 0:
        pytest.skip("running as root: the fixture files are root's")
    assert e.status == "mode"
    assert deploy.describe(e).endswith("0755, want root:root 0755)")


def test_unwritable_stack_target_fails_before_writing(synced):
    if os.geteuid() == 0:
        pytest.skip("root writes everything")
    synced.drift(CONF)
    synced.drift("/etc/smartd.conf")
    synced.installed(CONF).chmod(0o444)
    rc, out, calls = synced.run()
    assert rc == 1
    assert "not writable" in out
    assert synced.effects(calls) == []


# --------------------------------------------------------------------------
# Validation before anything is written.


def test_missing_env_stops_before_installing(synced):
    synced.drift(COMPOSE)
    synced.drift("/etc/smartd.conf")
    synced.installed("/opt/mediaserver/.env").unlink()
    rc, out, calls = synced.run()
    assert rc == 1
    assert "/opt/mediaserver/.env is missing" in out
    assert "tools/migrate-secrets" in out
    assert synced.effects(calls) == []
    assert synced.installed(COMPOSE).read_bytes().endswith(b"# drift\n")


def test_invalid_compose_stops_and_masks_its_output(synced):
    synced.drift(COMPOSE)
    synced.drift(CONF)
    secret = FAKE_ENV["mediaserver"]["OPENVPN_PASSWORD"]
    (synced.state / "compose-config-fail").write_text(
        f"error: bad value {secret} near line 3\n")
    rc, out, calls = synced.run()
    assert rc == 1
    assert MARK not in out
    assert "${OPENVPN_PASSWORD:?missing from .env}" in out
    assert "is not valid; nothing was installed" in out
    assert synced.effects(calls) == ["check compose mediaserver"]
    assert synced.installed(CONF).read_bytes().endswith(b"# drift\n")


def test_compose_errors_mask_service_env_files(synced):
    synced.drift(COMPOSE)
    (synced.root / "opt/mediaserver/austin-calendar/.env").write_text(
        "ANTHROPIC_API_KEY='sk-SEKRIT30'\n")
    (synced.state / "compose-config-fail").write_text(
        "error: bad value sk-SEKRIT30 in env file\n")
    rc, out, _ = synced.run()
    assert rc == 1
    assert MARK not in out
    assert "/opt/mediaserver/austin-calendar/.env:ANTHROPIC_API_KEY" in out


def test_compose_errors_hidden_when_an_env_file_cannot_be_parsed(synced):
    synced.drift(COMPOSE)
    (synced.root / "opt/mediaserver/health/.env").write_text(
        "TOKEN='SEKRIT31 unterminated\n")
    (synced.state / "compose-config-fail").write_text(
        "line 1: unterminated quoted value 'SEKRIT31 unterminated\n")
    rc, out, _ = synced.run()
    assert rc == 1
    assert MARK not in out
    assert "its output is not shown: cannot parse TOKEN in " \
        "/opt/mediaserver/health/.env" in out


def test_service_env_files_are_found():
    assert deploy.service_env_files("mediaserver") == [
        "/opt/mediaserver/austin-calendar/.env", "/opt/mediaserver/health/.env"]


def test_compose_validation_uses_server_env_and_project_dir(synced):
    synced.drift(COMPOSE)
    rc, out, calls = synced.run()
    assert rc == 0, out
    (call,) = [c["argv"] for c in calls if c["argv"][:2] == ["docker", "compose"]
               and "config" in c["argv"]]
    assert call[call.index("-f") + 1] == str(
        synced.repo / "stacks/mediaserver/docker-compose.yml")
    assert call[call.index("--project-directory") + 1] == str(
        synced.root / "opt/mediaserver")
    assert call[call.index("--env-file") + 1] == str(
        synced.root / "opt/mediaserver/.env")
    assert call[-2:] == ["config", "-q"]


def test_compose_validation_ignores_shell_variables(synced):
    synced.drift(COMPOSE)
    env = dict(synced.env, OPENVPN_PASSWORD="from-shell",
               COMPOSE_PROJECT_NAME="wrong")
    log = synced.tmp / "env-check"
    # Record the environment compose would see.
    shim = synced.bin / "shim"
    shim.write_text(shim.read_text().replace(
        'if name == "docker":',
        'if name == "docker" and "config" in args:\n'
        f'    Path({str(log)!r}).write_text(json.dumps(dict(os.environ)))\n'
        'if name == "docker":', 1))
    rc, out, _ = synced.run(env=env)
    assert rc == 0, out
    seen = json.loads(log.read_text())
    assert "OPENVPN_PASSWORD" not in seen
    assert "COMPOSE_PROJECT_NAME" not in seen


@pytest.mark.skipif(shutil.which("docker") is None, reason="no docker CLI")
def test_compose_validation_with_real_compose(synced):
    if subprocess.run(["docker", "compose", "version"],
                      capture_output=True).returncode:
        pytest.skip("no docker compose")
    env = dict(synced.env, SHIM_REAL_DOCKER=shutil.which("docker"))
    synced.drift(COMPOSE)
    rc, out, _ = synced.run(env=env)
    assert rc == 0, out
    # A value missing from .env fails validation, and nothing is installed.
    values = dict(FAKE_ENV["mediaserver"])
    del values["KIMAI_DB_PASSWORD"]
    synced.write_env("mediaserver", values)
    synced.drift(COMPOSE)
    rc, out, _ = synced.run(env=env)
    assert rc == 1, out
    assert "KIMAI_DB_PASSWORD" in out
    assert MARK not in out
    assert synced.installed(COMPOSE).read_bytes().endswith(b"# drift\n")


def test_authelia_config_validated_against_candidate(synced):
    synced.drift("/opt/mediaserver/authelia/configuration.yml")
    rc, out, calls = synced.run()
    assert rc == 0, out
    (call,) = [c["argv"] for c in calls if "run" in c["argv"]]
    cand = synced.repo / "stacks/mediaserver/authelia/configuration.yml"
    assert f"{cand}:/config/configuration.yml:ro" in call
    assert call[call.index("-f") + 1] == str(
        synced.repo / "stacks/mediaserver/docker-compose.yml")
    assert call[-4:] == ["authelia", "validate-config", "--config",
                         "/config/configuration.yml"]
    assert "--rm" in call and "--no-deps" in call


def test_invalid_authelia_config_stops_before_installing(synced):
    synced.drift("/opt/mediaserver/authelia/configuration.yml")
    (synced.state / "authelia-validate-fail").write_text("error: bad key")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "configuration.yml is not valid" in out
    assert synced.effects(calls) == ["check authelia"]
    # The live file was never touched.
    assert synced.installed("/opt/mediaserver/authelia/configuration.yml"
                            ).read_bytes().endswith(b"# drift\n")


# --------------------------------------------------------------------------
# Follow-up actions fire only for their files.


@pytest.mark.parametrize("path, expected", [
    ("/etc/systemd/system/drain-branch.timer",
     ["install etc/systemd/system/drain-branch.timer",
      "sudo systemctl daemon-reload"]),
    ("/etc/systemd/system/mount-das.service",
     ["install etc/systemd/system/mount-das.service",
      "sudo systemctl daemon-reload"]),
    ("/etc/smartd.conf",
     ["install etc/smartd.conf", "sudo systemctl try-restart smartd.service"]),
    ("/etc/conf.d/smartd",
     ["install etc/conf.d/smartd", "sudo systemctl try-restart smartd.service"]),
    ("/usr/local/bin/das-thermal-shutdown",
     ["install usr/local/bin/das-thermal-shutdown",
      "sudo systemctl try-restart smartd.service"]),
    ("/etc/nut/ups.conf", ["install etc/nut/ups.conf"]),
    ("/usr/local/bin/relay", ["install usr/local/bin/relay"]),
    (CONF, ["exec swag nginx -t", "exec swag nginx -s reload"]),
    ("/opt/mediaserver/authelia/configuration.yml",
     ["check authelia", "restart authelia"]),
    ("/opt/mediaserver/scrutiny/config/collector.yaml", ["restart scrutiny"]),
    (COMPOSE, ["check compose mediaserver", "check authelia",
               "sudo systemctl reload mediaserver.service"]),
    ("/opt/pihole/docker-compose.yml",
     ["check compose pihole",
      "sudo systemctl reload docker-compose@pihole.service"]),
])
def test_follow_up_actions_fire_only_for_their_files(synced, path, expected):
    synced.drift(path)
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls) == expected
    if path.startswith("/etc/nut/"):
        assert "NUT config changed" in out
    if path.startswith("/etc/systemd/system/"):
        assert "restarting them is a manual decision" in out
        assert os.path.basename(path) in out


def test_deluge_scripts_copied_only_when_different(synced):
    p = synced.state / "containers/deluge" / DELUGE.lstrip("/")
    p.write_text("old\n")
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls) == [f"cp deluge:{DELUGE}"]
    assert p.read_bytes() == synced.repo_bytes("containers/deluge" + DELUGE)


def test_deluge_scripts_recopied_when_the_reload_recreates_it(synced):
    (synced.state / "reload-recreates-deluge").touch()
    synced.drift(COMPOSE)
    rc, out, calls = synced.run()
    assert rc == 0, out
    effects = synced.effects(calls)
    assert effects[effects.index("sudo systemctl reload mediaserver.service")
                   + 1:] == [f"cp deluge:{n}" for n in sorted(
                       "/usr/local/bin/" + p.name for p in
                       (synced.repo / "containers/deluge/usr/local/bin").iterdir())]


def test_docker_errors_are_not_taken_for_a_stopped_container(synced):
    (synced.state / "docker-denied").touch()
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert "docker inspect deluge failed: permission denied" in out


def test_deluge_not_running_is_reported(synced):
    (synced.state / "running/deluge").unlink()
    synced.drift(CONF)
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert "deluge is not running" in out
    assert not any(e.startswith("cp ") for e in synced.effects(calls))


def test_container_restart_skipped_when_not_running(synced):
    (synced.state / "running/scrutiny").unlink()
    synced.drift("/opt/mediaserver/scrutiny/config/collector.yaml")
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls) == []
    assert "scrutiny is not running" in out


def test_no_actions_installs_and_lists_follow_ups(synced):
    for path in ["/etc/smartd.conf", COMPOSE, CONF,
                 "/etc/systemd/system/drain-branch.timer",
                 "/opt/mediaserver/authelia/configuration.yml"]:
        synced.drift(path)
    (synced.state / "units/mediaserver.service").write_text("inactive\n")
    rc, out, calls = synced.run("--no-actions")
    assert rc == 0, out
    assert synced.effects(calls) == [
        "check compose mediaserver", "check authelia", "exec swag nginx -t",
        "install etc/smartd.conf",
        "install etc/systemd/system/drain-branch.timer"]
    for cmd in ["sudo systemctl daemon-reload",
                "sudo systemctl try-restart smartd.service",
                "docker exec swag nginx -s reload",
                "sudo systemctl reload mediaserver.service",
                "docker restart authelia"]:
        assert cmd in out
    assert synced.installed(COMPOSE).read_bytes() == synced.repo_bytes(
        "stacks/mediaserver/docker-compose.yml")


def test_no_actions_follow_ups_are_done_by_the_next_run(synced):
    # Otherwise the next run finds the files in sync and says so, while
    # smartd (or authelia) still runs the old config.
    synced.drift("/etc/smartd.conf")
    rc, out, calls = synced.run("--no-actions")
    assert rc == 0, out
    assert synced.effects(calls) == ["install etc/smartd.conf"]
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert "pending  /etc/smartd.conf" in out
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls) == ["sudo systemctl try-restart smartd.service"]
    rc, out, _ = synced.run()
    assert "Already in sync" in out


def test_pihole_reload_skipped_when_inactive(synced):
    (synced.state / "units/docker-compose@pihole.service").write_text("failed\n")
    synced.drift("/opt/pihole/docker-compose.yml")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "docker-compose@pihole.service is failed" in out
    assert synced.effects(calls) == ["check compose pihole"]


# --------------------------------------------------------------------------
# Guards on the mediaserver reload.


def _block_inactive(w):
    (w.state / "units/mediaserver.service").write_text("inactive\n")
    return "mediaserver.service is inactive, not active"


def _block_unmounted(w):
    (w.state / "mountpoints").write_text("")
    return "/mnt/merged is not a mountpoint"


def _block_drain_active(w):
    (w.state / "units/drain-branch.service").write_text("active\n")
    return "drain-branch.service is active"


def _block_drain_activating(w):
    (w.state / "units/drain-branch.service").write_text("activating\n")
    return "drain-branch.service is activating"


def _block_needs_recovery(w):
    (w.root / "var/lib/drain-branch/needs-recovery").touch()
    return "/var/lib/drain-branch/needs-recovery exists"


def _block_stopped(w):
    (w.root / "run/drain-branch.stopped").touch()
    return "/run/drain-branch.stopped exists"


@pytest.mark.parametrize("block", [
    _block_inactive, _block_unmounted, _block_drain_active,
    _block_drain_activating, _block_needs_recovery, _block_stopped])
def test_mediaserver_reload_guards(synced, block):
    reason = block(synced)
    synced.drift(COMPOSE)
    synced.drift("/opt/mediaserver/authelia/configuration.yml")
    rc, out, calls = synced.run()
    assert rc == 1, out
    assert reason in out
    assert "NOT applied" in out
    assert "sudo systemctl reload mediaserver.service" in out
    assert "docker restart authelia" in out
    effects = synced.effects(calls)
    assert "sudo systemctl reload mediaserver.service" not in effects
    assert "restart authelia" not in effects
    # The new file stays installed.
    assert synced.installed(COMPOSE).read_bytes() == synced.repo_bytes(
        "stacks/mediaserver/docker-compose.yml")


def test_compose_change_alone_runs_authelia_validation(synced):
    # A typo in an AUTHELIA_*_FILE path passes compose config; only Authelia
    # itself notices it.
    synced.drift(COMPOSE)
    (synced.state / "authelia-validate-fail").write_text("error: no such file")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "configuration.yml is not valid" in out
    assert synced.effects(calls) == ["check compose mediaserver", "check authelia"]
    assert synced.installed(COMPOSE).read_bytes().endswith(b"# drift\n")


def test_stale_authelia_is_recreated_by_a_reload_not_restarted(synced):
    # The compose file was installed by an earlier run, but authelia still
    # runs the old definition: restarting it would keep the old environment.
    (synced.state / "container-hash").write_text("old")
    synced.drift("/opt/mediaserver/authelia/configuration.yml")
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls) == [
        "check authelia", "sudo systemctl reload mediaserver.service",
        "restart authelia"]


def test_stale_authelia_keeps_its_yaml_when_reload_is_blocked(synced):
    # Installed, the new YAML would meet the old container's environment as
    # soon as on-failure restarted it.
    (synced.state / "container-hash").write_text("old")
    (synced.state / "units/drain-branch.service").write_text("active\n")
    synced.drift("/opt/mediaserver/authelia/configuration.yml")
    synced.drift(COMPOSE)
    synced.drift(CONF)
    rc, out, calls = synced.run()
    assert rc == 1
    assert "drain-branch.service is active" in out
    assert "/opt/mediaserver/authelia/configuration.yml and /opt/mediaserver/" \
        "docker-compose.yml NOT installed" in out
    for held in ("/opt/mediaserver/authelia/configuration.yml", COMPOSE):
        assert synced.installed(held).read_bytes().endswith(b"# drift\n")
    # The rest still goes in.
    assert synced.effects(calls) == ["exec swag nginx -t",
                                     "exec swag nginx -s reload"]
    (synced.state / "units/drain-branch.service").write_text("inactive\n")
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls)[-2:] == [
        "sudo systemctl reload mediaserver.service", "restart authelia"]


def test_authelia_yaml_is_rolled_back_when_the_compose_file_fails(synced):
    # The YAML alone would meet the old container's environment at its next
    # restart: it goes in only together with the compose file.
    yaml = "/opt/mediaserver/authelia/configuration.yml"
    synced.drift(yaml)
    synced.drift(COMPOSE)
    old_yaml = synced.installed(yaml).read_bytes()
    os.link(synced.installed(COMPOSE), synced.tmp / "compose-elsewhere.yml")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "hard links" in out
    assert f"{yaml} was rolled back" in out
    assert synced.installed(yaml).read_bytes() == old_yaml
    assert synced.installed(COMPOSE).read_bytes().endswith(b"# drift\n")
    assert synced.effects(calls) == ["check compose mediaserver",
                                     "check authelia"]
    # Nothing is left half-applied for the next run to finish.
    rc, out, _ = synced.run("--diff")
    assert "pending" not in out


def test_authelia_not_restarted_when_compose_install_did_not_happen(
        world, monkeypatch):
    # As after an install that stopped before the compose file: the new YAML
    # is in place, the compose file is not, and authelia runs the old one.
    monkeypatch.setenv("PATH", world.env["PATH"])
    monkeypatch.setenv("SHIM_STATE", str(world.state))
    monkeypatch.setenv("SHIM_LOG", str(world.log))
    world.installed(COMPOSE).parent.mkdir(parents=True, exist_ok=True)
    world.installed(COMPOSE).write_text("services: {}\n")
    (world.state / "container-hash").write_text("old")
    d = deploy.Deploy(deploy.Host(world.root), [], deploy.Redactor(), True)
    deploy._running.clear()
    d.apply_authelia(None)
    assert any("authelia was NOT restarted" in p for p in d.pending)
    calls = [json.loads(line) for line in world.log.read_text().splitlines()]
    assert world.effects(calls) == []


def test_sudo_is_primed_before_anything_is_written(synced):
    synced.drift("/etc/smartd.conf")
    synced.drift(CONF)
    (synced.state / "sudo-v-fail").touch()
    rc, out, calls = synced.run()
    assert rc == 1
    assert "nothing was installed" in out
    assert synced.effects(calls) == []
    assert synced.installed(CONF).read_bytes().endswith(b"# drift\n")


def test_docker_stopped_during_the_sudo_prompt_is_not_woken(synced):
    synced.drift("/etc/smartd.conf")
    synced.drift(CONF)
    (synced.state / "sudo-v-stops-docker").touch()
    rc, out, calls = synced.run()
    assert rc == 1
    assert "swag is not running" in out
    argvs = [c["argv"] for c in calls]
    prompt = argvs.index(["sudo", "-v"])
    assert not [a for a in argvs[prompt:] if a[0] == "docker"]


def test_no_docker_command_runs_while_docker_is_stopped(synced, monkeypatch):
    monkeypatch.setenv("PATH", synced.env["PATH"])
    monkeypatch.setenv("SHIM_STATE", str(synced.state))
    monkeypatch.setenv("SHIM_LOG", str(synced.log))
    (synced.state / "units/docker.service").write_text("inactive\n")
    with pytest.raises(deploy.Fail, match="docker.service is not running"):
        deploy.run(["docker", "exec", "swag", "nginx", "-s", "reload"])
    # compose config reads files only, so validation still runs.
    assert deploy.run(["docker", "compose", "-p", "x", "config", "-q"],
                      capture="text").returncode == 0


def test_no_sudo_prompt_for_changes_that_need_none(synced):
    synced.drift(CONF)
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert not any(c["argv"][0] == "sudo" for c in calls)


def test_reload_checks_run_after_the_prompt_and_reload_never_prompts(synced):
    synced.drift(COMPOSE)
    rc, out, calls = synced.run()
    assert rc == 0, out
    argvs = [c["argv"] for c in calls if not c["via_sudo"]]
    reload = argvs.index(["sudo", "-n", "systemctl", "reload",
                          "mediaserver.service"])
    last_prompt = max(i for i, a in enumerate(argvs) if a == ["sudo", "-v"])
    checks = [i for i, a in enumerate(argvs)
              if a[0] == "mountpoint" or a[-1] == "drain-branch.service"]
    assert checks and last_prompt < min(checks) and max(checks) < reload


def test_mediaserver_reload_then_authelia_restart(synced):
    synced.drift(COMPOSE)
    synced.drift("/opt/mediaserver/authelia/configuration.yml")
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls) == [
        "check compose mediaserver", "check authelia",
        "sudo systemctl reload mediaserver.service", "restart authelia"]


# --------------------------------------------------------------------------
# nginx -t


def test_nginx_failure_rolls_back_and_aborts(synced):
    conf_rel = "stacks/mediaserver/swag/nginx/proxy-confs/sonarr.subdomain.conf"
    old_conf = synced.installed(CONF).read_bytes()
    synced.commit(conf_rel, old_conf.decode() + "broken {\n")
    new_rel = "stacks/mediaserver/swag/nginx/proxy-confs/new.subdomain.conf"
    synced.commit(new_rel, "server {}\n")
    synced.drift("/etc/smartd.conf")
    (synced.state / "nginx-t").write_text("fail\nok\n")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "rolled back" in out
    assert "nginx -t after the rollback: ok" in out
    assert synced.installed(CONF).read_bytes() == old_conf
    new_path = synced.installed(
        "/opt/mediaserver/swag/nginx/proxy-confs/new.subdomain.conf")
    assert not new_path.exists()
    (stashed,) = (synced.root / "opt/mediaserver/.deploy-backups").glob(
        "*/rejected/swag/nginx/proxy-confs/new.subdomain.conf")
    assert stashed.read_text() == "server {}\n"
    assert synced.effects(calls) == ["exec swag nginx -t", "exec swag nginx -t"]
    assert synced.installed("/etc/smartd.conf").read_bytes().endswith(b"# drift\n")


def test_confs_are_rolled_back_when_nginx_t_cannot_run(synced, monkeypatch):
    # dockerd stops after swag was found running: the confs written since
    # are untested and must not stay live (a re-run would see them in sync).
    old_conf = synced.installed(CONF).read_bytes() + b"# drift\n"
    synced.installed(CONF).write_bytes(old_conf)
    rel = "stacks/mediaserver/swag/nginx/proxy-confs/sonarr.subdomain.conf"
    e = deploy.Entry(rel, "stack", CONF, stack="mediaserver")
    e.old, e.status = old_conf, "changed"

    def docker_stopped():
        raise deploy.Fail("docker.service is not running, so `docker exec "
                          "swag nginx -t` was not run")
    monkeypatch.setattr(deploy, "container_running", lambda name: True)
    monkeypatch.setattr(deploy, "nginx_test", docker_stopped)
    d = deploy.Deploy(deploy.Host(synced.root), [e], deploy.Redactor(), True)
    with pytest.raises(deploy.Fail, match="nginx -t could not run.*rolled back"):
        d.install_proxy_confs([e])
    assert synced.installed(CONF).read_bytes() == old_conf
    assert CONF not in d.changed


def test_failed_conf_write_rolls_back_the_ones_already_written(synced):
    first = "/opt/mediaserver/swag/nginx/proxy-confs/radarr.subdomain.conf"
    old_first = synced.installed(first).read_bytes() + b"# drift\n"
    synced.installed(first).write_bytes(old_first)
    # The second conf cannot be rewritten in place: it has another link.
    synced.drift(CONF)
    os.link(synced.installed(CONF), synced.tmp / "elsewhere.conf")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "hard links" in out
    assert "rolled back" in out
    assert synced.installed(first).read_bytes() == old_first
    assert (synced.tmp / "elsewhere.conf").read_bytes().endswith(b"# drift\n")
    assert synced.effects(calls) == ["exec swag nginx -t"]


def test_conf_symlink_is_not_written_through(synced):
    target = synced.tmp / "outside.conf"
    target.write_bytes(synced.installed(CONF).read_bytes() + b"# drift\n")
    synced.installed(CONF).unlink()
    synced.installed(CONF).symlink_to(target)
    rc, out, _ = synced.run()
    assert rc == 1
    assert "is a symlink" in out
    assert target.read_bytes().endswith(b"# drift\n")


def test_symlinked_directory_is_not_written_through(synced):
    # O_NOFOLLOW guards only the last component.
    scrutiny = synced.installed("/opt/mediaserver/scrutiny")
    outside = synced.tmp / "outside-scrutiny"
    scrutiny.rename(outside)
    scrutiny.symlink_to(outside)
    collector = outside / "config/collector.yaml"
    collector.write_bytes(collector.read_bytes() + b"# drift\n")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "scrutiny is a symlink; refusing to write through it" in out
    assert collector.read_bytes().endswith(b"# drift\n")
    assert synced.effects(calls) == []


def test_failed_in_place_write_puts_old_bytes_back(tmp_path, monkeypatch):
    host = deploy.Host(tmp_path)
    target = "/opt/mediaserver/x.conf"
    p = host.path(target)
    p.parent.mkdir(parents=True)
    p.write_bytes(b"old contents\n")
    e = types.SimpleNamespace(target=target, old=b"old contents\n",
                              data=b"new" * 100, stack="mediaserver")
    real, calls = deploy._rewrite, []

    def disk_full_once(fd, data):
        calls.append(data)
        if len(calls) == 1:
            os.write(fd, data[:5])
            raise OSError(errno.ENOSPC, "No space left on device")
        real(fd, data)
    monkeypatch.setattr(deploy, "_rewrite", disk_full_once)
    with pytest.raises(deploy.Fail, match="old contents were put back"):
        deploy.write_stack_file(host, e)
    assert p.read_bytes() == b"old contents\n"


@pytest.mark.parametrize("old", [b"old, and longer than the new bytes\n", None])
def test_signal_during_a_write_waits_for_the_whole_file(tmp_path, monkeypatch,
                                                        old):
    # Killed between the write and the truncate, an in-place write would
    # leave the new bytes followed by the old tail.
    host = deploy.Host(tmp_path)
    target = "/opt/mediaserver/x.conf"
    p = host.path(target)
    p.parent.mkdir(parents=True)
    if old is not None:
        p.write_bytes(old)
    e = types.SimpleNamespace(target=target, old=old, data=b"new\n",
                              stack="mediaserver")
    events, real_fsync = [], os.fsync

    def fsync_then_signal(fd):
        os.kill(os.getpid(), signal.SIGTERM)
        real_fsync(fd)
        events.append("written")

    def on_term(*_):
        events.append(("signal", p.read_bytes()))
    monkeypatch.setattr(deploy.os, "fsync", fsync_then_signal)
    previous = signal.signal(signal.SIGTERM, on_term)
    try:
        deploy.write_stack_file(host, e)
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert events == ["written", ("signal", b"new\n")]


def test_new_stack_files_are_readable_whatever_the_umask(tmp_path):
    # Authelia (UID 1012) must read a configuration.yml written by jstarr.
    host = deploy.Host(tmp_path)
    (tmp_path / "opt/mediaserver").mkdir(parents=True)
    target = "/opt/mediaserver/authelia/sub/configuration.yml"
    e = types.SimpleNamespace(target=target, old=None, data=b"x: 1\n",
                              stack="mediaserver")
    old_umask = os.umask(0o077)
    try:
        deploy.write_stack_file(host, e)
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(host.path(target).stat().st_mode) == 0o644
    for d in ("/opt/mediaserver/authelia", "/opt/mediaserver/authelia/sub"):
        assert stat.S_IMODE(host.path(d).stat().st_mode) == 0o755


def test_failed_new_file_write_leaves_nothing(tmp_path, monkeypatch):
    host = deploy.Host(tmp_path)
    e = types.SimpleNamespace(target="/opt/mediaserver/new.conf", old=None,
                              data=b"x" * 10, stack="mediaserver")

    def disk_full(fd, data):
        os.write(fd, data[:3])
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(deploy, "_rewrite", disk_full)
    with pytest.raises(OSError):
        deploy.write_stack_file(host, e)
    assert not host.path(e.target).exists()


def test_nginx_still_failing_after_rollback_says_so(synced):
    synced.drift(CONF)
    (synced.state / "nginx-t").write_text("fail\nfail\n")
    rc, out, _ = synced.run()
    assert rc == 1
    assert "STILL FAILING" in out


def test_failed_install_still_runs_follow_ups_for_installed_files(synced):
    synced.drift("/etc/smartd.conf")
    synced.drift("/opt/mediaserver/scrutiny/config/collector.yaml")
    synced.drift("/usr/local/bin/relay")
    (synced.state / "sudo-install-fail").write_text("relay")
    rc, out, calls = synced.run()
    assert rc == 1, out
    assert "install stopped: installing /usr/local/bin/relay failed" in out
    assert synced.effects(calls) == [
        "install etc/smartd.conf", "install usr/local/bin/relay",
        "sudo systemctl try-restart smartd.service"]
    # Files after the failure were left for the next run.
    assert synced.installed(
        "/opt/mediaserver/scrutiny/config/collector.yaml"
    ).read_bytes().endswith(b"# drift\n")


def test_stopped_smartd_is_not_started(synced):
    (synced.state / "units/smartd.service").write_text("inactive\n")
    synced.drift("/etc/smartd.conf")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "smartd.service is inactive, so it was not restarted" in out
    assert synced.effects(calls) == ["install etc/smartd.conf"]


def test_failed_follow_up_is_redone_by_the_next_run(synced):
    synced.drift("/etc/systemd/system/drain-branch.timer")
    (synced.state / "systemctl-results").write_text("fail\n")
    rc, out, _ = synced.run()
    assert rc == 1
    assert "daemon-reload failed" in out
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert "pending  /etc/systemd/system/drain-branch.timer" in out
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls) == ["sudo systemctl daemon-reload"]
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert "Already in sync" in out


def test_follow_up_error_is_recorded_for_the_next_run(synced):
    collector = "/opt/mediaserver/scrutiny/config/collector.yaml"
    synced.drift(collector)
    (synced.state / "inspect-denied").mkdir()
    (synced.state / "inspect-denied/scrutiny").touch()
    rc, out, calls = synced.run()
    assert rc == 1
    assert "follow-ups stopped: docker inspect scrutiny failed" in out
    assert "restart scrutiny" not in synced.effects(calls)
    (synced.state / "inspect-denied/scrutiny").unlink()
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert f"pending  {collector}" in out
    assert synced.effects(calls) == ["restart scrutiny"]


def test_deferred_mediaserver_reload_is_redone_by_the_next_run(synced):
    (synced.state / "units/drain-branch.service").write_text("active\n")
    synced.drift(COMPOSE)
    rc, out, _ = synced.run()
    assert rc == 1
    assert "NOT applied" in out
    (synced.state / "units/drain-branch.service").write_text("inactive\n")
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert "sudo systemctl reload mediaserver.service" in synced.effects(calls)


@pytest.mark.parametrize("name", ["compose.yaml", "docker-compose.override.yml"])
def test_shadowing_compose_file_blocks_its_stack(synced, name):
    shadow = synced.root / "opt/pihole" / name
    shadow.write_text("services: {}\n")
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert f"shadow   /opt/pihole/{name}" in out
    synced.drift("/opt/pihole/docker-compose.yml")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "nothing was installed" in out
    assert synced.effects(calls) == []
    assert shadow.exists()
    # Other stacks still deploy.
    shadow.rename(synced.tmp / name)
    synced.run()
    shadow.parent.joinpath(name).write_text("services: {}\n")
    synced.drift(CONF)
    rc, out, _ = synced.run()
    assert rc == 0, out


def test_compose_file_setting_in_env_blocks_its_stack(synced):
    # compose reads COMPOSE_FILE from the stack's .env when run without -f,
    # as the units run it, so the unit would run another file.
    env = synced.root / "opt/pihole/.env"
    env.write_text(env.read_text() + "COMPOSE_FILE=./legacy-pihole.yml\n")
    rc, out, _ = synced.run("--diff")
    assert rc == 1
    assert "shadow   /opt/pihole/.env sets COMPOSE_FILE" in out
    synced.drift("/opt/pihole/docker-compose.yml")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "nothing was installed" in out
    assert synced.effects(calls) == []


def test_shadow_that_appears_later_blocks_a_pending_reload(synced):
    (synced.state / "units/drain-branch.service").write_text("active\n")
    synced.drift(COMPOSE)
    rc, out, _ = synced.run()
    assert rc == 1
    assert "NOT applied" in out
    (synced.state / "units/drain-branch.service").write_text("inactive\n")
    (synced.root / "opt/mediaserver/compose.override.yml").write_text(
        "services: {}\n")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "shadow   /opt/mediaserver/compose.override.yml" in out
    assert "sudo systemctl reload mediaserver.service" not in \
        synced.effects(calls)


def test_reload_blockers_include_shadows(synced, monkeypatch):
    monkeypatch.setenv("PATH", synced.env["PATH"])
    monkeypatch.setenv("SHIM_STATE", str(synced.state))
    monkeypatch.setenv("SHIM_LOG", str(synced.log))
    (synced.root / "opt/mediaserver/compose.yaml").write_text("services: {}\n")
    why = deploy.mediaserver_reload_blockers(deploy.Host(synced.root))
    assert any(w.startswith("shadow: /opt/mediaserver/compose.yaml") for w in why)


def test_nginx_reload_that_keeps_the_old_config_is_pending(synced):
    synced.drift(CONF)
    (synced.state / "nginx-keeps-old-config").touch()
    rc, out, calls = synced.run()
    assert rc == 1
    assert "started no new workers after the reload" in out
    (synced.state / "nginx-keeps-old-config").unlink()
    rc, out, calls = synced.run()
    assert rc == 0, out
    assert synced.effects(calls) == ["exec swag nginx -s reload"]


def test_proxy_confs_wait_for_swag(synced):
    (synced.state / "running/swag").unlink()
    synced.drift(CONF)
    synced.drift("/etc/smartd.conf")
    rc, out, calls = synced.run()
    assert rc == 1
    assert "swag is not running" in out
    assert synced.installed(CONF).read_bytes().endswith(b"# drift\n")
    assert synced.effects(calls) == [
        "install etc/smartd.conf", "sudo systemctl try-restart smartd.service"]


def test_proxy_confs_waiting_for_swag_skip_preflight(synced):
    # A fresh host: swag has not run yet, so its directory is not ready for
    # the confs. That must not stop everything else.
    if os.geteuid() == 0:
        pytest.skip("root writes everywhere")
    (synced.state / "running/swag").unlink()
    swag = synced.installed("/opt/mediaserver/swag")
    shutil.rmtree(swag)
    swag.mkdir(mode=0o555)
    swag.chmod(0o555)
    try:
        synced.drift("/etc/smartd.conf")
        rc, out, calls = synced.run()
    finally:
        swag.chmod(0o755)
    assert rc == 1
    assert "not writable" not in out
    assert "swag is not running" in out
    assert synced.effects(calls) == [
        "install etc/smartd.conf", "sudo systemctl try-restart smartd.service"]


# --------------------------------------------------------------------------
# The command runner never touches the DAS chain.


@pytest.mark.parametrize("argv", [
    ["systemctl", "start", "mount-das.service"],
    ["systemctl", "stop", "mount-das"],
    ["sudo", "systemctl", "restart", "mergerfs.service"],
    ["sudo", "systemctl", "--no-block", "start", "mediaserver.service"],
    ["sudo", "systemctl", "try-restart", "mediaserver"],
    ["sudo", "systemctl", "reload-or-restart", "mediaserver.service"],
    ["sudo", "systemctl", "kill", "mergerfs.service"],
    ["sudo", "systemctl", "stop", "docker.service"],
    ["sudo", "systemctl", "restart", "smartd.service", "mount-das.service"],
    ["sudo", "systemctl", "restart", "smartd.service"],
    ["sudo", "systemctl", "start", "smartd.service"],
    ["sudo", "systemctl", "isolate", "rescue.target"],
    ["sudo", "systemctl", "reload", "mergerfs.service"],
    ["docker", "compose", "up", "-d"],
    ["docker", "compose", "-f", "x.yml", "down"],
    ["docker", "compose", "--project-directory", "/opt", "restart"],
    ["docker", "restart", "deluge"],
    ["docker", "stop", "jellyfin"],
    ["docker", "start", "authelia"],
    ["sudo", "-n", "systemctl", "restart", "mount-das.service"],
    ["sudo", "-u", "root", "systemctl", "stop", "mergerfs"],
    ["sudo", "-s"],
])
def test_runner_refuses(argv):
    with pytest.raises(deploy.Refused):
        deploy.check_allowed(argv)
    with pytest.raises(deploy.Refused):
        deploy.run(argv)


@pytest.mark.parametrize("argv", [
    ["sudo", "systemctl", "daemon-reload"],
    ["sudo", "systemctl", "try-restart", "smartd.service"],
    ["sudo", "systemctl", "reload", "mediaserver.service"],
    ["sudo", "systemctl", "reload", "docker-compose@pihole.service"],
    ["systemctl", "is-active", "mediaserver.service"],
    ["docker", "restart", "authelia"],
    ["docker", "compose", "-f", "x", "--project-directory", "y", "-p",
     "mediaserver", "--env-file", "z", "config", "-q"],
    ["docker", "compose", "-f", "x", "run", "--rm", "authelia"],
    ["docker", "exec", "swag", "nginx", "-t"],
    ["sudo", "install", "-m", "0644", "a", "b"],
    ["sudo", "-v"],
    ["sudo", "-n", "systemctl", "reload", "mediaserver.service"],
])
def test_runner_allows(argv):
    deploy.check_allowed(argv)


def test_source_has_no_other_way_to_run_commands():
    src = DEPLOY.read_text()
    assert src.count("subprocess.run(") == 1
    for banned in ("os.system", "os.exec", "os.spawn", "Popen", "check_output",
                   "check_call", "getoutput"):
        assert banned not in src, banned


# --------------------------------------------------------------------------
# Secret masking units.


def test_redactor_merges_overlapping_secrets():
    red = deploy.Redactor()
    red.add("abcd", "${A}")
    red.add("cdef", "${B}")
    assert red("x abcdef y abcd z") == "x ${A}${B} y ${A} z"


def test_redactor_covers_yaml_quoting():
    red = deploy.Redactor()
    red.add("it's $x \"q\" \\", "${V}")
    for pasted in ["it's $$x \"q\" \\", "it''s $$x \"q\" \\",
                   "it's $$x \\\"q\\\" \\\\", "it's $x \"q\" \\"]:
        assert red(f"a: {pasted}") == "a: ${V}", pasted


def test_parse_dotenv_follows_compose_quoting():
    text = textwrap.dedent("""\
        # comment
        A='lit $x #y'
        export B="dq \\" \\\\ \\$z"
        C=plain #comment
        D="unterminated
        E='a\\'b'
        F='x\\\\'
        G='x\\'
        """)
    got = {k: v for k, _, v in deploy.parse_dotenv(text)}
    assert got == {"A": "lit $x #y", "B": "dq \" \\ $z", "C": "plain",
                   "D": None, "E": "a'b", "F": "x\\\\", "G": None}


def test_parse_dotenv_reads_colon_assignments_and_flags_bad_lines():
    # compose 5.8 accepts KEY: value, and quotes a bad line in its error.
    text = "A: 'colon v'\nexport B : x=y\nINHERITED\nnot a name!\nC!D=1\n"
    got = list(deploy.parse_dotenv(text))
    assert [(k, v) for k, _, v in got] == [
        ("A", "colon v"), ("B", "x=y"), (None, None), (None, None)]


def test_compose_errors_hidden_for_an_unterminated_colon_assignment(synced):
    synced.drift(COMPOSE)
    (synced.root / "opt/mediaserver/austin-calendar/.env").write_text(
        "TOKEN: 'SEKRIT32 unterminated\n")
    (synced.state / "compose-config-fail").write_text(
        "line 2: unterminated quoted value 'SEKRIT32 unterminated\n")
    rc, out, _ = synced.run()
    assert rc == 1
    assert MARK not in out
    assert "its output is not shown: cannot parse TOKEN in " \
        "/opt/mediaserver/austin-calendar/.env" in out


# --------------------------------------------------------------------------
# Local and remote invocation.


def test_refuses_dirty_tree(world):
    (world.repo / "stray").write_text("x")
    rc, out, calls = world.run()
    assert rc == 1
    assert "not clean" in out
    assert calls == []


def test_fake_root_needs_the_shim_flag(world):
    env = dict(world.env)
    del env["DEPLOY_TEST_SHIMS"]
    rc, out, calls = world.run("--diff", env=env)
    assert rc == 2
    assert "DEPLOY_TEST_SHIMS=1" in out
    assert calls == []


def test_expect_commit_mismatch_refused(world):
    rc, out, calls = world.run("--expect-commit", "0" * 40)
    assert rc == 1
    assert "expected 000000000000" in out
    assert world.effects(calls) == []


@pytest.fixture
def remote(world):
    origin = world.tmp / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)],
                   check=True)
    git(world.repo, "remote", "add", "origin", str(origin))
    git(world.repo, "push", "-q", "origin", "main")
    env = dict(world.env, DEPLOY_HOST="fake-server-host")
    del env["DEPLOY_ROOT"]
    return world, env


def test_remote_runs_over_ssh(remote):
    world, env = remote
    head = git(world.repo, "rev-parse", "HEAD").strip()
    rc, out, calls = world.run("--diff", env=env)
    assert rc == 0, out
    (call,) = calls
    assert call["argv"][:3] == ["ssh", "-t", "fake-server-host"]
    cmd = call["argv"][3]
    assert cmd.startswith("cd ~/Source/mediaserver && git pull --ff-only && ")
    assert f'[ "$(git rev-parse HEAD)" = {head} ]' in cmd
    assert '[ -z "$(git status --porcelain)" ]' in cmd
    assert cmd.endswith(f" && ./deploy --local --expect-commit {head} --diff")


@pytest.fixture
def server_clone(remote):
    world, env = remote
    clone = world.tmp / "server-clone"
    git(world.tmp, "clone", "-q", str(world.tmp / "origin.git"), str(clone))
    env.update(DEPLOY_CLONE=str(clone), SHIM_SSH_ROOT=str(world.root))
    return world, env, clone


def test_remote_runs_the_server_clone(server_clone):
    world, env, clone = server_clone
    rc, out, _ = world.run("--diff", env=env)
    assert rc == 1, out  # nothing is installed on the fake server yet
    assert f"from {clone}\n" in out
    assert "new      /etc/smartd.conf" in out


@pytest.mark.parametrize("spoil", ["ahead", "dirty"])
def test_remote_refuses_a_spoiled_server_clone(server_clone, spoil):
    world, env, clone = server_clone
    if spoil == "ahead":
        (clone / "deploy").write_text("#!/bin/sh\necho RAN-UNVERIFIED\n")
        git(clone, "commit", "-q", "-am", "local change")
    else:
        (clone / "stray").write_text("x\n")
    rc, out, calls = world.run("--diff", env=env)
    assert rc == 1
    assert "not a clean checkout" in out
    assert "RAN-UNVERIFIED" not in out
    assert [c["argv"][0] for c in calls] == ["ssh"]


def test_remote_clone_override(remote):
    world, env = remote
    env["DEPLOY_CLONE"] = "/srv/my clone"
    rc, out, calls = world.run(env=env)
    assert rc == 0, out
    assert calls[0]["argv"][3].startswith("cd '/srv/my clone' && ")


def test_remote_refuses_unpushed_head(remote):
    world, env = remote
    world.commit("stacks/pihole/docker-compose.yml", "services: {}\n")
    rc, out, calls = world.run(env=env)
    assert rc == 1
    assert "is not origin/main" in out
    assert calls == []


def test_remote_refuses_dirty_tree(remote):
    world, env = remote
    (world.repo / "host/etc/smartd.conf").write_text("edited\n")
    rc, out, calls = world.run(env=env)
    assert rc == 1
    assert "not clean" in out
    assert calls == []
