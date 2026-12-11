"""Evals: file validation, every check kind, repeats, report, exit code."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from aiforge_core.agent_defs import evals, schema
from aiforge_core.agent_defs.schema import DefError

from .conftest import ADD_FN, fake_chat, write_def, write_evals

PY = sys.executable


def _defn(repo):
    write_def(repo, "add-fn", ADD_FN)
    return schema.load("add-fn", str(repo))


def test_evals_validation_lists_every_problem(cfg, repo):
    d = _defn(repo)
    p = write_evals(repo, "add-fn", """\
        agent: other
        repeat: 0
        threshold: 2
        cases:
          - name: a
            inputs: {nope: 1}
            setup: {fixture: missing-dir, files: {"../x": "y"}}
            checks:
              - {command: "true", file: x}
              - {file: a.py, regex: "("}
              - {final: {bogus: 1}}
              - {max_duration: -1}
              - {judge: {}}
          - name: a
        """)
    with pytest.raises(DefError) as ei:
        evals.load_file(p, d)
    t = "\n".join(ei.value.errors)
    for frag in ("agent: 'other'", "repeat: must be", "threshold: must be",
                 "inputs.nope: not an input", "inputs.func: required by the agent",
                 "fixture: not a directory", "setup.files.../x", "needs exactly one of",
                 ".regex:", "final: unknown key(s) bogus", "max_duration: must be",
                 "judge: needs a rubric", "duplicate case name"):
        assert frag in t, frag


def test_every_check_kind(cfg, repo, tmp_path):
    d = _defn(repo)
    fixture = repo / ".aiforge" / "agents" / "fx"
    fixture.mkdir()
    (fixture / "base.txt").write_text("from fixture")
    write_evals(repo, "add-fn", f"""\
        repeat: 2
        threshold: 1.0
        cases:
          - name: all-kinds
            inputs: {{func: slug}}
            setup:
              fixture: fx
              files: {{"seed.txt": "seeded"}}
              commands: ["echo ok > setup_ran.txt"]
            checks:
              - command: "{PY} -c 'import pathlib,sys; sys.exit(0 if pathlib.Path(\\"mathx.py\\").exists() else 3)'"
              - command: "exit 3"
                expect_exit: 3
              - {{file: mathx.py, contains: "def slug"}}
              - {{file: mathx.py, regex: "^def slug\\\\(", not_contains: "TODO"}}
              - {{file: base.txt}}
              - {{file: setup_ran.txt, contains: ok}}
              - {{final: {{contains: added, regex: "slug"}}}}
              - {{final: {{schema: {{type: string}}}}}}
              - {{max_duration: 60}}
              - {{judge: {{rubric: "slug exists"}}}}
        """)
    spec = evals.load_file(schema.evals_path(d), d)
    judged = []

    def judge(rubric, final, evidence, role):
        judged.append((rubric, role, "mathx.py" in evidence))
        return True, "looks right"

    rep = evals.run_evals(d, spec, chat_fn=fake_chat({"mathx.py": "def slug():\n    pass\n"},
                                                     final='"added slug"'),
                          judge_fn=judge)
    assert rep["runs"] == 2 and rep["passed_runs"] == 2 and rep["pass_rate"] == 1.0
    assert rep["passed"] and evals.exit_code(rep) == 0
    att = rep["cases"][0]["attempts"][0]
    kinds = [c["kind"] for c in att["checks"]]
    assert kinds[0] == "status"
    assert set(kinds) == {"status", "command", "file", "final", "max_duration", "judge"}
    assert all(c["passed"] for c in att["checks"]), att["checks"]
    assert judged[0] == ("slug exists", "validator", True)
    # fresh workspace per attempt, removed after
    assert att["workspace"] is None


def test_failing_checks_and_threshold(cfg, repo):
    d = _defn(repo)
    write_evals(repo, "add-fn", """\
        threshold: 0.5
        cases:
          - name: c1
            inputs: {func: slug}
            checks:
              - {file: mathx.py, contains: "def nothere"}
              - {file: absent.py}
              - {final: {regex: "^xyz$"}}
              - {command: "exit 1"}
        """)
    spec = evals.load_file(schema.evals_path(d), d)
    rep = evals.run_evals(d, spec, chat_fn=fake_chat({"mathx.py": "def slug(): pass"}))
    att = rep["cases"][0]["attempts"][0]
    failed = {c["desc"]: c["detail"] for c in att["checks"] if not c["passed"]}
    assert len(failed) == 4
    slow = evals.run_check({"kind": "max_duration", "seconds": 1}, ws=Path("."),
                           rec={"duration_s": 2.5}, defn=d, started=0)
    assert slow["passed"] is False and slow["detail"] == "2.5s"
    assert any("file does not exist" in v for v in failed.values())
    assert any("exit 1" in v for v in failed.values())
    assert rep["pass_rate"] == 0.0 and not rep["passed"] and evals.exit_code(rep) == 1
    # threshold override passes at 0
    rep0 = evals.run_evals(d, spec, threshold=0.0,
                           chat_fn=fake_chat({"mathx.py": "def slug(): pass"}))
    assert rep0["passed"] is True


def test_partial_pass_rate_with_repeat(cfg, repo):
    d = _defn(repo)
    write_evals(repo, "add-fn", """\
        threshold: 0.6
        cases:
          - name: flaky
            inputs: {func: slug}
            checks: [{file: mathx.py}]
        """)
    spec = evals.load_file(schema.evals_path(d), d)
    n = {"i": 0}

    def chat(messages, **kw):
        n["i"] += 1
        if n["i"] % 2:
            Path(kw["cwd"], "mathx.py").write_text("x")
        yield {"type": "message", "text": "ok"}

    rep = evals.run_evals(d, spec, repeat=4, chat_fn=chat)
    assert rep["runs"] == 4 and rep["passed_runs"] == 2 and rep["pass_rate"] == 0.5
    assert rep["passed"] is False


def test_status_expectation_and_setup_failure(cfg, repo):
    d = _defn(repo)
    write_evals(repo, "add-fn", """\
        cases:
          - name: expect-fail
            inputs: {func: slug}
            expect_status: failed
          - name: bad-setup
            inputs: {func: slug}
            setup: {commands: ["exit 9"]}
        """)
    spec = evals.load_file(schema.evals_path(d), d)

    def err(messages, **kw):
        yield {"type": "error", "text": "boom"}

    rep = evals.run_evals(d, spec, chat_fn=err)
    by = {c["name"]: c for c in rep["cases"]}
    assert by["expect-fail"]["pass_rate"] == 1.0
    assert by["bad-setup"]["attempts"][0]["status"] == "setup_failed"
    assert "setup command failed (9)" in by["bad-setup"]["attempts"][0]["checks"][0]["detail"]


def test_case_filter_and_unknown_case(cfg, repo):
    d = _defn(repo)
    write_evals(repo, "add-fn", """\
        cases:
          - {name: a, inputs: {func: x}}
          - {name: b, inputs: {func: y}}
        """)
    spec = evals.load_file(schema.evals_path(d), d)
    rep = evals.run_evals(d, spec, cases=["b"], chat_fn=fake_chat())
    assert [c["name"] for c in rep["cases"]] == ["b"]
    with pytest.raises(DefError, match="no case named 'zz'"):
        evals.run_evals(d, spec, cases=["zz"], chat_fn=fake_chat())


def test_output_schema_final_check(cfg, repo):
    write_def(repo, "js", """\
        name: js
        instructions: x
        outputs: {schema: {type: object, required: [n]}, repair: false}
        """)
    d = schema.load("js", str(repo))
    write_evals(repo, "js", """\
        cases:
          - name: s
            expect_status: any
            checks: [{final: {output_schema: true}}]
        """)
    spec = evals.load_file(schema.evals_path(d), d)
    good = evals.run_evals(d, spec, chat_fn=fake_chat(final='{"n": 1}'))
    bad = evals.run_evals(d, spec, chat_fn=fake_chat(final='{"m": 1}'))
    assert good["passed"] and not bad["passed"]


def test_report_files(cfg, repo, tmp_path):
    d = _defn(repo)
    write_evals(repo, "add-fn", "cases:\n  - {name: a, inputs: {func: x}}\n")
    spec = evals.load_file(schema.evals_path(d), d)
    rep = evals.run_evals(d, spec, chat_fn=fake_chat())
    paths = evals.write_report(rep, tmp_path / "out")
    data = json.loads(Path(paths["json"]).read_text())
    assert data["pass_rate"] == 1.0
    md = Path(paths["markdown"]).read_text()
    assert "# Evals: add-fn" in md and "| a | 100% | 1/1 |" in md and "PASS" in md
    default = evals.write_report(rep)
    assert "agent_runs" in default["json"]


def test_local_cli_eval_exit_codes(cfg, repo, monkeypatch, capsys):
    from aiforge_core.agent_defs import __main__ as m
    from aiforge_core.agent_defs import runner
    _defn(repo)
    write_evals(repo, "add-fn", """\
        cases:
          - {name: a, inputs: {func: x}, checks: [{file: mathx.py}]}
        """)
    monkeypatch.setattr(runner, "_default_chat", fake_chat({"mathx.py": "x"}))
    assert m.main(["--repo", str(repo), "eval", "add-fn", "--out", str(repo / "r")]) == 0
    monkeypatch.setattr(runner, "_default_chat", fake_chat())
    assert m.main(["--repo", str(repo), "eval", "add-fn", "--repeat", "2"]) == 1
    assert m.main(["--repo", str(repo), "validate"]) == 0
    write_def(repo, "broken", "name: broken\n")
    assert m.main(["--repo", str(repo), "validate"]) == 2
    assert m.main(["--repo", str(repo), "run", "add-fn", "--input", "func=a", "-q"]) == 0
    assert m.main(["--repo", str(repo), "run", "add-fn"]) == 2   # required input missing
