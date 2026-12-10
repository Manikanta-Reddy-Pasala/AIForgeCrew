"""Regressions found reviewing the 12-10 reliability fixes."""
import queue

from aiforge_core.runtime import syntax_guard
from aiforge_core.runtime.parallel_subtasks import _stream
from aiforge_core.runtime.parallel_subtasks._reconcile import _rewrite
from aiforge_core.runtime.tools import bash


def _fb(path, content):
    return syntax_guard._fallback_syntax_check(path, content)


def test_cut_off_json_is_refused():
    ok, err = _fb("package.json", '{"name": "x", "deps": {"a": "1"')
    assert not ok and "json" in err


def test_valid_json_and_jsonc_pass():
    assert _fb("package.json", '{"a": [1, 2]}')[0]
    jsonc = '{\n  // comment\n  "compilerOptions": {"strict": true,},\n}\n'
    assert _fb("tsconfig.json", jsonc)[0]


def test_cut_off_css_and_vue_are_refused():
    assert not _fb("a.css", ".a { color: red;\n.b { x: y; }")[0]
    assert not _fb("C.vue", "<script>\nexport default { data() { return {} }\n</script>")[0]


def test_markdown_still_free():
    assert _fb("README.md", "1) Install\n2) Run")[0]


def test_reconcile_patch_never_empties_a_file(tmp_path):
    (tmp_path / "m.py").write_text("x = 1\n")
    seg = "<<<<<<< SEARCH\nx = 1\n=======\n>>>>>>> REPLACE\n"
    failures = []
    assert _rewrite._apply_one_patch(str(tmp_path), "m.py", seg, failures) is None
    assert (tmp_path / "m.py").read_text() == "x = 1\n"
    assert failures and "empty" in failures[0][1]


def test_repl_input_lines_are_not_grouped():
    assert bash.typed_form("python3\nprint(1)") == "python3\nprint(1)"
    assert bash.typed_form("psql mydb\n\\dt") == "psql mydb\n\\dt"


def test_script_lines_are_still_grouped():
    assert bash.typed_form("cd x\nmake test").startswith("{ ")
    assert bash.typed_form("python3 -c 'print(1)'\necho done").startswith("{ ")
    assert bash.typed_form("python3 run.py | tee log\necho ok").startswith("{ ")


def test_events_after_stop_are_kept_for_forwarding():
    q = queue.Queue()
    q.put({"type": "subtask_update", "slug": "a", "status": "done"})
    q.put(None)
    seen = {}
    assert _stream._await_runner_end(q, seen, 2.0)
    assert seen["late"] == [{"type": "subtask_update", "slug": "a", "status": "done"}]
