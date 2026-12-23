# Tool Reference

Complete reference for every agent tool. Sources of truth:
`runtime/chat_agent/_registry.py` (`TOOLS`, **134 tools**),
`runtime/chat_agent/_tools/_schemas.py` (the model-facing descriptions),
`runtime/doer_tools/` (pipeline `FunctionTool` registry),
`agents/agents.yaml` (per-role allowlists),
`runtime/tools/tool_policy.py` (gating).

Two registries, one contract: chat speaks the text ReAct protocol
(`handler(args, cwd) → dict`), the pipeline Doer uses typed ADK
`FunctionTool`s. Tools that must exist on both surfaces are declared in
`runtime/tool_manifest.py` (`CROSS_SURFACE`) — a CI parity test plus a startup
check fail loudly on drift.

## Gating legend

| Mark | Meaning | Enforced by |
|---|---|---|
| RO | Read-only — never prompts, allowed in Plan mode | `tool_policy._READONLY_ALWAYS_ALLOW` + `_registry._READONLY_TOOLS` |
| ASK | Pauses for Approve/Reject in chat | `tool_policy._DEFAULT_ASK` → `chat_approve` |
| RISK | Command text is risk-classified; dangerous → ASK, caution → ASK by default | `tools/command_risk.py` via `tool_policy` |
| EDIT | Write is held by the diff-preview review gate; deletes need confirmation | `_registry._MUTATING`, `tools/delete_guard.py` |

Plan mode blocks everything not RO (`_registry._READONLY_TOOLS`).
`AIFORGE_TOOL_POLICY="tool=allow|ask|deny"` overrides any default.
Anything carrying a shell command is risk-assessed — `run_command`, `bash`,
`run_shell`, `serve`, `watch_until` **and `ui_check`** (it starts the app it is
about to look at, through the same shell); `execute_ipython_cell` is assessed
on its code. **Inside the docker sandbox** three ASK tools drop to allow,
because their blast radius ends at the box: `execute_ipython_cell`,
`create_job_script`, `mount_folder` (`tool_policy._BOX_LOCAL_TOOLS`).

## Chat agent tools

### Files & editing

| Tool | Args | Does | Gate |
|---|---|---|---|
| `file_read` | `{path}` | read a file | RO |
| `read_files` | `{paths: [...]}` | read MANY files in ONE call — preferred over one-at-a-time | RO |
| `read_lines` | `{path, start, end}` | read a line range | RO |
| `list_dir` | `{path}` | list a directory | RO |
| `file_write` / `file_create` | `{path, content}` | create/overwrite (syntax-checked; `force` to override) | EDIT |
| `file_patch` | `{path, old_text, new_text}` | targeted replace, syntax-checked | EDIT |
| `editor` | `{command: view\|create\|str_replace\|insert\|undo_edit, path, …}` | structured editor with undo; view is RO | EDIT (writes) |
| `multi_edit` | `{edits: [{path, old_str, new_str}…]}` | batch edits across files, validated then all-or-nothing | EDIT |
| `rename_symbol` | `{path, old, new}` | project-wide symbol rename | EDIT |
| `summarize_doc` | `{path, pages}` | summarize an attached pdf/docx/xlsx/pptx; `pages` narrows it | RO |
| `pptx_read` | `{path, slides?}` | a .pptx deck as JSON: per slide layout, title, shape texts (id/name), notes, image/table/chart flags | RO |
| `pptx_create` | `{path, slides: [{title, subtitle?, bullets, notes?, image?, table?, layout?}], style?, template?, accent?}` | new 16:9 deck; `style` = `plain` (default) / `classic` / `business` / `modern`, remembered in the deck; or a template's layouts/theme (`template` = a .pptx path or a saved template name) | allow |
| `pptx_edit` | `{path, ops: [...], out_path?}` | `replace_text`, `set_title`, `set_bullets`, `set_notes`, `add_slide`, `delete_slide`, `move_slide`, `add_image`, `add_table`; all or nothing; `add_slide` keeps the deck's remembered style | allow |
| `pptx_save_template` | `{path, name, overwrite?}` | save a deck's layouts/theme (slides left out) as `$AIFORGE_CONFIG_DIR/pptx-templates/<name>.pptx` | allow |
| `pptx_templates` | `{}` | saved deck templates (name, path, slide size, layouts) + built-in style names | RO |
| `notebook_read` | `{path, cells?, outputs?}` | a Jupyter notebook as cells: index (0-based), id, type, source, short outputs | RO |
| `notebook_edit` | `{path, ops: [{op, index\|cell_id, …}]}` | `replace` (`source`, or `old_text`/`new_text`), `insert` (`index` = position / `after_id`, `cell_type`), `delete`, `set_type`, `clear_outputs`, `clear_all_outputs`; all or nothing; validated (nbformat if installed, else structural checks); the other cells, metadata and the file's JSON layout (indent, key order, escapes, CRLF, BOM) stay byte for byte; a missing path creates a notebook | EDIT |
| `notebook_run` | `{path, cells?, timeout?, stop_on_error?}` | run code cells in the persistent IPython kernel and write the outputs back into the .ipynb | ASK (allow in-box) + EDIT |

