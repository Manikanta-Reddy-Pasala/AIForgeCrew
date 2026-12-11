"""Jupyter notebooks are read and edited as cells (notebook_read / notebook_edit
/ notebook_run), never as hand-escaped JSON: the other cells, the metadata and
the file's own JSON layout come back byte for byte."""
from __future__ import annotations

import builtins
import json
from collections import OrderedDict

import pytest

from aiforge_core.runtime.tools import notebook as NB


def _nb(cells=None, minor=5):
    return {
        "cells": cells if cells is not None else [
            {"cell_type": "markdown", "id": "intro001", "metadata": {},
             "source": ["# Título\n", "naïve résumé ✓"]},
            {"cell_type": "code", "execution_count": 3, "id": "load0002",
             "metadata": {"tags": ["keep"]},
             "outputs": [{"name": "stdout", "output_type": "stream", "text": ["hi\n"]}],
             "source": ["import math\n", "x = math.pi\n", "print('hi')"]},
            {"cell_type": "code", "execution_count": None, "id": "plot0003",
             "metadata": {}, "outputs": [], "source": "y = x * 2"},
        ],
        "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python",
                                    "name": "python3"},
                     "language_info": {"name": "python", "version": "3.12.1"}},
        "nbformat": 4, "nbformat_minor": minor,
    }


def _jupyter_text(nb) -> str:
    """What Jupyter itself writes: sorted keys, indent 1, raw unicode, newline."""
    return json.dumps(nb, sort_keys=True, indent=1, ensure_ascii=False) + "\n"


def _save(tmp_path, text, name="a.ipynb", newline=""):
    p = tmp_path / name
    with open(p, "w", encoding="utf-8", newline=newline) as fh:
        fh.write(text)
    return p


@pytest.mark.parametrize("dump", [
    lambda nb: _jupyter_text(nb),
    lambda nb: json.dumps(nb, indent=2) + "\n",                  # ascii escapes, unsorted
    lambda nb: json.dumps(nb, indent=4, ensure_ascii=False),     # no final newline
    lambda nb: json.dumps(nb),                                   # one line
    lambda nb: json.dumps(nb, separators=(",", ":")),            # compact
    lambda nb: _jupyter_text(nb).replace("\n", "\r\n"),          # CRLF
    lambda nb: "﻿" + _jupyter_text(nb),                     # BOM
])
def test_an_untouched_notebook_dumps_back_to_its_exact_bytes(tmp_path, dump):
    text = dump(_nb())
    p = _save(tmp_path, text)
    nb, layout, err = NB.load(str(p))
    assert not err and layout.exact
    assert NB._dumps(nb, layout).encode("utf-8") == p.read_bytes()


def test_replace_one_cell_keeps_every_other_cell_byte_for_byte(tmp_path):
    raw = _jupyter_text(_nb())
    p = _save(tmp_path, raw)
    out = NB.edit_notebook(str(p), [{"op": "replace", "index": 2, "source": "y = x * 3\nprint(y)"}])
    assert out["ok"] and out["changed"]
    after = p.read_text(encoding="utf-8")
    # the only lines that differ are those of the edited cell's source
    before_lines, after_lines = raw.splitlines(), after.splitlines()
    changed = [ln for ln in after_lines if ln not in before_lines]
    assert changed and all("y = x * 3" in ln or "print(y)" in ln for ln in changed), changed
    got = json.loads(after)
    want = _nb()
    want["cells"][2]["source"] = "y = x * 3\nprint(y)"          # was a string: stays one
    assert got == want
    assert after.endswith("\n") and "naïve résumé ✓" in after    # unicode not escaped


def test_list_sources_stay_lists_and_code_outputs_are_cleared(tmp_path):
    p = _save(tmp_path, _jupyter_text(_nb()))
    NB.edit_notebook(str(p), [{"cell_id": "load0002", "old_text": "math.pi",
                               "new_text": "math.tau"}])
    cell = json.loads(p.read_text())["cells"][1]
    assert cell["source"] == ["import math\n", "x = math.tau\n", "print('hi')"]
    assert cell["outputs"] == [] and cell["execution_count"] is None
    assert cell["metadata"] == {"tags": ["keep"]}


