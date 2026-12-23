"""OpenAI-native function schemas for the chat agent's tools — ALL of them.

The text ACTION/ARGS_JSON protocol makes local models fumble arguments into
``ARGS_JSON: {}``. Native OpenAI tool-calling (what OpenWebUI uses) returns real
structured arguments instead. Every tool in the ``TOOLS`` registry gets a native
schema: a rich, described one from :data:`CATALOG` where the arg shape is known,
or a permissive fallback (``additionalProperties: true``) otherwise — so a new
registry tool is automatically exposed natively too.

Schema names MUST equal the ``TOOLS`` registry keys so a native ``tool_calls``
reply dispatches through the exact same path as a text ACTION.
"""
from __future__ import annotations

import re

from ._families import (
    FAMILIES,
    FAMILY_TOOLS,
    family_index,
    family_members,
    named_families,
)

# Compact type DSL → JSON-schema property fragment.
_T = {
    "s": {"type": "string"},
    "i": {"type": "integer"},
    "b": {"type": "boolean"},
    "arrs": {"type": "array", "items": {"type": "string"}},
    "arr": {"type": "array"},
    "arro": {"type": "array", "items": {"type": "object"}},
    "obj": {"type": "object"},
}

# name -> (description, {prop: type_code}, (required, …))
# Arg shapes mirror the system-prompt tool catalog (_prompt_text.py). Every property
# is optional at the schema level except those in the required tuple; the object
# stays open (additionalProperties) so an extra documented key still passes.
CATALOG: dict = {
    # ── handled by the loop itself, not the TOOLS registry ───────────────
    "plan_progress": ("Your task board. New slug + title adds an item "
                      "(after/before/position places it); known slug + status "
                      "moves it; remove:true drops it; order re-sorts. Slug "
                      "\"repos\" + work_in/read_only records which repositories "
                      "you change. decision: one line on a choice the user "
                      "should know.",
                      {"slug": "s", "title": "s", "status": "s", "decision": "s",
                       "remove": "b", "after": "s", "before": "s",
                       "position": "i", "order": "arrs",
                       "work_in": "arr", "read_only": "arr"}, ()),
    # ── files / editing ──────────────────────────────────────────────────
    "file_read": ("Read a file. A big source file comes back as its outline "
                  "(classes/functions with line ranges): then pass symbol "
                  "(a function or Class.method) to read just that part, or "
                  "full:true for the whole file.",
                  {"path": "s", "symbol": "s", "full": "b"}, ("path",)),
    "read_files": ("Read MANY files in ONE call (batched file_read). Pass a "
                   "`paths` list — ALWAYS prefer this over reading files one at "
                   "a time when you need several.", {"paths": "arrs"}, ("paths",)),
    "batch_tools": ("Run several READ-ONLY lookups in ONE step instead of one "
                    "per reply: calls = [{tool, args}, …] (at most 10; file_read, "
                    "read_files, read_lines, grep, find, list_dir, git_status/"
                    "diff/log/blame, codegraph_*, notebook_read, lsp, jira/"
                    "confluence/gitlab reads, a read-only run_command like `ls`). "
                    "They run in order (plain reads together) and every result "
                    "comes back before your next step. A string arg \"$N.key\" is "
                    "call N's result field (1-based): \"$1.files\" = the files a "
                    "grep/find matched, \"$2.matches[0]\". No writes or commands "
                    "that change anything.",
                    {"calls": "arro"}, ("calls",)),
    "notebook_read": ("Read a Jupyter notebook (.ipynb) as cells: index "
                      "(0-based), id, type, source, short outputs. cells = "
                      "\"2-4\" or [0, 3] narrows it; outputs:false hides "
                      "outputs. Use this, not file_read, for notebooks.",
                      {"path": "s", "cells": "s", "outputs": "b"}, ("path",)),
    "notebook_edit": ("Edit a .ipynb by cells, keeping the JSON valid and every "
                      "other cell byte-for-byte. ops = [{op, …}] (op is "
                      "required) applied all or nothing: replace {index|cell_id, source} or {index|cell_id,"
                      " old_text, new_text}; insert {index (position, omit = "
                      "append) | after_id, cell_type code|markdown|raw, source}; "
                      "delete {index|cell_id}; set_type {index|cell_id, "
                      "cell_type}; clear_outputs {index|cell_id}; "
                      "clear_all_outputs {}. A changed code cell's old outputs "
                      "are cleared. A missing path creates a new notebook.",
                      {"path": "s", "ops": "arro"}, ("path", "ops")),
    "notebook_run": ("Run a notebook's code cells (all, or cells = \"0-3\") in "
                     "the persistent IPython kernel and save their outputs "
                     "into the .ipynb. Stops at the first error unless "
                     "stop_on_error:false.",
                     {"path": "s", "cells": "s", "timeout": "i",
                      "stop_on_error": "b"}, ("path",)),
    "file_write": ("Create/overwrite a file (syntax-checked; force:true "
                   "overrides). A big source file you saw only as an outline "
                   "needs overwrite:true; dropping lines you added this turn "
                   "needs drop_edits:true.",
                   {"path": "s", "content": "s", "force": "b", "overwrite": "b",
                    "drop_edits": "b"},
                   ("path", "content")),
    "file_create": ("Create a new file.", {"path": "s", "content": "s"},
                    ("path", "content")),
    "file_patch": ("Replace old_text with new_text in a file. old_text is the "
                   "file's text as it is now — copy it from a read WITHOUT the "
                   "line-number prefix, include enough lines to make it unique "
                   "(or pass replace_all:true to change every occurrence). Small "
                   "whitespace/indent slips are forgiven; on a miss the closest "
                   "lines come back.",
                   {"path": "s", "old_text": "s", "new_text": "s", "replace_all": "b",
                    "force": "b"},
                   ("path", "old_text", "new_text")),
    "multi_edit": ("Apply several find/replace edits across one or many files "
                   "atomically: {\"edits\": [{\"path\", \"old_str\", "
                   "\"new_str\", \"replace_all\"?}]} (a top-level \"path\" serves "
                   "edits without their own). Same matching rules as file_patch.",
                   {"edits": "arr", "path": "s"}, ("edits",)),
    "editor": ("Structured editor with syntax-check + undo. command: view|"
               "create|str_replace|insert|undo_edit.",
               {"command": "s", "path": "s", "old_str": "s", "new_str": "s",
                "file_text": "s", "insert_line": "i"}, ("command", "path")),
    "list_dir": ("List a directory.", {"path": "s"}, ("path",)),
    "find": ("Fuzzy-locate files/dirs by partial name.",
             {"name": "s", "kind": "s"}, ("name",)),
    "grep": ("Recursively search file contents.", {"pattern": "s", "path": "s"},
             ("pattern",)),
    "read": ("Read a file: its lines, numbered, from offset (0-based first "
             "line, default 0) for limit lines (default 2000). Use this for "
             "every file read — not cat, sed, head or python.",
             {"path": "s", "offset": "i", "limit": "i"}, ("path",)),
    "read_lines": ("Read a line range from a file. Several parts of one file: "
                   "pass ranges [[start, end], …] to read them in ONE call. "
                   "Read a whole function or 150+ lines at a time, not "
                   "20-40 line slices; a range you already read is still in "
                   "this conversation — do not read it again.",
                   {"path": "s", "start": "i", "end": "i", "ranges": "arr"}, ("path",)),
    "summarize_doc": ("Summarize an attached/loaded document (pdf/docx/xlsx/pptx). "
                      "Give the file name/path. Optional `pages` selects a page "
                      "range to summarize ONLY those pages/sections — e.g. "
                      "\"10-20\" or \"3,5,7-9\"; omit for the whole document. "
                      "Handles tables, embedded images, and OCRs scanned PDFs.",
                      {"path": "s", "pages": "s"}, ("path",)),
    "pptx_read": ("Read a PowerPoint deck (.pptx): each slide's index (1 = "
                  "first), layout, title, every shape's text with its id and "
                  "name, speaker notes, and whether it holds images, tables or "
                  "charts. Optional slides (\"2-4\", \"1,3\") limits it.",
                  {"path": "s", "slides": "s"}, ("path",)),
    "pptx_create": ("Create a new .pptx deck from an outline. slides = "
                    "[{title, subtitle? (title slide: big centred title + subtitle; also the first slide when it has only a title), bullets: [\"text\", [\"sub-point\"], "
                    "{\"text\": .., \"level\": 2}], notes?, image? (local "
                    "file), table? ([[\"head\", ..], [\"cell\", ..]]), "
                    "layout? (layout name)}]. style = plain (default: white, "
                    "Calibri, one accent bar) | classic (off-white, Georgia, navy "
                    "titles over a rule) | business (white, dark-blue title band) "
                    "| modern (dark charcoal, light text, teal accent); accent = "
                    "hex to change the style's accent colour. template = an "
                    "existing .pptx path or a saved template's name (see "
                    "pptx_templates) whose layouts and theme are reused.",
                    {"path": "s", "slides": "arr", "template": "s",
                     "style": "s", "accent": "s"}, ("path", "slides")),
    "pptx_edit": ("Edit an existing .pptx in place (or save to out_path). "
                  "ops run in order, all or nothing; slide numbers are 1-based. "
                  "{op: replace_text, find, replace, slides?, notes?} | "
                  "{op: set_title, slide, text} | {op: set_bullets, slide, "
                  "bullets} | {op: set_notes, slide, text} | {op: add_slide, "
                  "index?, title, bullets, notes?, image?, table?} | "
                  "{op: delete_slide, slide} | {op: move_slide, slide, to} | "
                  "{op: add_image, slide, image, left?, top?, width?, height? "
                  "(inches)} | {op: add_table, slide, rows, left?, top?, "
                  "width?, height?}. Read the deck with pptx_read first.",
                  {"path": "s", "ops": "arr", "out_path": "s"},
                  ("path", "ops")),
    "pptx_save_template": ("Save a .pptx's layouts and theme (not its slides) "
                           "as a named deck template, for pptx_create "
                           "template: <name>. name = letters, digits, - or _; "
                           "an existing name needs overwrite: true.",
                           {"path": "s", "name": "s", "overwrite": "b"},
                           ("path", "name")),
    "pptx_templates": ("List the saved deck templates (name, path, slide "
                       "size, layout names) and the built-in pptx_create "
                       "style names.", {}, ()),
    "format": ("Auto-format a file.", {"path": "s"}, ()),
    "rename_symbol": ("Rename a symbol across the project.",
                      {"path": "s", "old_name": "s", "new_name": "s"}, ()),
    "lsp": ("Symbol navigation: goto_definition|find_references|hover.",
            {"command": "s", "path": "s", "line": "i", "character": "i"},
            ("command", "path")),
    # ── run / build / test ───────────────────────────────────────────────
    "run_command": (
        "Run a shell command: tests, builds, git, installs. Not for reading or "
        "searching files (use the read tools / grep) and not for throwaway "
        "`python -c` scripts that poke at the code: write the change, then "
        "run the repo's tests. If it is still running after ~15s (or prints "
        "an error or a prompt first) you get its output so far and an id — "
        "then command_wait / command_output / command_kill; it is not killed. "
        "Pass timeout SECONDS only to cap it on purpose. "
        "background:true, or a trailing &, returns a handle immediately and "
        "leaves the process running. Several may run at once. The outcome "
        "is posted in this chat. Stop kills them. description: what the "
        "command does, in 3-8 plain words for the user (e.g. \"Running the "
        "coupon tests\") — shown next to the command.",
        {"cmd": "s", "description": "s", "timeout": "i", "background": "b"}, ("cmd",)),
    "command_wait": (
        "Wait on a running command (id from run_command). Returns as soon as "
        "it exits, prints an error or a prompt, or looks stuck; else after "
        "max_s (default grows 15→300 while it stays healthy).",
        {"id": "s", "max_s": "i"}, ("id",)),
    "command_output": (
        "Peek at a running command's new output since the last look, "
        "without waiting.", {"id": "s"}, ("id",)),
    "command_kill": (
        "Stop a running command (id from run_command) — then fix it and "
        "run it again.", {"id": "s"}, ("id",)),
    "show_logs": (
        "Show a log to the user in the Processes panel at the bottom of the "
        "chat, live. id: a command you started (run_command background:true "
        "for `docker logs -f app`, `journalctl -fu svc`, a server, a build); "
        "path: a log file to follow (tail -F, last `lines` lines first); "
        "neither: every running command of this chat. Use it whenever the "
        "user asks to see, show, tail or follow logs or output.",
        {"id": "s", "path": "s", "lines": "i", "description": "s"}, ()),
    "watch_until": (
        "Re-run one command until a condition holds — polling, monitoring, "
        "'wait until it's ready/done/green'. In chat this returns at once "
        "and the watch runs in the background (start several; the result is "
        "posted here; it does not hold the turn). An extra detail does not "
        "end it; Stop or a drop/replace message does. "
        "Derive interval_s/max_checks/timeout_s from what the user asked for — "
        "'monitor for 10 minutes every 15 seconds' is interval_s=15, "
        "max_checks=40, timeout_s=600. until: exit_zero (default) | "
        "exit_nonzero | contains:TEXT | not_contains:TEXT | regex:PATTERN.",
        {"cmd": "s", "until": "s", "interval_s": "i", "max_checks": "i",
         "timeout_s": "i", "cmd_timeout": "i"}, ("cmd",)),
    "spawn_task": (
        "Start a SECOND agent on an independent slice: "
        "research, analysis, OR a coding layer/file that does not "
        "share your open edits. Default wait:true — it runs now and this tool "
        "returns its FINAL answer in THIS turn. wait:false starts a side chat "
        "and posts later (continue with your part). mode: simple (may edit) | "
        "plan (read-only). Give the full task text with paths and constraints.",
        {"task": "s", "mode": "s", "wait": "b"}, ("task",)),
    "schedule_task": (
        "Run an instruction LATER and REPEATEDLY. action: create | list | "
        "cancel. kind 'agent' runs the instruction itself in this chat "
        "(use when the user wants you to do it); kind 'ticket' (default) "
        "files a pipeline ticket. Tickets cannot be more frequent than 15 "
        "minutes; agent crons have no extra floor. A finished run posts a "
        "short outcome here. Cancel stops a running worker for ticket, "
        "agent, and script jobs. Webhook: POST /api/jobs/{id}/webhook with "
        "the API's existing Authorization bearer (AIFORGE_API_TOKEN). "
        "`until` is HOW LONG it keeps running — pass the user's own words "
        "('until tomorrow' -> until='tomorrow'); leave it out and the job "
        "closes itself after 2 hours. Only 'forever' when they asked for a "
        "permanent job. For waiting on something NOW, use watch_until.",
        {"action": "s", "name": "s", "instruction": "s", "cron": "s",
         "every_minutes": "i", "until": "s", "job_id": "i", "project": "s",
         "kind": "s"}, ()),
    "project": ("Detect + build/test/run the project.", {"action": "s"},
                ("action",)),
    "ensure_runtime": ("Install + verify missing toolchain binaries.",
                       {"tools": "arrs"}, ("tools",)),
    "run_tests": ("Run the project's tests. mode fast|all|discover.",
                  {"mode": "s", "pattern": "s"}, ()),
    "typecheck": ("Run the project's type-checker.", {}, ()),
    "serve": ("Start a server/app in the background. It is stopped after ttl_s "
              "seconds (default 1800); ttl_s: 0 keeps it until stop_service.", {"cmd": "s", "port": "i", "ttl_s": "i"}, ("cmd",)),
    "stop_service": ("Stop a service started with serve.", {"pid": "i"},
                     ("pid",)),
    "list_services": ("List background services you started.", {}, ()),
    "execute_ipython_cell": ("Run a Python/IPython code cell.", {"code": "s"},
                             ("code",)),
    # ── git ──────────────────────────────────────────────────────────────
    "git_status": ("Git working-tree status.", {"path": "s"}, ()),
    "git_diff": ("Git diff.", {"path": "s"}, ()),
    "git_log": ("Recent git commits.", {"path": "s", "limit": "i"}, ()),
    "git_blame": ("Git blame for a file.", {"path": "s"}, ("path",)),
    "github_pr": ("Open a GitHub PR from the current branch.",
                  {"title": "s", "body": "s", "base": "s", "draft": "b"}, ()),
    # ── memory / knowledge / skills ──────────────────────────────────────
    "memory_lookup": ("Recall learnings/decisions from memory, or restore text "
                      "a condense saved (id=off:..., offset pages).",
                      {"query": "s", "id": "s", "offset": "i"}, ()),
    "memory_write": ("Persist a durable fact/decision.",
                     {"text": "s", "kind": "s", "scope": "s", "tags": "arrs"},
                     ("text",)),
    "search_chat_sessions": ("Find things discussed in PAST chat sessions of "
                             "this project (all_projects=true: every "
                             "project, each hit labelled).",
                             {"query": "s", "limit": "i", "all_projects": "b"},
                             ("query",)),
    "session_actions": ("What THIS chat ran, with each outcome, and what it left "
                        "to clean up (running jobs, new files, packages, "
                        "containers, branches) with how to undo each.",
                        {"failed_only": "b", "limit": "i"}, ()),
    "remember_rule": ("Persist a user rule for every session (scope 'project': "
                      "only this project's chats; 'global': all).",
                      {"text": "s", "description": "s", "scope": "s",
                       "triggers": "arrs"}, ("text",)),
    "skill_search": ("Find reusable SKILL.md playbooks.", {"query": "s"},
                     ("query",)),
    "learn_skill": ("Author a reusable skill.",
                    {"name": "s", "description": "s", "body": "s",
                     "triggers": "arrs", "scope": "s"}, ("name", "body")),
    "workflow_search": ("Find reusable WORKFLOW.md procedures.", {"query": "s"},
                        ("query",)),
    "workflow_run": (
        "Run a saved workflow's script as ONE step (deploy, pipeline check, "
        "release …) instead of doing its steps call by call. Same waiting "
        "and ids as run_command. On failure you get the output and the "
        "written steps.",
        {"name": "s", "args": "arrs", "script": "s", "timeout": "i",
         "background": "b"}, ("name",)),
    "learn_workflow": ("Author a reusable multi-step workflow.",
                       {"name": "s", "description": "s", "body": "s",
                        "triggers": "arrs", "scope": "s", "scripts": "arr"},
                       ("name", "body")),
    "create_job_script": ("Save + schedule a recurring cron job script.",
                          {"name": "s", "cron": "s", "script": "s",
                           "description": "s"}, ("name", "script")),
    "note_curate": ("Re-verify a saved note against its live source.",
                    {"path": "s"}, ()),
    "note_consolidate": ("Merge new knowledge into a note's OKR sections.",
                         {"text": "s", "path": "s"}, ("text",)),
    "context_gather": ("Pull an entity + its linked pages/tickets/images in "
                       "parallel into a dossier.", {"kind": "s", "key": "s"},
                       ("kind", "key")),
    # ── repo / config resolution ─────────────────────────────────────────
    "resolve_repo": ("Loose repo/service name → local path.", {"name": "s"},
                     ("name",)),
    "set_integration_default": ("Persist a default project/space.",
                                {"tool": "s", "value": "s"}, ("tool", "value")),
    "set_repo_folder": ("Persist the local folder for a repo.",
                        {"repo": "s", "path": "s"}, ("repo", "path")),
    "set_repo_root": ("Persist the global base folder for all repos.",
                      {"path": "s"}, ("path",)),
    "list_repos": ("Show configured repo folders.", {}, ()),
    "host_command": ("Run a shell command on the HOST machine, outside the sandbox. "
                     "Reads run at once; a change follows this chat's approval setting.",
                     {"cmd": "s", "cwd": "s", "description": "s", "timeout": "i",
                      "background": "b"}, ("cmd",)),
    "mount_folder": ("Docker sandbox: ask for a HOST folder to be mounted (same "
                     "path); the user approves it on the host with `aiforge mount add` "
                     "(or ./run.sh) — tell them.",
                     {"path": "s"}, ("path",)),
    "save_secret": ("Store a key/token/password the user gives you in the "
                    "security folder; memory records only where it is. NEVER "
                    "write a secret into memory, notes or other files.",
                    {"name": "s", "value": "s", "purpose": "s"}, ("name", "value")),
    "remember_host": ("Save how to reach a machine when the user tells you "
                      "(or a way proved right): name, IPs, aliases, user, port, "
                      "method ssh_key|password|paramiko|other, key_path, secret "
                      "(the NAME of a save_secret entry, never the value), recipe "
                      "(the command shape that works), avoid (what fails). Saved "
                      "hosts are shown to you whenever a request names them.",
                      {"name": "s", "addresses": "arrs", "aliases": "arrs", "user": "s",
                       "port": "s", "method": "s", "key_path": "s", "secret": "s",
                       "recipe": "s", "avoid": "arrs", "notes": "s"}, ("name",)),
    "remember_run": ("Save how to run code in this repo when the user tells you "
                     "(python interpreter, working folder, env like PYTHONPATH, "
                     "test command, run command). Shown at the start of every run "
                     "in this repo.",
                     {"python": "s", "cwd": "s", "env": "s", "test_cmd": "s",
                      "run_cmd": "s", "repo": "s"}, ()),
    # ── code graph ───────────────────────────────────────────────────────
    "codegraph_query": ("Query the code graph.",
                        {"query": "s", "symbol": "s"}, ()),
    "codegraph_callers": ("Who calls this symbol.",
                          {"symbol": "s", "path": "s"}, ()),
    "codegraph_callees": ("What this symbol calls.",
                          {"symbol": "s", "path": "s"}, ()),
    "codegraph_impact": ("Blast radius of changing a symbol.",
                         {"symbol": "s", "path": "s"}, ()),
    "codegraph_explore": ("Explore the code graph around a symbol/topic.",
                          {"query": "s", "symbol": "s"}, ()),
    "code_search": (
        "Semantic / hybrid code search by natural language — ranks files by "
        "embedding similarity plus keyword overlap. No codegraph binary "
        "needed. Prefer this when looking for WHERE something lives by meaning "
        "('retry backoff', 'invoice tax calc'); use grep for an exact string.",
        {"query": "s", "top_k": "i", "path": "s"}, ("query",)),
    # ── Jira ─────────────────────────────────────────────────────────────
    "jira_search": ("READ: find/list Jira issues (text query or jql). Use this for 'get/show/list my tickets'.",
                    {"query": "s", "jql": "s", "limit": "s", "time": "b"}, ()),
    "jira_read": ("READ one Jira issue by key: fields, description, comments, attachments.", {"key": "s"}, ("key",)),
    "jira_worklog": ("All time logged on an issue.", {"key": "s"}, ("key",)),
    "jira_log_work": ("Record time against an issue.",
                      {"key": "s", "time_spent": "s", "comment": "s"},
                      ("key", "time_spent")),
    "jira_remote_links": ("Confluence pages + web links on an issue.",
                          {"key": "s"}, ("key",)),
    "jira_create": ("WRITE: create a NEW Jira issue marked as a draft instruction "
                    "([DRAFT] summary prefix + draft banner on the description). "
                    "Only when explicitly asked to create/file/raise one — never to look tickets up. "
                    "Default, unless they asked for more or gave you the text: summary is one line; description is one outcome line, a short numbered flow, then one done-when line.",
                    {"project": "s", "summary": "s", "issuetype": "s",
                     "description": "s"}, ("project", "summary")),
    "jira_update": ("WRITE: edit an existing Jira issue's fields. The description "
                    "is MERGED per `mode`: append | prepend | replace_section "
                    "(+`section` heading) | replace_text (+`find` exact text) | "
                    "replace (the COMPLETE description; refused if it drops "
                    "content unless `allow_loss`). Send only the part that changes.",
                    {"key": "s", "summary": "s", "description": "s",
                     "labels": "arrs", "status": "s", "mode": "s",
                     "section": "s", "find": "s", "allow_loss": "b"}, ("key",)),
    "jira_comments": ("READ the comments on a Jira issue.",
                      {"key": "s", "limit": "s"}, ("key",)),
    "jira_comment": ("WRITE: post a NEW comment onto a Jira issue. Default, unless they asked for more or gave you the text: one or two sentences. To read comments use jira_comments.", {"key": "s", "body": "s"},
                     ("key", "body")),
    "jira_transition": ("Move a Jira issue's status.",
                        {"key": "s", "transition": "s"}, ("key", "transition")),
    "jira_transitions": ("List available transitions for an issue.",
                         {"key": "s"}, ("key",)),
    "jira_assign": ("Assign a Jira issue.", {"key": "s", "assignee": "s"},
                    ("key",)),
    "jira_resolve_project": ("Loose project name → Jira project key.",
                             {"name": "s"}, ("name",)),
    "jira_myself": ("The authenticated Jira user.", {}, ()),
    "jira_projects": ("List Jira projects.", {}, ()),
    "jira_boards": ("List Agile boards.", {"project": "s"}, ()),
    "jira_sprints": ("List sprints on a board.",
                     {"board_id": "i", "state": "s"}, ()),
    "jira_sprint_issues": ("Issues in a sprint.",
                           {"sprint_id": "i", "time": "b"}, ()),
    "jira_dashboards": ("List Jira dashboards.", {}, ()),
    "jira_dashboard_read": ("Read a dashboard + gadgets.", {"id": "i"}, ("id",)),
    "jira_dashboard_create": ("Create a dashboard.",
                              {"name": "s", "description": "s", "share": "s"},
                              ("name",)),
    # ── Confluence ───────────────────────────────────────────────────────
    "confluence_search": ("READ: find/list Confluence pages (text query or cql).",
                          {"query": "s", "cql": "s"}, ()),
    "confluence_read": ("READ one Confluence page (id, or title+space).",
                        {"id": "s", "title": "s", "space": "s"}, ()),
    "confluence_create": ("WRITE: create a NEW Confluence page — by default the page is PUBLISHED (its link works at once) and its TITLE starts with [DRAFT] so the user can review it and remove the prefix; pass publish=false only when the user explicitly wants an unpublished Confluence draft. For a page with a mermaid diagram, the fence is shown in chat first; call this when a later message asks to commit or publish (or the same message already says commit/publish). Do not ASK permission — the Approve gate covers the call. Never use this to look pages up. "
                          "Default, unless they asked for more or gave you the text: a process page opens with a short numbered flow and a mermaid flowchart, then a few bullets or one small table. Do not invent a flowchart for notes or a reference table.",
                          {"title": "s", "space": "s", "body": "s",
                           "parent_id": "s", "publish": "b"},
                          ("title", "space", "body")),
    "confluence_update": ("WRITE: edit an existing Confluence page. `body` is "
                          "MERGED into the live page per `mode`: append | prepend | "
                          "replace_section (+`section` heading) | replace_text "
                          "(+`find` exact text from confluence_read) | replace "
                          "(the COMPLETE page, tables/macros kept; refused if it "
                          "drops content unless `allow_loss`). Send only the part "
                          "that changes. To PUBLISH a draft (only when the user "
                          "asked) pass publish=true; with no body it publishes the "
                          "page as it is.",
                          {"id": "s", "body": "s", "title": "s", "mode": "s",
                           "section": "s", "find": "s", "allow_loss": "b",
                           "publish": "b"},
                          ("id",)),
    "confluence_attach": ("Upload a file as a page attachment.",
                          {"id": "s", "path": "s", "url": "s"}, ("id",)),
    "confluence_children": ("Direct child pages.", {"id": "s"}, ("id",)),
    "confluence_descendants": ("All descendant pages.", {"id": "s"}, ("id",)),
    "confluence_spaces": ("List spaces.", {}, ()),
    "confluence_page_by_title": ("Find a page id by exact title.",
                                 {"space": "s", "title": "s"},
                                 ("space", "title")),
    "confluence_labels": ("Read a page's labels.", {"id": "s"}, ("id",)),
    "confluence_add_label": ("Add labels to a page.",
                             {"id": "s", "labels": "arrs"}, ("id", "labels")),
    "confluence_comments": ("READ the comments on a Confluence page.",
                            {"id": "s"}, ("id",)),
    "confluence_comment": ("WRITE: post a NEW comment onto a page. Default, unless they asked for more or gave you the text: one or two sentences. To read comments use confluence_comments.", {"id": "s", "body": "s"},
                           ("id", "body")),
    "confluence_resolve_space": ("Loose space name → space key.",
                                 {"name": "s"}, ("name",)),
    # ── GitLab ───────────────────────────────────────────────────────────
    "gitlab_search": ("READ: find/list GitLab issues.",
                      {"query": "s", "project": "s", "state": "s"}, ()),
    "gitlab_read": ("READ one GitLab issue: fields + comments.",
                    {"project": "s", "iid": "i"},
                    ("project", "iid")),
    "gitlab_create": ("WRITE: create a NEW GitLab issue. Only when explicitly asked to create one — never to look issues up.",
                      {"project": "s", "title": "s", "description": "s",
                       "labels": "arrs"}, ("project", "title")),
    "gitlab_update": ("WRITE: edit an existing GitLab issue.",
                      {"project": "s", "iid": "i", "title": "s",
                       "labels": "arrs", "state_event": "s"}, ("project", "iid")),
    "gitlab_comment": ("WRITE: post a NEW comment onto a GitLab issue.",
                       {"project": "s", "iid": "i", "body": "s"},
                       ("project", "iid", "body")),
    "gitlab_mr_create": ("WRITE: open a NEW GitLab merge request.",
                         {"project": "s", "source_branch": "s",
                          "target_branch": "s", "title": "s", "description": "s"},
                         ("project", "source_branch", "target_branch", "title")),
    "gitlab_mr_comment": ("WRITE: post a NEW comment onto a GitLab MR.",
                          {"project": "s", "iid": "i", "body": "s"},
                          ("project", "iid", "body")),
    "gitlab_pipelines": (
        "READ: list recent GitLab CI pipelines for a project (newest first). "
        "Use to answer 'is the build green', 'what ran on this branch'.",
        {"project": "s", "ref": "s", "status": "s", "sha": "s", "limit": "i"},
        ()),
    "gitlab_pipeline": (
        "READ one GitLab CI pipeline: status, every job, and the log tail of "
        "whatever failed. Address it by pipeline_id, or by ref/branch (latest "
        "on that branch), or by sha — or omit all three for the project's "
        "latest. This is a SNAPSHOT: if the pipeline is still running and the "
        "user wants the outcome, use gitlab_pipeline_watch instead. When a "
        "job ran SonarQube or Black Duck, `scans` holds what that scan found "
        "(quality gate, issues, policy violations, vulnerabilities) — read "
        "it before answering about code quality or security.",
        {"project": "s", "pipeline_id": "i", "ref": "s", "sha": "s",
         "logs": "b", "log_chars": "i", "scans": "b"},
        ()),
    "gitlab_pipeline_watch": (
        "READ (long-running): watch a GitLab CI pipeline until it FINISHES, "
        "then report whether it "
        "passed and why it failed. Same addressing as gitlab_pipeline. Use "
        "this whenever the user wants the OUTCOME of a pipeline that is still "
        "running ('tell me when the build finishes', 'did my push pass'). ONE "
        "call covers the whole watch — do NOT poll gitlab_pipeline in a loop.",
        {"project": "s", "pipeline_id": "i", "ref": "s", "sha": "s",
         "interval_s": "i", "timeout_s": "i", "max_checks": "i"},
        ()),
    # ── scan results ─────────────────────────────────────────────────────
    "sonar_report": (
        "READ a SonarQube scan result: quality gate (and which condition "
        "failed), open issues by severity with file and line, security "
        "hotspots, coverage. Address it by url (a Sonar link, e.g. from a CI "
        "job log) or by project key, with an optional branch or pull_request.",
        {"url": "s", "project": "s", "branch": "s", "pull_request": "s",
         "limit": "i"},
        ()),
    "blackduck_report": (
        "READ a Black Duck scan result: policy status, the components in "
        "violation and the rules they break, open vulnerabilities by "
        "severity. Address it by url (the Black Duck link Detect prints in a "
        "CI job log) or by project and version names.",
        {"url": "s", "project": "s", "version": "s", "limit": "i"},
        ()),
    # ── email ────────────────────────────────────────────────────────────
    "email_send": ("Send an email via SMTP.",
                   {"to": "s", "subject": "s", "body": "s", "cc": "s",
                    "bcc": "s", "html": "b"}, ("to", "subject", "body")),
    "email_read": ("Read or search emails via IMAP (subject, sender and text).",
                   {"query": "s", "limit": "i", "folder": "s",
                    "unseen_only": "b"}, ()),
    "email_draft": ("Save an email in the mailbox's Drafts folder. Sends nothing.",
                    {"to": "s", "subject": "s", "body": "s", "cc": "s", "bcc": "s",
                     "html": "s"}, ("body",)),
    "email_trash": ("Move emails to the trash / Deleted Items folder, by keyword "
                    "(query: subject + sender; in_body also the text) or by uids "
                    "from email_read. undo = the id a call returned.",
                    {"query": "s", "uids": "arr", "folder": "s", "limit": "i",
                     "in_body": "b", "undo": "s"}, ()),
    # ── web ──────────────────────────────────────────────────────────────
    "web_fetch": ("Read a page's text.", {"url": "s", "max_chars": "i"},
                  ("url",)),
    "web_crawl": ("Fetch a page as markdown + save to the web dossier.",
                  {"url": "s"}, ("url",)),
    # ── delegation / mcp / browser ───────────────────────────────────────
    "delegate_to_agent": ("Delegate a sub-task to another agent.",
                          {"task": "s", "agent": "s"}, ("task",)),
    "delegate": ("Delegate a sub-task to another agent.",
                 {"task": "s", "agent": "s"}, ("task",)),
    "mcp": ("Call an MCP tool.",
            {"server": "s", "tool": "s", "args": "obj"}, ()),
    # The dispatcher's argument is `command`, not `action` — a schema naming
    # the wrong key made every native browse tool-call arrive with no command.
    "browse": ("Drive a headless browser: command = goto|screenshot|click|fill|"
               "extract_text|viewport|wait_for|console|scroll|type|key_press|"
               "mouse_click|close. click/fill take a selector (CSS or "
               "text=Visible label); key_press takes key (Enter, Tab, "
               "Control+A); scroll takes dx/dy pixels; mouse_click takes x/y "
               "(and button). A screenshot is shown to the user under your answer.",
               {"command": "s", "url": "s", "selector": "s", "text": "s",
                "key": "s", "x": "i", "y": "i", "button": "s",
                "dx": "i", "dy": "i",
                "path": "s", "width": "i", "height": "i", "state": "s",
                "ms": "i", "full_page": "b", "clear": "b",
                "errors_only": "b"}, ("command",)),
    # ── visual verification ──────────────────────────────────────────────
    "ui_check": ("Open the running app in a headless browser, screenshot it, "
                 "and report what a vision model SEES plus the page's console "
                 "and network errors. Pass url= for an app already running, or "
                 "cmd= to start it first. Also the way to answer a user who "
                 "asks for a screenshot: the image is shown to them under "
                 "your answer.",
                 {"url": "s", "cmd": "s", "path": "s", "port": "i",
                  "width": "i", "height": "i", "full_page": "b",
                  "settle_ms": "i", "ready_timeout_s": "i", "label": "s"}, ()),
    "ui_ask": ("Ask the vision model a follow-up question about a capture "
               "ui_check already took.",
               {"capture_id": "s", "question": "s"}, ("capture_id",)),
}