`file_read` on a `.ipynb` returns the cells (`full: true` = the raw JSON);
`file_write` / `file_patch` that would leave invalid notebook JSON are refused
with the notebook tools named (`force: true` writes anyway). The `notebook`
family is added to a native turn by `.ipynb` / "notebook" / "jupyter" in the
user's words or by a call on a `.ipynb` path (`runtime/tools/notebook.py`,
`chat_agent/_tools/_notebook.py`).

**After every write** the file is checked for errors — never style — within
`AIFORGE_CHAT_EDIT_DIAGNOSTICS_BUDGET_S` (default 3 s): Python = ruff
(`E9,F63,F7,F82`) + pyright/basedpyright when installed (type errors;
`AIFORGE_CHAT_EDIT_PYRIGHT=0` off), else `compile()`; TS/JS = `tsc --noEmit`
with the project's tsconfig; Go = `go vet`; Java = `javac` on the file with its
source root; Rust = `cargo check`. The file's errors are also taken just before
the write, so only the errors the edit **added** reach the model (an old error
that moved down is not new). A check past the budget keeps running and is
reported at the start of the next step, if the file is unchanged. Results are
cached per file content. Off: `AIFORGE_CHAT_EDIT_DIAGNOSTICS=0`
(`runtime/edit_diagnostics.py`, `runtime/post_edit.py`).

### Batching reads

| Tool | Args | Does | Gate |
|---|---|---|---|
| `batch_tools` | `{calls: [{tool, args}, …]}` | several read-only calls in ONE step (at most `AIFORGE_BATCH_TOOLS_MAX`, 10). Results come back together before the next model call; plain reads start in parallel. A string arg `"$N.key"` (1-based) is filled from call N's result: `$1.files` (the files a grep/find matched), `$2.matches[0]`, `"${1.path}"` inside text. Declarative only — no code. Results past `AIFORGE_BATCH_TOOLS_MAX_CHARS` (60000) drop the rest | RO |

Each inner call is queued as its own step, so it passes **every** gate a call
the model made directly would: policy/approval, plan mode, PreToolUse hooks,
scope allowlist, repeat/stuck guards, action log, cancel, steer, deadline. A
refused call stops the rest of the batch (`chat_agent/_tools/_batch_tools.py`,
`chat_agent/_turn/_tool_batch.py`).

### Search & navigation

| Tool | Args | Does | Gate |
|---|---|---|---|
| `grep` | `{pattern, path}` | ripgrep recursive search | RO |
| `find` | `{name, kind, glob}` | fuzzy-locate files/dirs | RO |
| `lsp` | `{command, path, line, character}` | goto-def / find-refs / hover | RO |