def test_insert_delete_set_type_and_clear(tmp_path):
    p = _save(tmp_path, _jupyter_text(_nb()))
    out = NB.edit_notebook(str(p), [
        {"op": "insert", "index": 1, "cell_type": "markdown", "source": "## Load\ntext"},
        {"op": "insert", "source": "z = 1"},                       # append
        {"op": "delete", "cell_id": "plot0003"},
        {"op": "set_type", "index": 0, "cell_type": "raw"},
        {"op": "clear_outputs", "cell_id": "load0002"},
    ])
    assert out["ok"], out
    nb = json.loads(p.read_text())
    types = [c["cell_type"] for c in nb["cells"]]
    assert types == ["raw", "markdown", "code", "code"]
    new_md, appended = nb["cells"][1], nb["cells"][3]
    # this notebook mixes list and string sources: a new cell takes the string form
    assert NB._source_text(new_md["source"]) == "## Load\ntext" and "outputs" not in new_md
    assert len(new_md["id"]) == 8 and new_md["id"] not in ("intro001", "load0002")
    assert appended["outputs"] == [] and appended["execution_count"] is None
    assert nb["cells"][2]["outputs"] == []
    assert "plot0003" not in p.read_text()
    assert list(new_md) == sorted(new_md)            # Jupyter's sorted key layout


def test_a_failing_op_writes_nothing(tmp_path):
    raw = _jupyter_text(_nb())
    p = _save(tmp_path, raw)
    out = NB.edit_notebook(str(p), [{"op": "replace", "index": 0, "source": "ok"},
                                    {"op": "delete", "index": 9}])
    assert not out["ok"] and "op 1" in out["error"] and "out of range" in out["error"]
    assert p.read_text(encoding="utf-8") == raw
    assert not NB.edit_notebook(str(p), [{"op": "replace", "cell_id": "nope", "source": "x"}])["ok"]
    assert not NB.edit_notebook(str(p), [{"op": "explode", "index": 0}])["ok"]
    assert not NB.edit_notebook(str(p), [{"op": "insert", "cell_type": "sql", "source": "x"}])["ok"]
    assert p.read_text(encoding="utf-8") == raw


def test_validation_without_nbformat(monkeypatch):
    real_import = builtins.__import__

    def no_nbformat(name, *a, **k):
        if name == "nbformat":
            raise ImportError("no")
        return real_import(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_nbformat)
    assert NB.validate(_nb()) == ""
    bad = _nb()
    bad["cells"][2].pop("outputs")
    assert "outputs" in NB.validate(bad)
    dup = _nb()
    dup["cells"][2]["id"] = "load0002"
    assert "duplicate id" in NB.validate(dup)
    md = _nb()
    md["cells"][0]["outputs"] = []
    assert "markdown" in NB.validate(md)


def test_old_notebook_without_ids_gets_no_ids(tmp_path):
    cells = [{"cell_type": "code", "execution_count": None, "metadata": {},
              "outputs": [], "source": ["a = 1"]}]
    p = _save(tmp_path, _jupyter_text(_nb(cells, minor=2)))
    assert NB.edit_notebook(str(p), [{"op": "insert", "source": "b = 2"}])["ok"]
    assert all("id" not in c for c in json.loads(p.read_text())["cells"])


def test_read_shows_cells_and_narrows(tmp_path):
    p = _save(tmp_path, _jupyter_text(_nb()))
    out = NB.read_notebook(str(p))
    assert out["ok"] and out["cell_count"] == 3 and out["kernel"] == "python3"
    assert out["cells"][1]["source"] == "import math\nx = math.pi\nprint('hi')"
    assert "[stdout] hi" in out["cells"][1]["outputs"]
    assert [c["index"] for c in NB.read_notebook(str(p), cells="1-2")["cells"]] == [1, 2]
    assert [c["index"] for c in NB.read_notebook(str(p), cells=[-1])["cells"]] == [2]
    assert not NB.read_notebook(str(_save(tmp_path, "{oops", "b.ipynb")))["ok"]