def _fn(name: str, desc: str, props: dict, required: tuple) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {
            "type": "object",
            "properties": {k: _T.get(v, _T["s"]) for k, v in props.items()},
            "required": list(required), "additionalProperties": True}}}


def _permissive(name: str) -> dict:
    """Fallback schema for a tool whose arg shape isn't catalogued — the object
    stays fully open so the model supplies the args it knows from the prompt's
    tool catalog. Guarantees EVERY registry tool is callable natively."""
    return {"type": "function", "function": {
        "name": name,
        "description": f"{name} tool — see the system prompt's tool catalog for "
                       "its arguments.",
        "parameters": {"type": "object", "properties": {},
                       "additionalProperties": True}}}


def _registry_names() -> list[str]:
    """All tool names from the live registry (so a newly-added tool is auto-
    exposed). Falls back to the catalog keys if the registry can't be imported."""
    try:
        from .._registry import TOOLS
        return list(TOOLS)
    except Exception:  # noqa: BLE001 — never let schema-build break a turn
        return list(CATALOG)


#: Tools the chat loop handles before the registry is consulted.
LOOP_TOOLS = ("plan_progress",)


def _build() -> list[dict]:
    out: list[dict] = []
    for name in dict.fromkeys([*_registry_names(), *LOOP_TOOLS]):
        if name in CATALOG:
            desc, props, req = CATALOG[name]
            out.append(_fn(name, desc, props, req))
        else:
            out.append(_permissive(name))
    return out


