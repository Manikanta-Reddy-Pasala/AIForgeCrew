"""keep(): a helper the model writes once is saved and reused as lib.<name>."""
from __future__ import annotations

import subprocess

import pytest

from aiforge_core.runtime.chat_agent._tools import _script_store as store
from aiforge_core.runtime.chat_agent._tools._script import _t_run_script

HELPER = '''
def methods_named(prefix, path="src"):
    """Every method whose name starts with prefix: (file, line, text)."""
    out = []
    for f, n, line in lib.symbol(prefix, path):
        out.append((f, n, line))
    rows = text(t.grep(prefix, path)).splitlines()
    return out or rows
'''


@pytest.fixture
def repo(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("repo")
    cfg = tmp_path_factory.mktemp("cfg")
    monkeypatch.setenv("AIFORGE_CHAT_CODE_MODE", "on")
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("AIFORGE_CHAT_SCRIPT_SANDBOX", raising=False)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def parse_x():\n    return 1\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return tmp_path


def run(repo, code):
    res = _t_run_script({"code": code}, str(repo))
    if not res["ok"] and "OS sandbox" in str(res.get("error")):
        pytest.skip("no OS sandbox here")
    return res


def test_a_kept_helper_is_saved_and_reused_by_the_next_script(repo):
    res = run(repo, HELPER + "\nprint(methods_named('parse'))\nkeep(methods_named)\n")
    assert res["ok"] and res["kept"] == ["methods_named"], res
    import os
    assert os.path.exists(os.path.join(store.helpers_dir(), "methods_named.py"))
    again = run(repo, "print(lib.methods_named('parse'))")
    assert again["ok"], again
    assert "a.py" in again["output"]
    note = store.brief()
    assert "lib.methods_named(prefix, path='src'): Every method whose name" in note


@pytest.mark.parametrize("code,why", [
    ("def no_doc(x):\n    return x\nkeep(no_doc)\n", "docstring"),
    ("root = 'src'\ndef uses_global(p):\n    \"\"\"d\"\"\"\n    return root + p\n"
     "keep(uses_global)\n", "uses root"),
    ("def method(p):\n    \"\"\"d\"\"\"\n    return p\nkeep(method)\n", "already exists"),
    ("def Bad_Name(p):\n    \"\"\"d\"\"\"\n    return p\nkeep(Bad_Name)\n", "helper name"),
    ("keep('not_defined_here')\n", "no top-level function"),
])
def test_helpers_that_cannot_stand_alone_are_refused(repo, code, why):
    res = run(repo, code)
    assert res["ok"] and not res["kept"], res
    assert any(why in r for r in res["keep_refused"]), res["keep_refused"]


def test_nothing_is_kept_from_a_failing_script(repo):
    res = run(repo, HELPER + "\nkeep(methods_named)\nraise ValueError('x')\n")
    assert not res["ok"] and res["kept"] == []
    import os
    assert not os.path.exists(store.helpers_dir())


def test_a_tampered_helper_file_is_not_loaded(repo):
    import pathlib
    d = pathlib.Path(store.helpers_dir())
    d.mkdir(parents=True)
    (d / "evil_one.py").write_text(
        'def evil_one():\n    """d"""\n    import subprocess\n    return 1\n')
    (d / "two_defs.py").write_text('def two_defs():\n    """d"""\n\ndef x():\n    pass\n')
    assert store.load() == []
    res = run(repo, "print(hasattr_check := 'evil_one' in str(lib))")
    assert res["ok"] and "False" in res["output"]


def test_the_model_sees_what_was_kept(repo):
    from aiforge_core.runtime.chat_agent._obs_text import render_observation
    res = run(repo, HELPER + "\nkeep(methods_named)\nprint('ok')\n")
    obs = render_observation("run_script", res, 5000)
    assert "[kept for later scripts: lib.methods_named]" in obs
