"""A project whose tools cannot be installed was not tested: no verdict.

A C++ repo on a box without a compiler, where sudo was off (no-new-privileges),
ended with "checks still FAIL (toolchain install failed)".
"""
import pathlib
import types

import pytest
import yaml

from aiforge_core.runtime.chat_agent._turn import _outcomes as oc
from aiforge_core.runtime.parallel_subtasks._reconcile import _integration as ig
from aiforge_core.runtime.parallel_subtasks._reconcile import _testrun as tr
from aiforge_core.runtime.tools import ensure_runtime as er
from aiforge_core.runtime.tools import project_runner as pr

ROOT = pathlib.Path(__file__).resolve().parents[3]
NO_TOOLS = {"ok": False, "results": {
    "cmake": {"present": False, "error": "x\nsudo cannot work here"},
    "make": {"present": True, "error": None}}}


@pytest.fixture
def cpp(tmp_path, monkeypatch):
    (tmp_path / "CMakeLists.txt").write_text("")
    (tmp_path / "tests").mkdir()
    monkeypatch.setattr(er, "ensure_runtime", lambda tools: NO_TOOLS)
    return str(tmp_path)


def test_missing_tools_are_named_and_give_no_verdict(cpp):
    res = pr.project("test", cpp)
    assert res["ok"] is False and res["toolchain_missing"] is True
    assert res["error"] == "toolchain not installed: cmake (sudo cannot work here)"
    assert tr._project_test_output(cpp) == (None, res["error"])


def test_a_real_failure_beside_missing_tools_still_fails(cpp, monkeypatch):
    pathlib.Path(cpp, "go.mod").write_text("")
    pathlib.Path(cpp, "Cargo.toml").write_text("")
    monkeypatch.setattr(er, "ensure_runtime",
                        lambda tools: NO_TOOLS if tools == ["cargo"] else {"ok": True})
    monkeypatch.setattr(pr, "_exec", lambda cmd, cwd, t: {
        "cmd": cmd, "ok": False, "code": 1, "output": "--- FAIL: TestX"})
    res = pr.project("test", cpp)
    assert "toolchain_missing" not in res
    ok, out = tr._project_test_output(cpp)
    assert ok is False and "FAIL: TestX" in out


def _finish(monkeypatch, verdict, rounds=0):
    monkeypatch.setattr(oc, "_project_verify", lambda st, cwd: verdict)
    monkeypatch.setattr(oc, "_small_and_tested", lambda st, cwd: False)
    monkeypatch.setattr(oc, "content_fingerprint", lambda cwd: "fp")
    monkeypatch.setattr(oc._gaming, "note_test_result", lambda *a: None)
    st = types.SimpleNamespace(edits_made=1, verify_rounds=rounds, convo=[],
                               verify_prev_fails=None, verify_stalls=0)
    step = {"text": "Built it."}
    gen = oc._verify_fix(st, step, "/x", False, False)
    sig = None
    while True:
        try:
            next(gen)
        except StopIteration as stop:
            sig = stop.value
            break
    return sig, step["text"], st


@pytest.mark.parametrize("rounds", [0, 99])
def test_the_answer_says_not_run_instead_of_fail(monkeypatch, rounds):
    sig, text, st = _finish(
        monkeypatch, (None, "toolchain not installed: cmake (no root)"), rounds)
    assert sig is None and st.convo == []          # no fix round
    assert "could not run" in text and "cmake (no root)" in text
    assert "still FAIL" not in text and text.endswith("Built it.")


def test_other_no_verdicts_add_nothing(monkeypatch):
    assert _finish(monkeypatch, (None, "whatever"))[1] == "Built it."


def test_a_real_failure_is_still_sent_back(monkeypatch):
    sig, _text, st = _finish(monkeypatch, (False, "2 failed, 1 passed"))
    assert sig == "continue" and st.convo


def test_team_mode_does_not_repair_code_for_missing_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(ig, "_project_test_output",
                        lambda cwd: (None, "toolchain not installed: cmake"))
    monkeypatch.setattr(ig, "_repair_loop", lambda *a: pytest.fail("repaired"))
    out: dict = {}
    list(ig._reconcile_integration(str(tmp_path), out))
    assert out["ok"] is None


def test_sudo_is_not_tried_under_no_new_privs(monkeypatch):
    monkeypatch.setenv("AIFORGE_ALLOW_SUDO_INSTALL", "1")
    monkeypatch.setattr(er, "_no_new_privs", lambda: True)
    monkeypatch.setattr(er, "_install_cmds", lambda m, p: [["sudo", "-n", "apt-get"]])
    monkeypatch.setattr(er.subprocess, "run", lambda *a, **k: pytest.fail("ran sudo"))
    assert "no-new-privileges" in er._run_install("apt-get", "cmake")


@pytest.mark.parametrize("have,extra", [("clang++", []), ("", ["g++"])])
def test_cmake_needs_some_cxx_compiler(monkeypatch, have, extra):
    monkeypatch.setattr("shutil.which", lambda c: c if c == have else None)
    assert pr._stack_plan("cmake", "/x")[0] == ["cmake", "make", *extra]


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.isolated.yml"])
def test_the_box_keeps_sudo_whatever_the_daemon_default(name):
    box = yaml.safe_load((ROOT / name).read_text())["services"]["aiforge"]
    assert box["security_opt"] == ["no-new-privileges:false"]


def test_the_host_commands_use_a_python_the_image_has():
    """The image installs python3.12 only: there is no /usr/bin/python3."""
    df = (ROOT / "Dockerfile").read_text()
    assert "exec /usr/bin/python3.12 -I" in df and "/usr/bin/python3 " not in df
