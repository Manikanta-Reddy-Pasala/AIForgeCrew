# Agents as code

An agent definition is a YAML file in a repo. It holds the prompt, the tools the
agent may use, its limits and how it is triggered. You can run it headless, test
it with evals, and schedule it. Everything runs locally through the same chat
agent loop the UI uses.

| Where | What |
|---|---|
| `<repo>/.aiforge/agents/<name>.yaml` | a repo definition (versioned with the code) |
| `~/.aiforge/agents/<name>.yaml` | a global definition; a repo one with the same name wins |
| `<same dir>/<name>.evals.yaml` | its evals |
| `~/.aiforge/agent_runs/<run id>/` | `run.json` (status, final, output, tokens, duration) + `events.jsonl` (transcript) |
| `~/.aiforge/agent_runs/evals/<agent>-<ts>/` | `report.json` + `report.md` |

A full working example (definition, evals, fixture) is in
[`docs/examples/agents-as-code/`](examples/agents-as-code/.aiforge/agents/).

## Definition file

```yaml
name: add-function                 # must match the file name; [a-z0-9_-], max 64
description: Add a small Python function and pytest tests for it
instructions: |                    # a prompt, or a path: `instructions: prompts/x.md`
  In `{{module}}`, add a function `{{func}}`. What it does: {{behaviour}}
  Add pytest tests in `tests/test_{{func}}.py` and make every test pass.
# instructions_file: prompts/add-function.md   # (alternative to `instructions`)
inputs:                            # named params, substituted as {{name}}
  module: {type: string, default: textutils.py}
  func: {type: string, required: true, pattern: '^[a-z_][a-z0-9_]*$'}
  behaviour: {type: string, required: true}
  # types: string | integer | number | boolean; also enum: [...], description
model:
  role: chat                       # role whose model settings are used (chat, doer, ...)
  name: q38-coder                  # optional: pin a model id (same provider/endpoint)
tools:                             # names from the chat tool registry; globs allowed
  allow: [file_read, list_dir, grep, file_write, file_patch, run_command, run_tests]
  deny: [web_fetch]                # deny wins over allow
mode: act                          # act | plan (read-only)
workspace:
  repo: .                          # run in this repo (relative to the repo root)
  worktree: true                   # ...in a fresh `git worktree --detach` per run,
                                   # removed when the run ends if it is clean
                                   # (record: worktree_head; commits kept under
                                   # refs/aiforge/agent-runs/<run_id>). A tree with
                                   # uncommitted edits is kept: worktree_kept_dirty
  # keep_worktree: true            # keep it after the run instead
limits:
  max_minutes: 15                  # wall clock: the loop is stopped, then cut off
  max_steps: 80                    # the loop's step cap
  max_fresh_starts: 0              # "keep going" restarts from a handoff (0 = off)
approvals: refuse_dangerous        # unattended: auto-approve, refuse dangerous commands
                                   # refuse_all: refuse every action that needs approval
outputs:
  schema:                          # optional JSON Schema the FINAL answer must match
    type: object
    required: [function, test_file, tests_passed]
    properties:
      function: {type: string}
      test_file: {type: string}
      tests_passed: {type: boolean}
  repair: true                     # one repair retry when it does not match (default)
triggers:
  manual: true                     # POST .../run without a secret (default true)
  cron: "0 3 * * 1-5"              # or a list; registered by `aiforge agents deploy`
  webhook: {secret_env: AIFORGE_AGENT_SECRET_ADD_FUNCTION}   # or `webhook: true` (generated secret)
```

Validation is strict, and every problem is reported in one pass, for example:

```
add-function.yaml: tools.allow: unknown tool 'file_reed' (did you mean: file_read?)
add-function.yaml: limits.max_stepz: unknown key (did you mean 'max_steps'?)
add-function.yaml: instructions: placeholder {{modul}} is not declared under inputs
add-function.yaml: triggers.cron[0]: invalid cron expression 'every day'
```

Notes:
- Secrets are never in the file. `webhook.secret_env` names an env var in the
  sandbox; it must start with `AIFORGE_AGENT_SECRET_` (no other variable can be
  named, including AIFORGE config such as `AIFORGE_AGENT_RUNS_DIR`). With
  `webhook: true`, `deploy` generates a secret, stores it in
  `~/.aiforge/agent_secrets.json` (mode 0600) and prints it once.
- A webhook caller holding only the secret (no API token) cannot pick the repo:
  `repo` is honoured only when it is a registered repo (repos.json), and every
  failure (unknown agent, invalid file, wrong secret) is the same 403.
- YAML 1.1 reads `on`, `off`, `yes` and `no` as booleans. Quote such an input name.

## How a run works

`runner.execute` makes one `run_chat_agent` turn with:

- **Prompt**: the instructions with inputs substituted. A short header says the
  run is unattended. When `outputs.schema` is set, an output contract is added.
- **No chat session** (`session_id=None`): this is the loop's unattended path.
  Gated actions are auto-approved and dangerous ones are refused. With
  `refuse_all`, every gated action is refused.
