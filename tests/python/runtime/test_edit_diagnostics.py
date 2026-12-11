"""After a chat edit: the file's errors are checked within a time budget
(slower checks report on the next step), cached per file content, and only the
errors the edit ADDED reach the model."""
from __future__ import annotations

import os
import shutil
import threading
import time
from types import SimpleNamespace

import pytest

from aiforge_core.runtime import edit_diagnostics as ED
from aiforge_core.runtime import post_edit as PE
from aiforge_core.runtime.chat_agent._turn import _post_edit as T


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("AIFORGE_CHAT_POST_EDIT_DIAGNOSTICS", "AIFORGE_CHAT_EDIT_DIAGNOSTICS",
              "AIFORGE_CHAT_EDIT_DIAGNOSTICS_BUDGET_S", "AIFORGE_CHAT_POST_EDIT_FORMAT"):
        monkeypatch.delenv(k, raising=False)
    ED.clear_cache()
    yield
    ED.clear_cache()


def _bad_lines(path, cwd):
    """A fake checker: every line holding BAD is an error, at its line."""
    if not os.path.isfile(path):
        return None
    with open(path) as fh:
        return [f"{path}:{i}:1: F821 Undefined name `{ln.split()[0]}`"
                for i, ln in enumerate(fh, 1) if "BAD" in ln]


def test_new_errors_are_place_insensitive_and_counted():
    before = ["m.py:3:1: F821 Undefined name `a`", "m.py:9:1: F821 Undefined name `b`"]
    after = ["m.py:5:1: F821 Undefined name `a`",          # moved down: not new
             "m.py:11:1: F821 Undefined name `b`",
             "m.py:12:1: F821 Undefined name `b`",         # a second copy: new
             "m.py:2:1: F821 Undefined name `c`"]
    assert ED.new_errors(before, after) == after[2:]
    assert ED.new_errors(None, after) == after
    assert ED.new_errors(before, []) == []


def test_check_is_cached_per_content(monkeypatch, tmp_path):
    calls = []

    def fake(path, cwd):
        calls.append(path)
        return _bad_lines(path, cwd)
    monkeypatch.setattr(PE, "diagnostics", fake)
    f = tmp_path / "m.py"
    f.write_text("BADa = 1\n")
    assert ED.check(str(f), str(tmp_path))[0] == [f"{f}:1:1: F821 Undefined name `BADa`"]
    assert ED.check(str(f), str(tmp_path))[0] and len(calls) == 1     # same bytes: cached
    f.write_text("ok = 1\n")
    assert ED.check(str(f), str(tmp_path))[0] == [] and len(calls) == 2
    f.write_text("BADa = 1\n")                                         # back again: cached
    assert ED.check(str(f), str(tmp_path))[0] and len(calls) == 2


def test_a_slow_check_goes_on_in_the_background_and_reports_next_step(monkeypatch, tmp_path):
    gate = threading.Event()

    def slow(path, cwd):
        gate.wait(5)
        return _bad_lines(path, cwd)
    monkeypatch.setattr(PE, "diagnostics", slow)
    monkeypatch.setenv("AIFORGE_CHAT_EDIT_DIAGNOSTICS_BUDGET_S", "0.2")
    f = tmp_path / "m.py"
    f.write_text("BADx = 1\n")
    st = SimpleNamespace(convo=[{"role": "user", "content": "OBSERVATION: {}"}])
    t0 = time.monotonic()
    ev = list(T.post_edit_diagnostics(st, [("m.py", str(f))], str(tmp_path)))
    assert time.monotonic() - t0 < 2, "the step waited past its budget"
    assert any("background" in e["text"] for e in ev)
    assert list(T.deferred_errors(st, str(tmp_path))) == []           # still running
    gate.set()
    for _ in range(50):
        if st.diag_pending[str(f)]["future"].done():
            break
        time.sleep(0.05)
    ev = list(T.deferred_errors(st, str(tmp_path)))
    assert ev and "BADx" in ev[0]["text"]
    assert "finished: it introduced these errors" in st.convo[-1]["content"]


def test_a_background_result_for_a_file_edited_again_is_dropped(monkeypatch, tmp_path):
    gate = threading.Event()
    monkeypatch.setattr(PE, "diagnostics", lambda p, c: (gate.wait(5), _bad_lines(p, c))[1])
    monkeypatch.setenv("AIFORGE_CHAT_EDIT_DIAGNOSTICS_BUDGET_S", "0.1")
    f = tmp_path / "m.py"
    f.write_text("BADx = 1\n")
    st = SimpleNamespace(convo=[])
    list(T.post_edit_diagnostics(st, [("m.py", str(f))], str(tmp_path)))
    f.write_text("fixed = 1\n")
    gate.set()
    time.sleep(0.3)
    assert list(T.deferred_errors(st, str(tmp_path))) == []