def test_create_a_new_notebook(tmp_path):
    p = tmp_path / "new.ipynb"
    out = NB.edit_notebook(str(p), [{"op": "insert", "cell_type": "markdown", "source": "# T"},
                                    {"op": "insert", "source": "print(1)"}], create=True)
    assert out["ok"] and out["created"]
    nb = json.loads(p.read_text())
    assert nb["nbformat"] == 4 and len(nb["cells"]) == 2 and NB.validate(nb) == ""


def test_run_writes_outputs_back_with_a_fake_kernel(tmp_path):
    p = _save(tmp_path, _jupyter_text(_nb()))
    seen = []

    def fake(code, timeout):
        seen.append(code)
        n = len(seen)
        if "y = x" in code:
            return {"ok": False, "error": True, "execution_count": n, "outputs": [
                {"output_type": "error", "ename": "NameError", "evalue": "x",
                 "traceback": ["\x1b[31mNameError\x1b[0m: x"]}]}
        return {"ok": True, "execution_count": n, "outputs": [
            {"output_type": "stream", "name": "stdout", "text": "hi\n"}]}
    out = NB.run_notebook(str(p), execute=fake)
    assert not out["ok"] and "cell 2 raised" in out["error"]
    nb = json.loads(p.read_text())
    assert nb["cells"][1]["execution_count"] == 1
    assert nb["cells"][2]["outputs"][0]["ename"] == "NameError"
    assert nb["cells"][0]["source"] == ["# Título\n", "naïve résumé ✓"]
    assert NB.validate(nb) == ""


def test_run_saves_outputs_as_lines_like_jupyter(tmp_path):
    cells = [{"cell_type": "code", "execution_count": None, "id": "c1", "metadata": {},
              "outputs": [], "source": ["print('a')\n", "print('b')"]}]
    p = _save(tmp_path, _jupyter_text(_nb(cells)))
    NB.run_notebook(str(p), execute=lambda code, t: {"ok": True, "execution_count": 1, "outputs": [
        {"output_type": "stream", "name": "stdout", "text": "a\nb\n"},
        {"output_type": "execute_result", "execution_count": 1, "metadata": {},
         "data": {"text/plain": "42", "image/png": "iVBOR"}}]})
    outs = json.loads(p.read_text())["cells"][0]["outputs"]
    assert outs[0]["text"] == ["a\n", "b\n"]
    assert outs[1]["data"] == {"text/plain": ["42"], "image/png": "iVBOR"}


def test_run_does_not_overwrite_a_notebook_changed_during_the_run(tmp_path):
    p = _save(tmp_path, _jupyter_text(_nb()))
    edited = _nb()
    edited["cells"][2]["source"] = "y = x * 3  # edited while running"

    def fake(code, timeout):
        # someone saves the notebook while a cell runs
        _save(tmp_path, _jupyter_text(edited))
        return {"ok": True, "execution_count": 1, "outputs": [
            {"output_type": "stream", "name": "stdout", "text": "hi\n"}]}
    out = NB.run_notebook(str(p), execute=fake)
    assert out["ok"] is False and out["changed_on_disk"] is True
    assert "NOT saved" in out["error"] and out["ran"]
    assert p.read_text() == _jupyter_text(edited)          # their edit survives
    assert [x.name for x in tmp_path.iterdir()] == ["a.ipynb"]


def test_run_unchanged_file_still_writes(tmp_path):
    p = _save(tmp_path, _jupyter_text(_nb()))
    out = NB.run_notebook(str(p), cells="1", execute=lambda c, t: {
        "ok": True, "execution_count": 7, "outputs": []})
    assert out["ok"] and json.loads(p.read_text())["cells"][1]["execution_count"] == 7


def test_writes_use_a_unique_temp_file_and_keep_the_mode(tmp_path, monkeypatch):
    import os
    import tempfile
    p = _save(tmp_path, _jupyter_text(_nb()))
    os.chmod(p, 0o640)
    # a stale temp under the old fixed name must not be touched
    stale = tmp_path / "a.ipynb.aiforge-tmp"
    stale.write_text("other writer")
    names = []
    real = tempfile.mkstemp

    def spy(*a, **kw):
        fd, name = real(*a, **kw)
        names.append(name)
        return fd, name
    monkeypatch.setattr(NB.tempfile, "mkstemp", spy)
    NB.edit_notebook(str(p), [{"op": "replace", "index": 2, "source": "y = 1"}])
    NB.edit_notebook(str(p), [{"op": "replace", "index": 2, "source": "y = 2"}])
    assert len(names) == 2 and names[0] != names[1]
    assert all(os.path.dirname(n) == str(tmp_path) for n in names)
    assert stale.read_text() == "other writer"
    assert oct(os.stat(p).st_mode & 0o777) == "0o640"
    assert sorted(x.name for x in tmp_path.iterdir()) == ["a.ipynb", "a.ipynb.aiforge-tmp"]


