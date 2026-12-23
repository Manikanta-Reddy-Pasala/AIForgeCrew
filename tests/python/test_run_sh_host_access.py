"""run.sh --host-access: a host-side, one-start opt-in."""
from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from .test_run_sh_admin_role import _GUARD_ANSWERS, RUN_SH, _run

pytestmark = pytest.mark.skipif(not os.path.exists("/var/run/docker.sock"),
                                reason="run.sh checks for the docker socket")


@pytest.fixture
def box(tmp_path: Path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "docker.log"
    fake = bindir / "docker"
    fake.write_text(f'#!/bin/sh\necho "$* | ARGS=$AIFORGE_RUN_ARGS" >> "{log}"\n'
                    + _GUARD_ANSWERS + "exit 0\n")
    fake.chmod(0o755)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "host-bridge.py").write_text(
        (RUN_SH.parent / "scripts/host-bridge.py").read_text())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"AIFORGE_IN_SANDBOX": "0", "AIFORGE_KEEP_AWAKE": "0",
           "XDG_CONFIG_HOME": str(tmp_path / "xdg"), "AIFORGE_HOST_BRIDGE_PORT": str(port),
           "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}

    def run(*args, **extra):
        log.write_text("")
        proc = _run(tmp_path, list(args), {**env, "AIFORGE_NETWORK": "guarded", **extra})
        return proc, [ln for ln in log.read_text().splitlines() if " up -d " in ln]
    run.cfg = tmp_path / "xdg/aiforge"
    yield run
    run("--stop")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_off_by_default(box):
    proc, up = box()
    assert proc.returncode == 0, proc.stderr
    assert "compose.host.yml" not in up[0]
    assert not (box.cfg / "host-bridge.pid").exists()


def test_on_for_this_start_and_off_again(box):
    proc, up = box("--host-access", "--dev")
    assert proc.returncode == 0, proc.stderr
    assert "-f docker/compose.host.yml" in up[0] and "ARGS=--dev" in up[0]
    assert "host access is ON" in proc.stderr
    token = box.cfg / "host-bridge.token"
    assert token.stat().st_mode & 0o777 == 0o600 and len(token.read_text().strip()) == 64
    pid = int((box.cfg / "host-bridge.pid").read_text())
    assert _alive(pid)
    proc, up = box()                                    # the next start, without it
    assert proc.returncode == 0 and "compose.host.yml" not in up[0]
    assert not _alive(pid)


def test_stop_stops_the_helper(box):
    box("--host-access")
    pid = int((box.cfg / "host-bridge.pid").read_text())
    box("--stop")
    assert not _alive(pid)


def test_refused_with_isolated(box):
    proc, up = box("--host-access", "--isolated", AIFORGE_NETWORK="")
    assert proc.returncode == 1 and up == []
    assert "--host-access cannot be combined" in proc.stderr