The AST repo map and the graphify graph are injected as *context* in chat; the
`repo_map` / `graphify_lookup` *tools* are Doer/pipeline-side — see below.

### Code graph

Symbol relations from a pre-indexed SQLite graph built by the local `codegraph`
binary — explicit answers without scanning files (`tools/codegraph.py`;
`AIFORGE_CODEGRAPH_BIN`, `AIFORGE_CODEGRAPH_PATH`). All RO.

| Tool | Does |
|---|---|
| `codegraph_impact` | blast radius of changing a symbol (run it BEFORE editing) |
| `codegraph_callers` / `codegraph_callees` | who calls a symbol / what it calls |
| `codegraph_query` | find a symbol |
| `codegraph_explore` | relevant symbols + source for a natural-language query |

### Code execution & verification

| Tool | Args | Does | Gate |
|---|---|---|---|
| `run_command` | `{cmd, timeout}` | shell command (timeout in seconds); missing-path preflight; blanket `git add -A/.` refused | RISK |
| `run_tests` | `{mode, pattern}` | project test runner, per-test filter | allow |
| `typecheck` | `{}` | tsc/mypy/go vet … | allow |
| `format` | `{path}` | ruff/prettier/gofmt | EDIT |
| `project` | `{action: build\|test\|run}` | detect + install + build/test/run | RISK-adjacent (runs toolchain) |
| `ensure_runtime` | `{tools: [java, mvn…]}` | install + verify missing toolchain (apt/brew/apk/dnf/yum) | allow |
| `serve` | `{cmd, port}` | background dev server (cmd is risk-assessed) | RISK |
| `stop_service` / `list_services` | `{pid}` / `{}` | stop / list `serve`d processes | allow / RO |
| `execute_ipython_cell` | `{code}` | persistent Jupyter kernel | ASK (allow in-box) |
| `mcp` | `{server, tool, args}` | call an MCP server tool | allow |
| `delegate` / `delegate_to_agent` | `{agent, task}` | spawn a sub-agent (depth-capped) | allow |

### Browser & visual

| Tool | Args | Does | Gate |
|---|---|---|---|
| `browse` | `{command: goto\|screenshot\|click\|fill\|extract_text\|…}` | Playwright automation; a missing Chromium build is fetched once on first launch | allow |
| `ui_check` | `{url \| cmd}` | open the running app headless, screenshot it, report what a vision model SEES plus console + network errors | RISK (`cmd` runs) |
| `ui_ask` | `{capture_id, question}` | follow-up question to the vision model about a capture `ui_check` took | allow |

### Waiting & scheduling

| Tool | Args | Does | Gate |
|---|---|---|---|
| `watch_until` | `{cmd, until, interval_s, max_checks, timeout_s, cmd_timeout}` | re-run one command until a condition holds — the loop is code, so a 30-check watch costs ONE model request | RISK (runs `cmd`) |
| `schedule_task` | `{action: create\|list\|cancel, instruction, cron\|every_minutes, until, job_id}` | a recurring job that outlives the chat; each run files a ticket | ASK |

**Every loop ends.** `watch_until` holds the turn open, so it caps at 30 minutes
(`AIFORGE_WATCH_MAX_SECONDS`, 1800s) and refuses anything longer by name,
pointing at `schedule_task` — silently clamping made the agent claim a two-hour
watch it never ran.

`schedule_task` outlives the chat, so it carries an END:

- `until` takes the user's own words — `"tomorrow"` (through the end of that
  day), `"3d"`, `"90m"`, an ISO date/time.
- **Omitted, the job closes itself after 2 hours**
  (`AIFORGE_JOB_DEFAULT_TTL_MINUTES`, 120). A loop set up during an incident
  must not outlive the incident.
- `until: "forever"` is the only way to get a job that never self-closes.
- An explicit end is capped at 30 days (`AIFORGE_JOB_MAX_TTL_MINUTES`).

