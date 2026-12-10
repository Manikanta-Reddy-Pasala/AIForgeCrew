"""Closing a team run must never delete work that exists nowhere else: a failed
``git add`` is a SealError (not "nothing left"), and NEW untracked files still
in the worktree count as pending, so ``worktree remove --force`` is skipped."""
from __future__ import annotations

import os
import subprocess

import pytest

from aiforge_core.runtime import team_run_life as life
from aiforge_core.runtime import team_workspace as tw
from aiforge_core.runtime.parallel_subtasks import _protected as prot


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True)


def _repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    (path / "money.py").write_text("def fmt(x):\n    return str(x)\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return os.path.realpath(str(path))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path / "cfg"))
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "t")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "t@t")
    monkeypatch.setitem(life._SWEPT, "done", True)
    yield
    prot._REG.clear()
    tw._RUNS.clear()
    life._PARKED.clear()
    life._CONSENT.clear()
    life._EXCL.clear()


def _failing_add(monkeypatch):
    real = tw._git

    def _fake(args, cwd, timeout=60):
        if args and args[0] == "add":
            return subprocess.CompletedProcess(["git", *args], 128, "",
                                               "fatal: index.lock exists")
        return real(args, cwd, timeout)
    monkeypatch.setattr(tw, "_git", _fake)


def test_a_failed_add_is_a_seal_error(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "r")
    ws = tw.open_run(repo, "fix", apply=False)
    with open(os.path.join(ws.cwd, "new_module.py"), "w") as fh:
        fh.write("x = 1\n")
    _failing_add(monkeypatch)
    with pytest.raises(tw.SealError):
        tw.seal(ws.cwd)


def test_close_keeps_the_worktree_when_the_add_fails(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "r")
    ws = tw.open_run(repo, "fix", apply=False)
    new = os.path.join(ws.cwd, "new_module.py")
    with open(new, "w") as fh:
        fh.write("x = 1\n")
    _failing_add(monkeypatch)
    tw.close_quiet(ws)
    assert os.path.isfile(new)


def test_close_keeps_new_untracked_files_it_could_not_commit(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "r")
    ws = tw.open_run(repo, "fix", apply=False)
    new = os.path.join(ws.cwd, "new_module.py")
    with open(new, "w") as fh:
        fh.write("x = 1\n")
    # seal is skipped (an unexpected error before it) — the new file was never
    # committed, so the worktree must stay.
    monkeypatch.setattr(tw, "seal", lambda *a, **k: [])
    tw.close_quiet(ws)
    assert os.path.isfile(new)


def test_a_clean_close_still_removes_the_worktree(tmp_path):
    repo = _repo(tmp_path / "r")
    ws = tw.open_run(repo, "fix", apply=False)
    with open(os.path.join(ws.cwd, "new_module.py"), "w") as fh:
        fh.write("x = 1\n")
    tw.close_quiet(ws)
    assert not os.path.isdir(ws.cwd)
