"""scripts/tool_chain_stats.py: read runs, dependent reads, foldable calls."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "tool_chain_stats.py"
_spec = importlib.util.spec_from_file_location("tool_chain_stats", _PATH)
tcs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tcs)


def _tool(name, args, result):
    return {"type": "tool", "name": name, "args": args, "result": result}


def test_dependent_read_is_one_whose_args_came_from_an_earlier_result():
    turn = {"prompt": "fix the version compare bug", "actions": [
        _tool("grep", {"pattern": "matches_greater"},
              {"ok": True, "content": "src/eval.rs:40: fn matches_greater("}),
        {"type": "thought", "text": "look at it"},
        _tool("read_lines", {"path": "src/eval.rs", "start": 30, "end": 60},
              {"ok": True, "content": "fn matches_greater(cmp) { helper_low(cmp) }"}),
        _tool("grep", {"pattern": "helper_low"}, {"ok": True, "content": "x"}),
        _tool("file_patch", {"path": "src/eval.rs"}, {"ok": True}),
        _tool("read_lines", {"path": "src/eval.rs"}, {"ok": True, "content": "y"}),
    ]}
    s = tcs.turn_stats(turn)
    assert s["read"] == 4 and s["write"] == 1
    # grep, read_lines, grep in a row, then one read after the write
    assert s["read_runs"] == 2 and s["longest_run"] == 3
    assert s["foldable"] == 2
    # read_lines took src/eval.rs from grep's result; grep took helper_low
    # from read_lines' result. The last read names a path the model had
    # already used, so it is not new.
    assert s["dependent_reads"] == 2


def test_plan_bookkeeping_does_not_break_a_read_run():
    turn = {"prompt": "", "actions": [
        _tool("read_files", {"paths": ["a.py"]}, {"ok": True}),
        _tool("plan_progress", {"slug": "p1"}, {"ok": True}),
        _tool("grep", {"pattern": "foo_bar"}, {"ok": True}),
    ]}
    s = tcs.turn_stats(turn)
    assert s["book"] == 1 and s["read_runs"] == 1 and s["foldable"] == 1


def test_run_dir_reads_traces_result_and_grade(tmp_path, capsys):
    run = tmp_path / "job-x"
    (run / "cfg" / "chat_traces").mkdir(parents=True)
    turn = {"prompt": "p", "actions": [
        _tool("grep", {"pattern": "alpha_one"}, {"ok": True, "content": "a.py"}),
        _tool("read_files", {"paths": ["a.py"]}, {"ok": True, "content": "zz"}),
    ]}
    (run / "cfg" / "chat_traces" / "session_1.jsonl").write_text(
        json.dumps(turn) + "\nnot json\n")
    (run / "result.json").write_text(json.dumps(
        {"usage": {"tokens_in": 99}, "detail": [{"llm_requests": 7}]}))
    (run / "grade.txt").write_text("GRADE total=16 passed=15\n")
    row = tcs.run_stats(str(run))
    assert row["llm"] == 7 and row["tokens_in"] == 99 and row["grade"] == "15/16"
    assert row["dependent_reads"] == 1 and row["foldable"] == 1
    out_json = tmp_path / "rows.json"
    assert tcs.main([str(run), "--json", str(out_json)]) == 0
    assert "TOTAL (1 runs)" in capsys.readouterr().out
    assert json.loads(out_json.read_text())[0]["run"] == "job-x"


def test_no_traces_is_an_error(tmp_path):
    assert tcs.main([str(tmp_path)]) == 1


def test_result_with_missing_counts_still_reports(tmp_path):
    run = tmp_path / "job-y"
    (run / "cfg" / "chat_traces").mkdir(parents=True)
    (run / "cfg" / "chat_traces" / "session_1.jsonl").write_text(json.dumps(
        {"prompt": "", "actions": [_tool("grep", {"pattern": "abcd"}, {})]}))
    (run / "result.json").write_text(json.dumps(
        {"usage": {"tokens_in": None}, "detail": [{"llm_requests": None}, "x"]}))
    row = tcs.run_stats(str(run))
    assert row["llm"] == 0 and row["tokens_in"] == 0


def test_readonly_pipeline_accepts_read_lines_and_refuses_writes():
    ok = [
        "cd /r && grep -n foo src/a.rs | head -20",
        "cd /r && git diff --stat 2>&1",
        "jar tf lib.jar | grep Model",
        "cd /r && sed -n '10,40p' a.java",
        "find . -name '*.kt' 2>/dev/null | xargs grep -l Foo",
        "cd /r && timeout 30 cat a.txt",
    ]
    bad = [
        "cd /r && mvn -q test",
        "sed -i 's/a/b/' f",
        "cat a > b",
        "cd /r && rm -rf target",
        "find . -name x -delete",
        "git checkout -- f",
        "echo $(whoami)",
        "sort -o out.txt in.txt",
        "jar xf lib.jar",
    ]
    for c in ok:
        assert tcs.readonly_pipeline(c), c
    for c in bad:
        assert not tcs.readonly_pipeline(c), c


def test_shell_reads_join_read_runs():
    turn = {"prompt": "", "actions": [
        _tool("run_command", {"cmd": "cd /r && grep -rn Widget src | head"},
              {"ok": True, "output": "src/ui/Widget.kt:3: class Widget"}),
        _tool("run_command", {"cmd": "cd /r && cat src/ui/Widget.kt"}, {"ok": True}),
        _tool("run_command", {"cmd": "cd /r && ./gradlew test"}, {"ok": True}),
    ]}
    s = tcs.turn_stats(turn)
    assert s["shell_read"] == 2 and s["cmd"] == 1
    assert s["foldable"] == 1 and s["dependent_reads"] == 1