**A close keeps the learning and the scripts, and nothing else** — the same for
an expiry, a chat `cancel`, and a delete from the Jobs page
(`jobs/lifecycle.py`): a memory capture records what the loop watched, how it
ended and whether it was failing; `*.sh` / `*.py` the job wrote move into
`~/.aiforge/jobs`; the scratch workspace (`/tmp/aiforge-job-<id>`) and the job
row are deleted — a disabled row is a loop nobody closed.

### Git / VCS

| Tool | Args | Does | Gate |
|---|---|---|---|
| `git_status` / `git_diff` / `git_log` / `git_blame` | `{…}` | repo inspection | RO |
| `github_pr` | `{title, body, base, draft}` | open a GitHub PR via `gh` | ASK |
| `gitlab_mr_create` / `gitlab_mr_comment` | `{project, source_branch…}` / `{project, iid, body}` | open / comment a GitLab MR | ASK |

### Jira (22 tools)

| Tool | Args | Does | Gate |
|---|---|---|---|
| `jira_search` | `{query}` or `{jql, time}` | find issues (optionally with time fields) | RO |
| `jira_read` | `{key}` | issue + comments + time tracking | RO |
| `jira_comments` | `{key, limit}` | read an issue's comments | RO |
| `jira_worklog` | `{key}` | logged time: who/how much/when + rollup | RO |
| `jira_remote_links` | `{key}` | linked Confluence pages + web links | RO |
| `jira_myself` / `jira_projects` | `{}` | current user / visible projects | RO |
| `jira_boards` / `jira_sprints` / `jira_sprint_issues` | `{project}` / `{board_id, state}` / `{sprint_id, time}` | Agile boards → sprints → issues | RO |
| `jira_dashboards` / `jira_dashboard_read` | `{}` / `{id}` | list / read dashboards + gadgets | RO |
| `jira_transitions` | `{key}` | available workflow transitions | RO |
| `jira_resolve_project` | `{name}` | loose name → real project key | RO |
| `jira_create` | `{project, summary, issuetype, description}` | new issue | ASK |
| `jira_update` | `{key, …, status, mode?, section?, find?, allow_loss?}` | edit fields; `status` auto-routes a transition; `description` is merged per `mode` (append / prepend / replace_section / replace_text / replace — a full replace that drops content is refused unless `allow_loss`) | ASK |
| `jira_comment` | `{key, body}` | add a comment | ASK |
| `jira_transition` / `jira_assign` / `jira_link_issues` | `{key, …}` | move status / assign / link | ASK |
| `jira_log_work` | `{key, time_spent, comment}` | record time | ASK |
| `jira_dashboard_create` | `{name, description, share}` | create a dashboard (Cloud only) | ASK |

### Confluence (14 tools)

| Tool | Args | Does | Gate |
|---|---|---|---|
| `confluence_search` | `{query}` or `{cql}` | find pages | RO |
| `confluence_read` | `{id}` or `{title, space}` | read a page (storage XHTML) | RO |
| `confluence_spaces` / `confluence_page_by_title` | `{}` / `{space, title}` | list spaces / exact-title lookup | RO |
| `confluence_children` / `confluence_descendants` | `{id}` | direct children / all descendants | RO |
| `confluence_labels` / `confluence_comments` | `{id}` | read labels / comments | RO |
| `confluence_resolve_space` | `{name}` | loose name → real space key | RO |
| `confluence_create` / `confluence_update` | `{title, space, body…}` / `{id, body, mode?, section?, find?, allow_loss?}` | new / edit page — the edit is merged into the live page per `mode` (append / prepend / replace_section / replace_text / replace; a full replace that drops text, tables or macros is refused unless `allow_loss`) | ASK |
| `confluence_add_label` / `confluence_comment` / `confluence_attach` | `{id, …}` | add label / comment / attachment | ASK |

### GitLab issues

