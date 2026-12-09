"""update-deluge-port reads the Gluetun API key from its file correctly.

docker is a PATH shim: `docker exec -i gluetun ...` records the key it is
fed on stdin and answers with a forwarded port; the deluge exec succeeds.
"""

import os
from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "host/usr/local/bin/update-deluge-port"

SHIM = r'''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if args[:3] == ["exec", "-i", "gluetun"]:
    with open(os.environ["SHIM_KEY_OUT"], "w") as f:
        f.write(sys.stdin.read())
    print('{"port": 51413}')
sys.exit(0)
'''


@pytest.fixture
def env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "docker"
    shim.write_text(SHIM)
    shim.chmod(0o755)
    e = {k: v for k, v in os.environ.items() if not k.startswith("GLUETUN_")}
    e.update(PATH=f"{bin_dir}:{os.environ['PATH']}",
             GLUETUN_API_KEY_FILE=str(tmp_path / "gluetun-api-key"),
             SHIM_KEY_OUT=str(tmp_path / "key-seen"))
    return e


def run(env):
    proc = subprocess.run([str(SCRIPT)], env=env, capture_output=True, text=True)
    return proc.returncode, proc.stdout + proc.stderr


def test_key_keeps_inner_spaces_and_drops_the_newline(env):
    Path(env["GLUETUN_API_KEY_FILE"]).write_text("  my key with spaces\n")
    rc, out = run(env)
    assert rc == 0, out
    assert Path(env["SHIM_KEY_OUT"]).read_text() == "my key with spaces\n"
    assert "my key" not in out


def test_unreadable_key_file_says_so(env):
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    key = Path(env["GLUETUN_API_KEY_FILE"])
    key.write_text("k\n")
    key.chmod(0)
    rc, out = run(env)
    assert rc == 1
    assert f"cannot read {key}" in out
    assert not Path(env["SHIM_KEY_OUT"]).exists()


def test_missing_key_is_reported(env):
    rc, out = run(env)
    assert rc == 1
    assert "no Gluetun API key found" in out
