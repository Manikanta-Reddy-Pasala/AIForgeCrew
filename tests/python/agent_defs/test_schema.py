"""Definition files: strict validation, inputs, substitution, discovery."""
from __future__ import annotations

import pytest

from aiforge_core.agent_defs import schema
from aiforge_core.agent_defs.schema import DefError

from .conftest import ADD_FN, write_def


def test_valid_definition_loads(cfg, repo):
    write_def(repo, "add-fn", ADD_FN)
    d = schema.load("add-fn", str(repo))
    assert d.name == "add-fn"
    assert d.tools_allow == ("file_read", "file_write", "list_dir", "run_command")
    assert d.max_minutes == 5 and d.max_steps == 20
    assert d.inputs["module"].default == "mathx.py"
    assert d.base_dir == str(repo)
    assert d.manual is True and d.cron == [] and d.webhook is None


def test_every_error_is_reported_at_once(cfg, repo):
    write_def(repo, "bad", """\
        name: bad
        instructions: "use {{missing}}"
        tools: {allow: [file_reed, nope_*], deny: [grep]}
        mode: yolo
        limits: {max_minutes: 0, max_stepz: 3}
        approvals: always
        triggers: {cron: "every day", webhook: {secret: hunter2}}
        outputs: {schema: {type: not-a-type}}
        extra_key: 1
        """)
    with pytest.raises(DefError) as ei:
        schema.load("bad", str(repo))
    text = "\n".join(ei.value.errors)
    assert "unknown tool 'file_reed'" in text and "did you mean: file_read" in text
    assert "pattern 'nope_*' matches no tool" in text
    assert "mode: must be one of act, plan" in text
    assert "limits.max_minutes: must be between 1" in text
    assert "limits.max_stepz: unknown key (did you mean 'max_steps'?)" in text
    assert "approvals: must be one of" in text
    assert "triggers.cron[0]: invalid cron expression" in text
    assert "triggers.webhook.secret: unknown key" in text
    assert "outputs.schema: invalid JSON Schema" in text
    assert "extra_key: unknown key" in text
    assert "placeholder {{missing}} is not declared" in text
    # one line per problem, prefixed with the file
    assert str(ei.value).count("bad.yaml: ") == len(ei.value.errors)


def test_name_must_match_file_and_not_be_reserved(cfg, repo):
    write_def(repo, "one", "name: two\ninstructions: x\n")
    with pytest.raises(DefError, match="must match the file name 'one'"):
        schema.load("one", str(repo))
    with pytest.raises(DefError, match="reserved"):
        schema.parse({"name": "runs", "instructions": "x"})


def test_instructions_from_markdown_file(cfg, repo):
    (repo / ".aiforge" / "agents" / "p.md").write_text("Do {{thing}} now.")
    write_def(repo, "md", "name: md\ninstructions: p.md\ninputs: {thing: string}\n")
    d = schema.load("md", str(repo))
    assert d.instructions == "Do {{thing}} now."
    write_def(repo, "md2", "name: md2\ninstructions_file: nope.md\n")
    with pytest.raises(DefError, match="instructions_file: cannot read"):
        schema.load("md2", str(repo))


def test_input_coercion_and_substitution(cfg, repo):
    write_def(repo, "t", """\
        name: t
        instructions: "n={{n}} flag={{flag}} kind={{kind}}"
        inputs:
          n: {type: integer, required: true}
          flag: {type: boolean, default: false}
          kind: {type: string, enum: [a, b], default: a}
        """)
    d = schema.load("t", str(repo))
    vals = schema.resolve_inputs(d, {"n": "7", "flag": "yes"})
    assert vals == {"n": 7, "flag": True, "kind": "a"}
    assert schema.render(d.instructions, vals) == "n=7 flag=true kind=a"
    with pytest.raises(DefError) as ei:
        schema.resolve_inputs(d, {"n": "x", "kind": "c", "zzz": 1})
    errs = "\n".join(ei.value.errors)
    assert "inputs.n: must be an integer" in errs
    assert "inputs.kind: must be one of a, b" in errs
    assert "inputs.zzz: not an input" in errs
    with pytest.raises(DefError, match="inputs.n: required"):
        schema.resolve_inputs(d, {})