def test_only_errors_the_edit_added_are_said(monkeypatch, tmp_path):
    monkeypatch.setattr(PE, "diagnostics", _bad_lines)
    f = tmp_path / "m.py"
    f.write_text("BADold = 1\nok = 2\n")
    st = SimpleNamespace(convo=[])
    T.snapshot_before(st, "file_patch", {"path": "m.py"}, str(tmp_path))
    f.write_text("x = 0\nBADold = 1\nok = 2\nBADnew = 3\n")        # old one moved down
    ev = list(T.post_edit_diagnostics(st, [("m.py", str(f))], str(tmp_path)))
    assert ev and "1 new error(s)" in ev[0]["text"]
    note = st.held_notes[-1]
    assert "BADnew" in note and "BADold" not in note.split("\n(")[0]
    assert "1 other error(s) were already in the file" in note


def test_an_edit_that_adds_no_error_says_nothing_to_the_model(monkeypatch, tmp_path):
    monkeypatch.setattr(PE, "diagnostics", _bad_lines)
    f = tmp_path / "m.py"
    f.write_text("BADold = 1\n")
    st = SimpleNamespace(convo=[])
    T.snapshot_before(st, "file_patch", {"path": "m.py"}, str(tmp_path))
    f.write_text("BADold = 1\nfine = 2\n")
    ev = list(T.post_edit_diagnostics(st, [("m.py", str(f))], str(tmp_path)))
    assert ev and "no new errors" in ev[0]["text"]
    assert not getattr(st, "held_notes", None)


def test_off_switch(monkeypatch, tmp_path):
    f = tmp_path / "m.py"
    f.write_text("print(undefined_name)\n")
    monkeypatch.setenv("AIFORGE_CHAT_EDIT_DIAGNOSTICS", "0")
    assert PE.diagnostics(str(f), str(tmp_path)) is None
    assert ED.check(str(f), str(tmp_path)) == (None, None)
    st = SimpleNamespace(convo=[])
    T.snapshot_before(st, "file_write", {"path": "m.py"}, str(tmp_path))
    assert st.pre_edit_diag == {}


def test_python_without_ruff_still_reports_a_file_that_does_not_compile(monkeypatch, tmp_path):
    monkeypatch.setattr(PE, "_ruff", lambda: None)
    monkeypatch.setattr(PE, "_pyright", lambda: None)
    f = tmp_path / "m.py"
    f.write_text("def f(:\n    pass\n")
    out = PE.diagnostics(str(f), str(tmp_path))
    assert out and "E999 SyntaxError" in out[0]
    f.write_text("def f():\n    pass\n")
    assert PE.diagnostics(str(f), str(tmp_path)) == []


@pytest.mark.skipif(PE._ruff() is None, reason="ruff not installed")
def test_real_ruff_names_an_undefined_name_once(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("import os\n\n\ndef f():\n    return missing_thing + 1\n")
    out = PE.diagnostics(str(f), str(tmp_path))
    assert len(out) == 1 and "missing_thing" in out[0] and "F821" in out[0]


@pytest.mark.skipif(shutil.which("javac") is None, reason="javac not installed")
def test_javac_errors_of_this_file_only(tmp_path):
    pkg = tmp_path / "src" / "com" / "acme"
    pkg.mkdir(parents=True)
    (pkg / "Util.java").write_text("package com.acme;\npublic class Util {\n"
                                   "  public static int twice(int x) { return 2 * x; }\n}\n")
    app = pkg / "App.java"
    app.write_text("package com.acme;\npublic class App {\n"
                   "  int go() { return Util.twice(3); }\n}\n")
    assert PE.diagnostics(str(app), str(tmp_path)) == []
    app.write_text("package com.acme;\npublic class App {\n"
                   "  int go() { return Util.thrice(3); }\n}\n")
    out = PE.diagnostics(str(app), str(tmp_path))
    assert out and "thrice" in out[0] and out[0].startswith(str(app) + ":3:")
    assert not list(tmp_path.rglob("*.class")), "javac wrote class files into the repo"


def test_js_and_java_are_known_to_the_checker_table():
    for ext in (".js", ".jsx", ".ts", ".java", ".rs", ".go", ".py"):
        assert ext in PE._CHECKERS