| Tool | Args | Does | Gate |
|---|---|---|---|
| `gitlab_search` / `gitlab_read` | `{query, project, state}` / `{project, iid}` | find / read issues | RO |
| `gitlab_create` / `gitlab_update` / `gitlab_comment` | `{project, …}` | write ops | ASK |

### GitLab CI pipelines

| Tool | Args | Does | Gate |
|---|---|---|---|
| `gitlab_pipelines` | `{project, ref, status, sha, limit}` | list recent pipelines, newest first | RO |
| `gitlab_pipeline` | `{project, pipeline_id \| ref \| sha, logs, log_chars, scans}` | one pipeline: status, jobs, log tail of what failed, and what its Sonar / Black Duck jobs found (`scans`) | RO |
| `gitlab_pipeline_watch` | `{project, …, interval_s, timeout_s, max_checks}` | poll until it finishes — ONE call covers the whole watch | RO |

`ok` says the read/watch worked; `passed` says the pipeline was green — they are
deliberately separate. A watch that runs out of budget returns `timed_out: true`
with the last status it saw rather than inventing an outcome; if it never
managed to read the pipeline at all it returns `ok: false` and no `passed` key,
because it observed nothing. `manual` is reported as finished-but-blocked, an
unknown status keeps the watch going, and `allow_failure` jobs are never blamed.
The watch budget is clamped to ~180s only where nothing can Stop it (the jobs
runner, `/api/chat/agent`); team mode and subtask runs re-bind the session so
Stop reaches them and the full `timeout_s` applies. When the clamp bites, the
effective value comes back as `unattended_budget_s`.

### Scan results (SonarQube, Black Duck)

| Tool | Args | Does | Gate |
|---|---|---|---|
| `sonar_report` | `{url \| project, branch, pull_request, limit}` | quality gate and failed conditions, open issues, security hotspots, measures | RO |
| `blackduck_report` | `{url \| project + version, limit}` | policy status, components in violation with their rules, open vulnerabilities | RO |

`url` is the link the scanner prints in the CI job log. It is opened only when
it is on the configured server. `gitlab_pipeline` finds these links by itself:
it recognises a Sonar or Black Duck job by what the scanner wrote in the job
log, whatever the job is named, and puts the result under `scans`. It reads the
failed jobs' logs first, then up to `GITLAB_SCAN_PROBE_JOBS` (default 6) other
finished jobs, and only while one of the two servers is configured.

### Email & web

| Tool | Args | Does | Gate |
|---|---|---|---|
| `email_read` | `{query, limit, folder, unseen_only}` | read / search mail via IMAP (server-side: subject, sender, text; `from:` `subject:` `"phrase"`) | RO |
| `email_draft` | `{to, subject, body, cc, bcc}` | save in the mailbox's Drafts folder via IMAP; sends nothing | — |
| `email_trash` | `{query \| uids, folder, limit, in_body}` or `{undo}` | move matching mail to the trash / Deleted Items folder; undo moves it back | ASK |
| `email_send` | `{to, subject, body, cc, bcc}` | send via SMTP; a copy goes to the Sent folder when IMAP is set | ASK |
| `web_fetch` | `{url, max_chars}` | read a page's text | RO; `AIFORGE_ALLOW_WEB_FETCH=1` egress gate everywhere, chat included; `AIFORGE_WEB_FETCH_DISABLE=1` is the hard-off |
| `web_crawl` | `{url}` | page → clean markdown, saved to `work/web/<slug>/` dossier | RO; same egress gate |

There is **no web search**. The name and its aliases (`search_web`,
`websearch`, `google`, …) are intercepted and answered `web_search_removed`,
in chat and in the Doer alike — the query string was unfiltered outbound data.

### Context, resolvers & settings

