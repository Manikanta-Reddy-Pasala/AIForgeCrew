"""The chat grep tool and codegraph never read model text as a program option.

ripgrep's ``--pre=CMD`` runs CMD on every file it searches. The grep tool put
the pattern straight onto rg's command line, so a pattern of ``--pre=rm``
deleted the files it searched (found in a review of run_script; the direct
tool call had the same hole).
"""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from aiforge_core.runtime.chat_agent._tools import _grep


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "a.txt").write_text("hello --pre=x world\n")
    (tmp_path / "b.txt").write_text("nothing\n")
    return tmp_path


def test_pattern_and_path_are_never_options(tree, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/rg")
    monkeypatch.setattr(_grep.subprocess, "run", fake_run)
    _grep._ripgrep("--pre=rm", "-weird-dir", None, 10)
    cmd = seen["cmd"]
    i = cmd.index("-e")
    assert cmd[i + 1] == "--pre=rm"
    assert cmd[i + 2] == "--" and cmd[i + 3] == "-weird-dir"


@pytest.mark.skipif(not shutil.which("rg"), reason="ripgrep not installed")
def test_a_pre_pattern_runs_nothing_with_real_ripgrep(tree):
    marker = tree / "ran.marker"
    script = tree.parent / f"pre-{os.getpid()}.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat \"$1\"\n")
    script.chmod(0o755)
    hits = _grep._ripgrep(f"--pre={script}", str(tree), None, 10)
    assert not marker.exists()
    assert all("--pre" in h for h in hits or [])
    assert (tree / "a.txt").exists() and (tree / "b.txt").exists()


def test_python_fallback_skips_symlinked_files(tree, tmp_path_factory):
    secret = tmp_path_factory.mktemp("outside") / "credentials"
    secret.write_text("SECRETKEY=1\n")
    (tree / "link").symlink_to(secret)
    hits, _, err = _grep._python_grep("SECRETKEY", str(tree), str(tree), None, 10)
    assert not err and hits == []


def test_codegraph_refuses_option_like_queries(monkeypatch):
    from aiforge_core.runtime.tools import codegraph
    monkeypatch.setattr(codegraph, "_bin", lambda: "/usr/bin/codegraph")
    called = []
    monkeypatch.setattr(codegraph.subprocess, "run",
                        lambda *a, **k: called.append(a))
    res = codegraph._run(["query", "--evil"], None)
    assert not res["ok"] and "may not start with '-'" in res["error"]
    assert not called


def test_python_fallback_runs_in_a_child_with_a_time_limit(tree, monkeypatch):
    """A catastrophic regex must not hold the server thread: the fallback is
    a child process killed at the limit."""
    (tree / "c.txt").write_text("a" * 40 + "!\n")
    monkeypatch.setattr(_grep, "_FALLBACK_TIMEOUT_S", 2)
    import time
    t0 = time.monotonic()
    hits, _, err = _grep._python_grep_bounded(r"(a+)+$", str(tree), str(tree), None, 10)
    assert time.monotonic() - t0 < 10
    assert hits == [] and "took over" in err


def test_python_fallback_in_the_child_finds_matches(tree):
    hits, truncated, err = _grep._python_grep_bounded("world", str(tree), str(tree), None, 10)
    assert not err and not truncated
    assert hits == ["a.txt:1:hello --pre=x world"]