def test_pattern_input(cfg, repo):
    write_def(repo, "add-fn", ADD_FN)
    d = schema.load("add-fn", str(repo))
    with pytest.raises(DefError, match="must match"):
        schema.resolve_inputs(d, {"func": "Bad Name"})


def test_parse_kv():
    assert schema.parse_kv(["a=1", "b=x=y"]) == {"a": "1", "b": "x=y"}
    with pytest.raises(DefError):
        schema.parse_kv(["novalue"])


def test_repo_def_shadows_global(cfg, repo):
    g = cfg / "agents"
    g.mkdir()
    (g / "add-fn.yaml").write_text("name: add-fn\ninstructions: global\n")
    (g / "only-global.yaml").write_text("name: only-global\ninstructions: g\n")
    write_def(repo, "add-fn", ADD_FN)
    found = schema.discover(str(repo))
    assert found["add-fn"].parent == repo / ".aiforge" / "agents"
    assert "only-global" in found
    gd = schema.load("only-global", str(repo))
    assert gd.base_dir == ""
    assert schema.discover(None)["add-fn"].parent == g


def test_evals_files_are_not_definitions(cfg, repo):
    write_def(repo, "add-fn", ADD_FN)
    (repo / ".aiforge" / "agents" / "add-fn.evals.yaml").write_text("cases: []")
    assert list(schema.discover(str(repo))) == ["add-fn"]


def test_triggers_and_workspace(cfg, repo):
    write_def(repo, "w", """\
        name: w
        instructions: x
        workspace: {repo: ., worktree: true}
        triggers: {manual: false, cron: ["0 3 * * *", "@hourly"], webhook: {secret_env: AIFORGE_AGENT_SECRET_HOOK_S}}
        """)
    d = schema.load("w", str(repo))
    assert d.workspace_repo == str(repo.resolve()) and d.worktree is True
    assert d.cron == ["0 3 * * *", "@hourly"]
    assert d.webhook == {"secret_env": "AIFORGE_AGENT_SECRET_HOOK_S"} and d.manual is False


@pytest.mark.parametrize("env", ["HOOK_S", "OPENAI_API_KEY", "AIFORGE_API_TOKEN",
                                 "AIFORGE_AGENT_", "aiforge_agent_x", "AIFORGE_AGENT_A-B",
                                 "AIFORGE_AGENT_RUNS_DIR", "AIFORGE_AGENT_HOOK",
                                 "AIFORGE_AGENT_SECRET_", "AIFORGE_AGENT_SECRET_a"])
def test_webhook_secret_env_needs_the_agent_prefix(env):
    with pytest.raises(DefError, match="starting with AIFORGE_AGENT_SECRET_"):
        schema.parse({"name": "x", "instructions": "i",
                      "triggers": {"webhook": {"secret_env": env}}})


def test_webhook_secret_env_with_the_prefix_is_accepted():
    d = schema.parse({"name": "x", "instructions": "i",
                      "triggers": {"webhook": {"secret_env": "AIFORGE_AGENT_SECRET_DEPLOY_1"}}})
    assert d.webhook == {"secret_env": "AIFORGE_AGENT_SECRET_DEPLOY_1"}


def test_known_tools_cover_registry():
    names = schema.known_tools()
    for t in ("file_read", "file_write", "run_command", "grep", "plan_progress"):
        assert t in names


def test_yaml_boolean_key_gets_a_hint():
    with pytest.raises(DefError, match="YAML reads this key"):
        schema.parse({"name": "x", "instructions": "i", "inputs": {True: "string"}})


def test_shipped_example_validates(cfg):
    from pathlib import Path

    from aiforge_core.agent_defs import evals
    ex = Path(__file__).resolve().parents[3] / "docs" / "examples" / "agents-as-code"
    d = schema.load("add-function", str(ex))
    assert d.output_schema and "run_command" in d.tools_allow
    spec = evals.load_file(schema.evals_path(d), d)
    assert [c["name"] for c in spec["cases"]] == ["slugify", "word-count"]