def test_a_failed_write_leaves_no_temp_file(tmp_path, monkeypatch):
    p = _save(tmp_path, _jupyter_text(_nb()))

    def boom(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(NB.os, "replace", boom)
    with pytest.raises(OSError):
        NB._write(str(p), "{}")
    assert [x.name for x in tmp_path.iterdir()] == ["a.ipynb"]


def test_new_file_mode_never_touches_the_process_umask(tmp_path, monkeypatch):
    import os

    def no_umask(*a):
        raise AssertionError("os.umask must not be called (process-wide race)")
    monkeypatch.setattr(NB.os, "umask", no_umask)
    monkeypatch.setattr(NB, "_current_umask", lambda: 0o027)
    p = tmp_path / "new.ipynb"
    NB._write(str(p), "{}")
    assert p.read_text() == "{}"
    assert oct(os.stat(p).st_mode & 0o777) == "0o640"


def test_current_umask_is_read_without_setting_it(monkeypatch):
    def no_umask(*a):
        raise AssertionError("os.umask must not be called")
    monkeypatch.setattr(NB.os, "umask", no_umask)
    got = NB._current_umask()
    assert 0 <= got <= 0o777
    real_open = builtins.open

    def no_proc(path, *a, **kw):
        if str(path) == "/proc/self/status":
            raise OSError("no procfs")
        return real_open(path, *a, **kw)
    monkeypatch.setattr(builtins, "open", no_proc)
    assert NB._current_umask() == 0o022


def test_run_with_the_real_kernel(tmp_path):
    pytest.importorskip("jupyter_client")
    pytest.importorskip("ipykernel")
    from aiforge_core.runtime.tools import ipython_kernel as K
    cells = [{"cell_type": "code", "execution_count": None, "id": "c1", "metadata": {},
              "outputs": [], "source": "a = 20 + 1\nprint('a is', a)"},
             {"cell_type": "code", "execution_count": None, "id": "c2", "metadata": {},
              "outputs": [], "source": "a * 2"}]
    p = _save(tmp_path, _jupyter_text(_nb(cells)))
    try:
        out = NB.run_notebook(str(p), run_id="nbtest", timeout=60)
    finally:
        K.destroy_kernel("nbtest")
    assert out["ok"], out
    nb = json.loads(p.read_text())
    assert "a is 21" in "".join(nb["cells"][0]["outputs"][0]["text"])
    res = nb["cells"][1]["outputs"][0]
    assert res["output_type"] == "execute_result" and res["data"]["text/plain"] == "42"
    assert NB.validate(nb) == ""


# ─────────────────────────── chat side ─────────────────────────────────────

def test_chat_file_tools_point_at_the_notebook_tools(tmp_path):
    from aiforge_core.runtime.chat_agent._shell import (
        _t_file_patch, _t_file_read, _t_file_write, _t_read_files)
    raw = _jupyter_text(_nb())
    _save(tmp_path, raw)
    cwd = str(tmp_path)
    r = _t_file_read({"path": "a.ipynb"}, cwd)
    assert r["cells"][1]["id"] == "load0002" and "notebook_edit" in r["note"]
    assert json.loads(_t_file_read({"path": "a.ipynb", "full": True}, cwd)["content"])
    assert "--- cell 1 [code] id=load0002" in _t_read_files({"paths": ["a.ipynb"]}, cwd)["content"]
    # a text patch that breaks the JSON is refused with the notebook tools named
    bad = _t_file_patch({"path": "a.ipynb", "old_text": '"cells": [', "new_text": '"cells": [,'}, cwd)
    assert bad["error"] == "notebook_invalid" and "notebook_edit" in bad["hint"]
    assert (tmp_path / "a.ipynb").read_text(encoding="utf-8") == raw
    assert _t_file_write({"path": "b.ipynb", "content": '{"cells": 1}'}, cwd)["ok"] is False
    assert _t_file_write({"path": "c.ipynb", "content": _jupyter_text(_nb())}, cwd)["ok"]
    assert _t_file_write({"path": "d.ipynb", "content": "{", "force": True}, cwd)["ok"]


def test_chat_notebook_tools(tmp_path):
    from aiforge_core.runtime.chat_agent._registry import TOOLS
    _save(tmp_path, _jupyter_text(_nb()))
    cwd = str(tmp_path)
    assert TOOLS["notebook_read"]({"path": "a.ipynb", "cells": "0"}, cwd)["cells"][0]["id"] == "intro001"
    # {index, source} without op: replace or insert? A live run meant insert
    # and overwrote a cell, so it is asked, not guessed.
    out = TOOLS["notebook_edit"]({"path": "a.ipynb", "index": 0, "source": "# New"}, cwd)
    assert not out["ok"] and '"op": "insert"' in out["error"]
    out = TOOLS["notebook_edit"]({"path": "a.ipynb", "op": "replace", "index": 0,
                                  "source": "# New"}, cwd)
    assert out["ok"], out
    assert out["edits"][0]["was"] == "markdown: # Título"
    assert json.loads((tmp_path / "a.ipynb").read_text())["cells"][0]["source"] == ["# New"]
    out = TOOLS["notebook_edit"]({"path": "a.ipynb", "ops": json.dumps(
        [{"op": "delete", "index": 0}])}, cwd)
    assert out["ok"] and out["cell_count"] == 2
    assert TOOLS["notebook_edit"]({"path": "x.py", "ops": [{}]}, cwd)["ok"] is False
    assert TOOLS["notebook_read"]({"path": "missing.ipynb"}, cwd)["ok"] is False


def test_notebook_tools_are_gated_like_other_writes():
    from aiforge_core.runtime import scope_guard
    from aiforge_core.runtime.chat_agent._registry import _READONLY_TOOLS
    from aiforge_core.runtime.chat_agent._tools._families import named_families
    from aiforge_core.runtime.tools import tool_policy
    from aiforge_core.runtime.tools.mutating import FILE_WRITE_TOOLS, writes_files
    assert {"notebook_edit", "notebook_run"} <= FILE_WRITE_TOOLS
    assert writes_files("notebook_edit", {"path": "a.ipynb"})
    assert "notebook_read" in _READONLY_TOOLS and "notebook_edit" not in _READONLY_TOOLS
    assert scope_guard._path_from_args("notebook_edit", {"path": "nb/a.ipynb"}) == ["nb/a.ipynb"]
    assert tool_policy.decide("notebook_read", {"path": "a.ipynb"})["policy"] == tool_policy.ALLOW
    assert tool_policy.decide("notebook_run", {"path": "a.ipynb"})["policy"] != tool_policy.ALLOW
    assert "notebook" in named_families("fix the cell in analysis.ipynb")


def test_scope_allowlist_blocks_a_notebook_edit_outside_it(tmp_path):
    from aiforge_core.runtime import chat_agent as ca
    _save(tmp_path, _jupyter_text(_nb()))
    raw = (tmp_path / "a.ipynb").read_bytes()
    steps = iter(['ACTION: notebook_edit\nARGS_JSON: {"path": "a.ipynb", "ops": '
                  '[{"op": "delete", "index": 0}]}', "FINAL: done"])
    evs = list(ca.run_chat_agent([{"role": "user", "content": "edit"}], cwd=str(tmp_path),
                                 complete_fn=lambda role, convo: next(steps),
                                 scope_globs=["src/**"]))
    res = [e["result"] for e in evs if e.get("type") == "tool" and e["name"] == "notebook_edit"]
    assert res and res[0].get("error") == "scope_violation"
    assert (tmp_path / "a.ipynb").read_bytes() == raw


def test_layout_detection_prefers_sorted_keys():
    nb = OrderedDict(json.loads(_jupyter_text(_nb()), object_pairs_hook=OrderedDict))
    layout = NB._Layout(1, False, True, False, True)
    assert NB._dumps(nb, layout) == _jupyter_text(_nb())