NATIVE_TOOL_SCHEMAS: list[dict] = _build()
NATIVE_TOOL_NAMES = frozenset(s["function"]["name"] for s in NATIVE_TOOL_SCHEMAS)

# What a small model can actually choose among. Claude Code and Cursor keep
# about this many tools in front of the agent. The rest of the registry stays
# in the prompt and is still callable as a text ACTION; it is added to the
# native list only when the message names that system. watch_until and
# schedule_task are NOT core: they are the "watch" / "schedule" families
# (_families.py), added by cue, by name or by tool_help.
#: 18, not 24: editor and file_create duplicated file_patch/file_write,
#: git_status/git_diff/repo_map the shell and the read tools, session_actions
#: the action log — near-duplicate choices for a small model (OpenCode offers
#: 10). They stay callable (text ACTION, tool_help); jobs, spawn_task and
#: memory stay core.
_CORE_ACT = frozenset({
    "plan_progress", "tool_help",
    "file_read", "read_files", "read_lines", "list_dir", "find", "grep",
    "batch_tools",
    "file_patch", "multi_edit", "file_write",
    "run_command", "run_tests", "spawn_task",
    "command_wait", "command_output", "command_kill",
    "memory_lookup", "memory_write", "remember_host", "remember_run",
})
_CORE_READ = frozenset({
    "plan_progress", "tool_help",
    "file_read", "read_files", "read_lines", "list_dir", "find", "grep",
    "batch_tools",
    "memory_lookup", "git_status", "git_diff", "repo_map", "code_search",
    "search_chat_sessions", "session_actions",
})
def _one_read() -> bool:
    """One OpenCode-shaped ``read`` tool in the list instead of file_read /
    read_files / read_lines (``AIFORGE_CHAT_ONE_READ=1``). The others stay
    callable. tomlkit: the same model used OpenCode's read 49 times and ours
    4 — file_read hands back an OUTLINE for a big file, so it read code with
    cat | sed (53 of its first 100 calls) and edited first at call 100."""
    import os
    return os.environ.get("AIFORGE_CHAT_ONE_READ", "0").strip().lower() in (
        "1", "true", "yes", "on")