| Tool | Args | Does | Gate |
|---|---|---|---|
| `context_gather` | `{kind: jira\|confluence, key}` | parallel cross-entity dossier (entity + linked pages/tickets/images), cached in the work folder | RO |
| `resolve_repo` | `{name}` | loose repo/service name → local path | RO |
| `search_chat_sessions` | `{query, limit}` | recall past chat sessions | RO |
| `session_actions` | `{failed_only, limit}` | what THIS chat ran (each action with its outcome) + the cleanup inventory (running jobs, new files, packages, containers, branches, with how to undo each) | RO |
| `list_repos` | `{}` | configured base folder + per-repo paths | RO |
| `set_repo_folder` / `set_repo_root` | `{repo, path}` / `{path}` | persist repo → folder mapping | allow |
| `set_integration_default` | `{tool, value}` | persist default Jira project / Confluence space | allow |

### Sandbox & secrets

| Tool | Args | Does | Gate |
|---|---|---|---|
| `host_command` | `{cmd, cwd}` | run a shell command on the HOST; exists only after `./run.sh --host-access` | reads: allow · changes: ASK (runs at once with the chat's approvals off), refused in tickets |
| `mount_folder` | `{path}` | **request** a host folder — it lands on the next `./run.sh`, and only once the HOST approves it (`--mount` or a prompt). An entry is a request, never a grant | ASK (allow in-box) |
| `unmount_folder` | `{path}` | drop a folder from the request list | allow |
| `save_secret` | `{name, value, purpose}` | store a key/token in the `security/` folder; memory records only WHERE it is, never the value | allow |

### Memory & learning

| Tool | Args | Does | Gate |
|---|---|---|---|
| `memory_lookup` | `{query}` | unified recall (all sources, ranked) | RO |
| `memory_write` | `{text, kind, tags, scope}` | save a fact; `scope:"global"` = recalled everywhere | allow |
| `remember_rule` | `{text, description, triggers, scope}` | persist an always-on user rule | allow |
| `note_consolidate` / `note_curate` | `{path, text}` / `{path}` | merge new knowledge into a note's OKR sections / re-verify a note against its live source | allow |
| `skill_search` / `learn_skill` | `{query}` / `{name, description, body, triggers, scope}` | find / author a reusable skill | RO / allow |
| `workflow_search` / `learn_workflow` | `{query}` / `{…, scripts: [{name, content, test}]}` | find / author a workflow; every script's test command is **actually run** before save (hard gate) | RO / allow |
| `create_job_script` | `{name, cron, script}` | save + schedule a recurring cron job | ASK (allow in-box) |

### Progress

`plan_progress` `{slug, status: running|done|failed}` flips a checklist item for
multi-part asks. It is handled in the chat loop before dispatch
(`chat_agent/_turn/_action.py`), not in the `TOOLS` registry.

## Pipeline Doer tools

The Doer's registry is `runtime/doer_tools/` (typed `FunctionTool`s).

> **`agents.yaml` does NOT filter the Doer.** `agents/doer.py` builds its tools
> via `adk_function_tools()` with no `role=`, so the Doer block is
> *documentation of intended scope*, not enforcement. Turning enforcement on
> without reconciling the list would strip the Doer's file/shell surface and
> brick it.

- **Intended scope**: `editor`, `bash`, `file_read`, `file_write`, `file_patch`,
  `list_dir`, `run_shell`, `think`, `finish`, `graphify_lookup`,
  `memory_lookup`, `skill_search`, `learn_skill`, `repo_map`, the five
  `codegraph_*` tools, `impacted_tests`, `grep_repo`, `serve`, `stop_service`,
  `subtask_update`, `git_commit`, `web_crawl`, plus Jira/Confluence **reads**
  (`jira_search/read/worklog/remote_links/transitions`,
  `confluence_search/read/children`).
- **Forbidden**: `ask_user`, `write_fact`, `write_plan`, `create_child_ticket`,
  `code_run`, `web_scan`, `web_execute_js`, `start_long_term_update`.
- Doer-only tools: `think` (traced no-op), `finish` (explicit termination —
  non-Doer callers get `agent_not_authorized` inside `tools/cognition.py`),
  `subtask_update`, `impacted_tests` (diff → covering tests), `memory_block`.
- Alias names a local model may emit (`read`, `write`, `bash`, `glob`,
  `todo_write`, `commit`, …) map to the canonical tools in `doer_tools.__all__`.
- Contract: `max_turns: 40`, `max_wall_s: 1500`, writes must resolve inside
  `scope_allowlist_globs`, halt after 2 consecutive compile failures.

## Which agent gets which tools

From `agents/agents.yaml`. For every role **except the Doer** this is enforced
twice: the tool schema is filtered per role before the agent boots
(`agents/loader.tools_schema_for_role`) and every call is re-checked at the tool
boundary.

| Agent | Tools |
|---|---|
| **Chat** (simple/act) | the full 112-tool registry above |
| **Chat** (plan mode) | read-only subset only (`_registry._READONLY_TOOLS`) — inspect, recall, all Jira/Confluence/GitLab/web **reads**, `context_gather`, resolvers; every mutating tool returns `blocked: plan_mode` |
| **Doer** | full build set above (edit + shell + verify + reads); unfiltered at runtime |
| **Researcher** | `file_read`, `list_dir`, `grep`/`grep_repo`, `repo_map`, `graphify_lookup`, `memory_lookup`, view-only `editor`, `web_read` + `web_crawl` for a URL it was GIVEN (there is no web search), Jira/Confluence reads. No writes, no shell, no `git_commit` |
| **Architect** | `graphify_lookup`, `memory_lookup`, view-only `editor`, `grep_repo`, `repo_map`, `resolve_repo`, `web_crawl`, Jira/Confluence reads. No writes/shell — and no `file_read` (the view-editor is the read path) |
| **Planner** | same read set as Architect + `jira_worklog`; `write_plan` / `create_child_ticket` are server-side ops, not model tools |
| **Live-verifier** | `bash`, `file_read`, `grep`, `web_crawl` (runs the real recipe; can't edit) |
| **Ctx fan-out** | narrow read sets — `ctx_memory`: `memory_lookup`; `ctx_repomap`: repo-map + graphify + grep + `file_read` + view-editor; `ctx_conventions`: grep + `file_read` + view-editor |
| **Enhancer / gap_eval** | no allowlist, but all write/exec tools forbidden |
| **Verifier, Refiner, Feedback, Learner, Triage, Validator, verify_*** | tool-less (`forbidden: ALL`) — pure text stages |

`editor` is view-only for Architect/Planner/Researcher/ctx roles via
`editor_commands: [view]` (enforced inside `tools/editor.py`).

## Scripts: the `aiforge-tool` CLI

Job and workflow scripts never hand-roll `curl`: `aiforge-tool <tool_name>
'<json args>'` dispatches into the same chat registry with the configured
integration (URL + auth from Settings). Read-only tools only, by default;
`AIFORGE_TOOL_CLI_ALLOW_WRITES=1` for operator-audited jobs
(`runtime/tool_cli.py`). `aiforge-tool --list` enumerates.

## Graphify graph

`graphify_lookup` reads a repo's `graphify-out/graph.json` **directly** — no
database, no loader step. Pass a label, file path or substring and get the
matched nodes plus their k-hop neighbours typed by relation (`calls`, `uses`,
`contains`, `inherits`, `imports_from`, and the LLM-extracted `rationale_for`
edges that source alone cannot give you). The graph is parsed once per process;
`ok: false` when no repo scope is known or the file is unreadable, so the agent
loop keeps moving (`runtime/graphify_lookup_tool.py`). Available to
Architect/Planner/Doer/Researcher/ctx_repomap.

Refresh: `scripts/runtime/aiforge-graphify-all.sh`,
`scripts/runtime/graphify-nightly.sh`; install the CLI via
`run.sh --with-graphify`.