- **Run policy** (`agent_defs/policy.py`, a context variable):
  - The tool allowlist and denylist are checked when a tool is called. The check
    runs before any other gate (`_turn/_tool_allow.py`) and again in
    `_invoke_tool`, so batched reads on worker threads are checked too. A refused
    call goes back to the model as an observation that lists its allowed tools.
    Refused tools are recorded in `blocked_tools`.
  - Disallowed tool schemas are not offered to the model. Allowlisted tools from
    outside the core set are added.
  - Other per-run settings: the pinned model (`llm.router.resolve`), the
    fresh-start budget (`chat_keep_going`) and the token sum (`call_meter.record_tokens`).
- **Limits**: `max_steps` goes to the loop. When `max_minutes` is reached, a stop
  event is set; the loop checks it at every step. After a 60 s grace period, the
  stream is closed.
- **Result**: the status is one of `succeeded`, `failed`, `stopped`, `timeout` or
  `needs_input` (the model asked a question). When there is an output schema, the
  final answer is parsed as JSON (the whole text, a fenced block, or the largest
  `{...}`) and validated. If that fails, one repair call is made with the model
  role. If the repaired answer still fails, the run is `failed`.

## Evals

```yaml
# add-function.evals.yaml
repeat: 2                 # runs per case (CLI --repeat overrides)
threshold: 0.75           # overall pass rate needed for exit 0
cases:
  - name: slugify
    inputs: {func: slugify, behaviour: "lower-case, non-alnum runs -> '-'"}
    setup:
      fixture: fixtures/textutils        # dir copied into the temp workspace
      files: {"extra.txt": "hello"}      # files to create
      commands: ["git init -q"]          # setup shell commands (must exit 0)
    expect_status: succeeded             # default; `any` turns the status check off
    checks:
      - command: python -m pytest -q     # exits 0 (or expect_exit: N); timeout: s
      - file: textutils.py               # exists; + contains / not_contains / regex
        regex: '^def slugify\('
      - final: {contains: slugify}       # or regex / equals / schema / output_schema: true
      - max_duration: 900                # seconds
      - judge:                           # LLM judge (validator role by default)
          rubric: PASS when slugify works and is tested
```

Each attempt runs in a new temp workspace, which is deleted afterwards unless
`keep_workspaces: true` or `--keep` is set. The report gives the pass rate per
case and overall, every check with a reason, durations and run ids. It is written
as JSON and as markdown. The exit code is 0 when the overall pass rate is at or
above the threshold, 1 when it is below, and 2 for an invalid definition or evals
file. This makes it usable in CI.

Setup commands and `command` checks are shell commands run in the case
workspace. Trust the evals file the same way you trust the repo's own tests.

## Surfaces

**CLI** (talks to the sandbox API; the repo is the current folder or `--repo`):

```
aiforge agents list
aiforge agents validate [name...]
aiforge agents run add-function --input func=slugify --input "behaviour=..." [--no-wait] [--json]
aiforge agents eval add-function --repeat 3 [--threshold 0.8] [--case slugify]
aiforge agents deploy add-function [--input k=v] [--rotate-secret]
aiforge agents runs [name]
```

Inside the sandbox, or in a CI job with the engine installed, the same verbs run
in-process with `python -m aiforge_core.agent_defs --repo . eval add-function --repeat 2 --out report/`.

**REST** (`/api/agent-defs`):

| Method + path | |
|---|---|
| `GET /api/agent-defs?repo=` | list definitions |
| `GET /api/agent-defs/{name}?repo=` | one definition, resolved |
| `POST /api/agent-defs/validate` | `{repo, names}` or `{yaml}` |
| `POST /api/agent-defs/{name}/run` | `{repo, inputs}` returns `{run_id}`; webhook callers send `X-AIForge-Agent-Secret` |
| `GET /api/agent-defs/runs?agent=` | recent runs |
| `GET /api/agent-defs/runs/{id}` | the run record |
| `GET /api/agent-defs/runs/{id}/events?offset=` | SSE: the chat-loop events, pings, then `run_end` |
| `POST /api/agent-defs/runs/{id}/stop` | stop a live run |
| `POST /api/agent-defs/{name}/eval` | `{repo, repeat, threshold, cases}` returns `{eval_id}` |
| `GET /api/agent-defs/evals/{id}` | status, progress, report |
| `POST /api/agent-defs/{name}/deploy` | `{repo, inputs, rotate_secret}`: cron jobs + webhook |

How the webhook secret is checked:
- A request with the secret header must match the definition's secret. The
  comparison is constant-time (`hmac.compare_digest`); a mismatch returns 403.
- A request without the header needs `triggers.manual: true`.
- The API's own token check (`AIFORGE_API_TOKEN`) still applies to every route.

How cron deploys work:
- Each cron expression becomes a row of kind `agent_def` in the jobs store.
- The scheduler hands that row to `agent_defs.deploy.fire_job`.
- Running `deploy` again replaces the agent's rows.

**Python SDK** (`packages/aiforge_sdk`, httpx only):

```python
from aiforge_sdk import AIForge

af = AIForge("http://127.0.0.1:8799", token=None)
run = af.agents.run("add-function", {"func": "slugify", "behaviour": "..."}, repo="/work/repo")
for ev in run.events():
    print(ev["type"], ev.get("name") or "")
rec = run.wait()
print(rec["status"], rec["output"], rec["tokens"], rec["duration_s"])

report = af.agents.eval("add-function", repo="/work/repo", repeat=2).wait()
print(report["pass_rate"], report["passed"])
```