_TOOL_HELP = {"type": "function", "function": {
    "name": "tool_help",
    "description": (
        "Add a tool that is not in your list: pass its exact name, or a "
        "family name from your instructions (jira, web, ...) to add all "
        "of that family's tools. They are callable on your next step."
    ),
    "parameters": {"type": "object", "properties": {
        "name": {"type": "string"}}, "required": ["name"]},
}}


def _schema_name(schema: dict) -> str:
    return ((schema.get("function") or {}).get("name") or "")


def _named_tool_hits(text: str, schemas: list[dict]) -> set[str]:
    """Tools whose exact name the user wrote."""
    found = set()
    for schema in schemas:
        name = _schema_name(schema)
        if name and re.search(rf"\b{re.escape(name)}\b", text or ""):
            found.add(name)
    return found


def filter_native(schemas: list[dict], *, mode: str = "act",
                  text: str = "", builder: str = "",
                  extra: set[str] | None = None) -> list[dict]:
    """The native schemas for this turn.

    Act mode gets the core coding tools. Plan and analyze get the read-only
    core, so the model is not invited to call a write that the loop will
    reject. A family the text points at (Jira, an issue key, a URL, a merge
    request, mail, …) or a tool named exactly adds those tools (read-only
    ones, in plan mode). ``extra`` holds tool or family names added by
    ``tool_help`` or kept from earlier turns of the session."""
    readonly = (mode or "act").lower() in ("plan", "analyze")
    keep = set(_CORE_READ if readonly else _CORE_ACT)
    if _one_read():
        keep = (keep - {"file_read", "read_files", "read_lines"}) | {"read"}
    if builder and not readonly:
        from .._registry import _BUILDER_FINALIZE_TOOL
        fin = _BUILDER_FINALIZE_TOOL.get(builder)
        if fin:
            keep.add(fin)
    extra = set(extra or ())
    families = named_families(text) | (extra & set(FAMILIES))
    names = [_schema_name(s) for s in schemas]
    wanted = set(extra) | _named_tool_hits(text, schemas)
    for fam in families:
        wanted |= family_members(fam, names) | set(FAMILY_TOOLS.get(fam, ()))
    if readonly:
        from .._registry import _READONLY_TOOLS
        wanted &= set(_READONLY_TOOLS) | {"plan_progress", "tool_help"}
    keep |= wanted
    out = [s for s in schemas if _schema_name(s) in keep]
    if not any(_schema_name(s) == "tool_help" for s in out):
        out.append(_TOOL_HELP)
    return out


def native_family_index(schemas: list[dict], mode: str = "act") -> str:
    """The one-line-per-family index for the native system rules."""
    readonly = (mode or "act").lower() in ("plan", "analyze")
    allowed = None
    if readonly:
        from .._registry import _READONLY_TOOLS
        allowed = set(_READONLY_TOOLS)
    return family_index([_schema_name(s) for s in schemas],
                        _CORE_READ if readonly else _CORE_ACT, allowed)
