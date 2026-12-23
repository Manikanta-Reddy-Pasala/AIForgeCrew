from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from ._cmd_guard import (  # noqa: F401  # re-exported
    _BASH,
    _BLANKET_ADD_SELECTORS,
    _ENV_ASSIGN_RE,
    _GIT_GLOBAL_VALUE_OPTS,
    _NODE_PMS,
    _NODE_SERVER_SUBS,
    _SCRIPT_EXTS,
    _SCRIPT_RUNNERS,
    _SEGMENT_SPLIT_RE,
    _SERVER_BY_PROG,
    _SERVER_PREFIX_WORDS,
    _SERVER_PROGRAMS,
    _SERVER_PY_MODULES,
    _cmd_starts_server,
    _git_subcommand,
    _is_autostage_commit,
    _is_blanket_add,
    _is_blanket_git,
    _is_literal_path,
    _is_server_start,
    _mask_noncode,
    _node_pm_starts_server,
    _NonCodeMasker,
    _peel_benign_prefixes,
    _peel_prefixes,
    _preflight_missing_path,
    _python_starts_server,
    _resolved,
    _script_arg,
    _script_missing_error,
    _script_starts_server,
    _script_token,
    _segment_starts_server,
    _segment_tokens,
)
from ._obs_trim import (  # noqa: F401  # re-exported
    _OBS_TEXT_KEYS,
    _cut_at_structure,
    _largest_text_key,
    _smart_truncate_obs,
    _trimmed_json,
)
from ._shell_wait import (  # noqa: F401  # re-exported
    _await_exit,
    _collect_output,
    _drain,
    _kill_proc,
    _timeout_result,
)
from ._spool import Spool, live_output_env

# Digits too: a tool name like `s3_get` was cut to `s`. See _prompt._credible_action
# for why a match alone is not yet a tool call.
_ACTION_RE = re.compile(r"ACTION:\s*([a-z_]\w*)", re.IGNORECASE | re.ASCII)
_ARGS_RE = re.compile(r"ARGS_JSON:\s*(\{.*\})", re.IGNORECASE | re.DOTALL)
_ARGS_HEAD_RE = re.compile(r"ARGS_JSON:\s*(?=\{)", re.IGNORECASE)
_ARGS_DECODER = json.JSONDecoder()


class ArgsMatch:
    """Where a step's ``ARGS_JSON`` object sits in its text — shaped like the
    regex match it replaces (``group(1)``, ``start(1)``, ``end(1)``) — plus
    the decoded ``args``."""

    __slots__ = ("args", "_start", "_end", "_text")

    def __init__(self, text: str, start: int, end: int, args) -> None:
        self._text, self._start, self._end, self.args = text, start, end, args

    def group(self, _n: int = 1) -> str:
        return self._text[self._start:self._end]

    def start(self, _n: int = 1) -> int:
        return self._start

    def end(self, _n: int = 1) -> int:
        return self._end


def search_args_json(text: str) -> "ArgsMatch | None":
    """The JSON object after the first ``ARGS_JSON:`` marker, or None.

    The object ends where its JSON ends (``raw_decode``), not at the LAST
    ``}`` in the text: a greedy ``\\{.*\\}`` swallowed any THOUGHT prose after
    the args that mentioned a brace (code the model talked about), the JSON
    no longer parsed, and the call was skipped."""
    text = text if isinstance(text, str) else ""
    head = _ARGS_HEAD_RE.search(text)
    if not head:
        return None
    try:
        args, end = _ARGS_DECODER.raw_decode(text, head.end())
    except ValueError:
        return None
    return ArgsMatch(text, head.end(), end, args)


_FINAL_RE = re.compile(r"FINAL:\s*(.*)", re.IGNORECASE | re.DOTALL)
_ASK_RE = re.compile(r"ASK:\s*(.*)", re.IGNORECASE | re.DOTALL)
# Everything after ``THOUGHT:`` up to the next ``\nMARKER:`` line, or the end.
# Written as a tempered greedy token rather than ``(.*?)(?:\n[A-Z_]+:|$)``:
# a reluctant quantifier whose follower can match the empty string (``$``
# is zero-width) is the shape S6019 flags, and it read as if stopping were
# optional. This says the same thing in one pass — consume anything that is
# not the start of the next marker line. ``[ \t]*`` after the colon, NOT
# ``\s*``: eating the newline would let the token consume the very marker
# line that is supposed to stop it.
_THOUGHT_RE = re.compile(r"THOUGHT:[ \t]*((?:(?!\n[A-Z_]+:)[\s\S])*)",
                         re.IGNORECASE)

_MAX_OBS = 6000  # truncate tool output fed back to the model
#: Output a finished command keeps (the observation cap then decides what the
#: model sees): enough for a test run's whole failure list.
_MAX_CMD_KEEP = 40000
#: What the model sees of a test or build command: a pytest run with a dozen
#: failures is ~15K, and the 6K tail kept only the last two (OpenCode keeps
#: 50K). Env ``AIFORGE_CHAT_MAX_OBS_TEST``.
try:
    _MAX_OBS_TEST = max(_MAX_OBS, int(os.environ.get("AIFORGE_CHAT_MAX_OBS_TEST", "12000")))
except (TypeError, ValueError):
    _MAX_OBS_TEST = 12000
#: ``mvnd``/``mvnw`` too: the fast Maven loop (_fast_maven) rewrites a plain
#: ``mvn`` to ``/path/mvnd``, and ``\bmvn\b`` matches neither — on a box with
#: the daemon no Maven run counted as a test (no result reuse, no progress).
_TEST_CMD = re.compile(r"\b(pytest|py\.test|unittest|tox|nox|npm (?:run )?test|yarn test|"
                       r"pnpm test|jest|vitest|mocha|mvnd|mvnw|mvn|gradlew|gradle|sbt|go (?:test|build|vet)|"
                       r"cargo (?:test|build|check)|dotnet (?:test|build)|make(?: \w+)?|"
                       r"ctest|tsc|eslint|ruff|mypy|pyright)\b")


_FAIL_HEAD = re.compile(r"^_{3,} .+ _{3,}$")


def compact_test_output(out: str, cap: int) -> str:
    """A test run's output the model needs: every failure heading, every
    ``E`` line (bounded), the short summary, and the tail. Passing noise goes.

    A ``pytest -v`` on a big project is tens of KB a run; shown whole it
    filled the context (86K tokens a call against OpenCode's 69K on the same
    task, 4 condenses in 51 min — every one a full prompt re-read)."""
    if len(out) <= cap:
        return out
    lines = out.splitlines()
    summary_at = next((i for i, ln in enumerate(lines) if "short test summary info" in ln), None)
    summary = lines[summary_at:] if summary_at is not None else []
    heads = [ln for ln in lines if _FAIL_HEAD.match(ln)][:40]
    errs = [ln for ln in lines if ln.startswith(("E ", "E\t"))][:80]
    parts = [f"[test output compacted: {len(out)} chars — failure headings, error lines, "
             "summary and tail; run one test with -x for its full trace]"]
    if heads:
        parts += ["", *heads]
    if errs:
        parts += ["", *errs]
    if summary:
        parts += ["", *summary[:120]]
    body = "\n".join(parts)
    tail = out[-max(1500, min(3000, cap - len(body) - 40)):]
    return (body + "\n…\n" + tail)[-cap:] if len(body) < cap else body[:cap]


def is_test_command(name: str, args) -> bool:
    """A test, build or check run: its whole failure list matters."""
    if name in ("run_tests", "typecheck"):
        return True
    cmd = str((args or {}).get("cmd") or (args or {}).get("command") or "")
    return bool(_TEST_CMD.search(cmd))
# Content-READ tools return a document the model must see IN FULL to work with
# (a long Confluence page, a Jira issue, a file). The generic 6k cap truncated
# them mid-page — the model then reported "API truncation" and gave up. Give
# these a much larger observation budget. Tunable via env.
try:
    _MAX_OBS_READ = max(_MAX_OBS, int(os.environ.get("AIFORGE_CHAT_MAX_OBS_READ",
                                                     "80000")))
except (TypeError, ValueError):
    _MAX_OBS_READ = 80000
_READ_OBS_TOOLS = frozenset({
    "confluence_read", "confluence_spaces", "confluence_page_by_title",
    "confluence_labels", "confluence_comments", "confluence_descendants",
    "jira_read", "jira_worklog", "jira_projects", "jira_remote_links",
    "context_gather", "resolve_repo", "jira_resolve_project",
    "confluence_resolve_space",
    "jira_boards", "jira_sprints", "jira_sprint_issues", "jira_dashboards",
    "jira_dashboard_read", "jira_myself", "file_read", "read_files", "read_lines",
    "gitlab_read", "web_fetch", "web_crawl", "email_read",
    # A CI pipeline's answer is a job log tail. Under the blunt 6k cap the
    # `jobs` array alone pushed it out of the observation — at 14 jobs,
    # measured — so the model read truncated JSON and no failure reason.
    "gitlab_pipeline", "gitlab_pipelines", "gitlab_pipeline_watch",
    # A scan result is a list of findings; cut at 6k it loses the rows.
    "sonar_report", "blackduck_report",
    # A deck's slides as JSON: a 6k cut stops a few slides in.
    "pptx_read",
    # A notebook's cells: the same.
    "notebook_read",
})


# ─── Chat-side commit hygiene: REFUSE blanket git stages ─────────
#
# The chat agent runs in the user's (possibly dirty) repo and writes files via
# BOTH the file tools AND the shell. A blanket ``git add -A`` / ``git add .`` /
# ``git commit -a`` issued by the model would sweep the user's UNRELATED edits
# (and the agent's own artifacts) into a commit. Rather than try to REWRITE the
# command to stage only the agent's files — fragile, the source of repeated
# edge-case bugs — we simply REFUSE the blanket stage (fail-CLOSED) and tell the
# model to stage specific paths. The system prompt already instructs this, and
# the agent loop turns the refusal into an observation so the model re-issues a
# targeted ``git add <paths>`` (which runs normally).


def _workspace_root() -> Path | None:
    from aiforge_core.runtime import request_context
    raw = request_context.get_workspace_dir()
    return Path(os.path.expanduser(raw)).resolve() if raw else None


def _resolve(cwd: str, path: str) -> Path:
    """Resolve ``path`` against the session cwd. When AIFORGE_WORKSPACE_DIR
    is set, reject anything that escapes it; otherwise total freedom."""
    base = Path(cwd).expanduser().resolve()
    p = (base / path).resolve() if not os.path.isabs(path) else Path(path).resolve()
    root = _workspace_root()
    if root is not None and root not in p.parents and p != root:
        raise PermissionError(f"path escapes AIFORGE_WORKSPACE_DIR: {path}")
    return p


# ─────────────────────────── tools ──────────────────────────────────

def _t_file_read(args: dict, cwd: str) -> dict:
    p = _resolve(cwd, args["path"])
    # A directory passed to file_read used to just error ("not a file"), which
    # reads as nonsense when the model is exploring. Return its LISTING instead
    # (same shape as list_dir) so the mistake is still useful navigation.
    if p.is_dir():
        try:
            entries = [(c.name + "/") if c.is_dir() else c.name
                       for c in sorted(p.iterdir())]
        except OSError as exc:
            return {"ok": False, "error": f"cannot list dir {args['path']}: {exc}"}
        return {"ok": True, "is_dir": True, "path": str(p), "entries": entries,
                "note": "this is a DIRECTORY — listing its entries; "
                        "call file_read on a specific file to read contents"}
    if not p.is_file():
        from ._tools._missing import hint as _missing_hint
        return {"ok": False, "error": f"no such file or directory: {args['path']}",
                **_missing_hint(str(args["path"]), cwd)}
    if any(args.get(k) not in (None, "") for k in ("offset", "limit", "start", "end")):
        # a ranged read (OpenCode's read takes offset/limit): only that range,
        # not the whole file or its outline from line 1
        from ._tools._code import _t_read_lines
        return _t_read_lines({**args, "path": str(p)}, cwd)
    if p.suffix.lower() == ".ipynb" and not _wants_full(args):
        # a notebook as its cells, not a wall of escaped JSON
        from ._tools._notebook import read_view
        view = read_view(str(p))
        if view is not None:
            return view
    text = p.read_text(encoding="utf-8", errors="replace")
    shaped = _outline_read(str(p), text, args)
    return shaped if shaped is not None else {"ok": True, "content": text}


def _truthy(v) -> bool:
    return v is True or str(v).strip().lower() in ("1", "true", "yes")


def _wants_full(args: dict) -> bool:
    return _truthy(args.get("full"))


def _outline_read(path: str, text: str, args: dict) -> dict | None:
    """A ``symbol`` read, or a big source file as its outline; ``None`` keeps
    the plain whole-file read.

    A whole large file fills the context, and one cut at a size cap leaves the
    model guessing the rest. The outline lists every class and function with
    its line range; the model then reads the part it needs. ``full: true``
    still returns the whole file."""
    from aiforge_core.runtime.tools import code_outline
    symbol = str(args.get("symbol") or "").strip()
    limit = code_outline.big_file_chars()
    if not symbol and (_wants_full(args) or not limit or len(text) <= limit):
        return None
    symbols = code_outline.outline(path, text)
    if not symbols:
        return None              # no grammar, or nothing to list: the text
    # "\n" only, as tree-sitter and read_lines count: splitlines() also
    # splits on form feeds and U+2028, which shifts every later line.
    lines = code_outline.split_lines(text)
    shown = args.get("path") or path
    if symbol:
        hits = code_outline.find_symbol(symbols, symbol)
        if not hits:
            return {"ok": False, "path": shown, "total_lines": len(lines),
                    "error": f"no symbol named {symbol!r} in {shown}",
                    "outline": code_outline.render(shown, symbols, len(lines))}
        hit = hits[0]
        more = "" if len(hits) == 1 else (
            f"{len(hits)} symbols are named {symbol!r}; showing the first. "
            "Others start at line " + ", ".join(str(h.start) for h in hits[1:]))
        return {"ok": True, "path": shown, "symbol": symbol, "start": hit.start,
                "end": hit.end, "total_lines": len(lines), "note": more,
                "text": "\n".join(lines[hit.start - 1:hit.end])}
    return {"ok": True, "path": shown, "total_lines": len(lines), "chars": len(text),
            "note": (f"{len(lines)} lines, too big to show whole — its outline "
                     "(line ranges) follows. Read what you need: file_read "
                     'with "symbol" (a function or Class.method), or read_lines '
                     'with start/end. "full": true reads the whole file.'),
            "outline": code_outline.render(shown, symbols, len(lines))}


def _requested_paths(args: dict) -> list[str]:
    """``paths`` as a list — it also arrives as a comma/newline string, or under
    the singular ``path`` key."""
    raw = args.get("paths")
    if raw is None:
        raw = args.get("path") or []
    if isinstance(raw, str):
        raw = [s for s in re.split(r"[,\n]+", raw) if s.strip()]
    return [str(p).strip() for p in (raw or []) if str(p).strip()]


def _read_files_cap() -> int:
    try:
        return max(200, int(os.environ.get(
            "AIFORGE_CHAT_READ_FILES_PER_CAP", "6000")))
    except ValueError:
        return 6000


def _one_read_block(path: str, cwd: str, per_cap: int) -> tuple[str, bool]:
    """``(=== path === block, ok)`` for one file, capped so no single file eats
    the observation budget."""
    r = _t_file_read({"path": path}, cwd)
    if not (isinstance(r, dict) and r.get("ok") and not r.get("is_dir")):
        err = r.get("error") if isinstance(r, dict) else "unknown error"
        return f"=== {path} ===\n[read failed: {err}]", False
    if r.get("outline"):
        rows = str(r["outline"])
        if len(rows) > per_cap:
            kept = rows[:per_cap].rsplit("\n", 1)[0]
            rows = kept + (f"\n… {rows.count(chr(10)) - kept.count(chr(10))} more "
                           "outline rows — file_read this file for all of them")
        return (f"=== {path} ===\n[{r.get('total_lines')} lines — outline; read a "
                f"part with file_read symbol or read_lines]\n{rows}"), True
    if isinstance(r.get("cells"), list):     # a notebook, shown as cells
        txt = "[notebook — cells; edit with notebook_edit]\n" + "\n".join(
            f"--- cell {c.get('index')} [{c.get('cell_type')}]"
            + (f" id={c['id']}" if c.get("id") else "") + "\n" + str(c.get("source") or "")
            + (f"\n[outputs] {c['outputs']}" if c.get("outputs") else "")
            for c in r["cells"])
    else:
        txt = str(r.get("content") or "")
    if len(txt) > per_cap:
        txt = (txt[:per_cap] + f"\n…[truncated {len(txt) - per_cap} chars — "
               "use read_lines for the rest]")
    return f"=== {path} ===\n{txt}", True


def _t_read_files(args: dict, cwd: str) -> dict:
    """Read MANY files in ONE call — the batched form of :func:`_t_file_read`.

    Local models on a long ONE-AT-A-TIME read chain lose track of what they've
    read and stall re-reading old files; batching a whole set into a single turn
    sidesteps that entirely. Accepts ``paths`` (a list, or a comma/newline
    string). Returns every file's content concatenated under ``=== path ===``
    headers in one ``content`` field, each file capped so no single file eats the
    observation budget (raise AIFORGE_CHAT_READ_FILES_PER_CAP; default 6000)."""
    paths = _requested_paths(args)
    if not paths:
        return {"ok": False, "error": "missing 'paths' (a list of file paths)"}
    per_cap = _read_files_cap()
    max_files = 60
    dropped = max(0, len(paths) - max_files)
    blocks = [_one_read_block(p, cwd, per_cap) for p in paths[:max_files]]
    ok_n = sum(1 for _, ok in blocks if ok)
    err_n = len(blocks) - ok_n
    note = f"{ok_n} read, {err_n} failed"
    if dropped:
        note += f", {dropped} skipped (>{max_files}-file cap — call again)"
    return {"ok": ok_n > 0, "count": ok_n, "read": ok_n, "failed": err_n,
            "content": "\n\n".join(b for b, _ in blocks), "note": note}


# Code extensions where a syntax check is meaningful (so we never reject a
# legit prose/data file for unbalanced braces). The guard is brace-balance for
# most, compile() for .py.
_SYNTAX_EXTS = (".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".kt", ".kts",
                ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".php",
                ".rb", ".swift", ".scala")


def _syntax_check(path: str, content: str, args: dict) -> str | None:
    """Return an error string if ``content`` is broken code, else None. Only
    runs for known code extensions, skips empty files, and honours force:true."""
    if args.get("force") or not content.strip():
        return None
    if not str(path).lower().endswith(_SYNTAX_EXTS):
        return None
    try:
        from aiforge_core.runtime.syntax_guard import validate_syntax
        ok, err = validate_syntax(path, content)
        return None if ok else err
    except Exception:  # noqa: BLE001 — never let the guard break a write
        return None


_SYNTAX_HINT = ("If this is one step of a change made in several edits, make the "
                "whole change in ONE multi_edit (all its edits apply together, and "
                "only the result is checked), or pass force:true and fix it with "
                "the next edit. Do not rewrite the file through the shell.")


def syntax_refusal(path: str, content: str, bad: str, **extra) -> dict:
    """The refusal of an edit that would leave a code file unparsable: the
    error, the lines around it, and how to go on. A bare "fix it or pass
    force:true" sent a run on a big file (attrs _make.py) to writing it
    through python scripts and `git checkout`, which wiped its own work."""
    import re as _re
    out = {"ok": False, "error": "syntax_invalid", "detail": bad, **extra,
           "hint": _SYNTAX_HINT}
    m = _re.search(r"line (\d+)", str(bad or ""))
    if m:
        lines = content.split("\n")
        at = int(m.group(1))
        lo, hi = max(1, at - 3), min(len(lines), at + 3)
        out["around"] = [f"{k}|{lines[k - 1]}" for k in range(lo, hi + 1)]
    return out


def _t_file_write(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.syntax_guard import attach_oversize
    p = _resolve(cwd, args["path"])
    content = args.get("content", "")
    # before the syntax check: its "pass force:true" must not also wave a
    # rewrite-from-outline through (overwrite has its own key)
    big = _big_overwrite(p, args)
    if big:
        return {"ok": False, "error": "big_file_overwrite", "detail": big}
    bad = _syntax_check(str(p), content, args)
    if bad:
        return {"ok": False, "error": "syntax_invalid", "detail": bad,
                "hint": "fix the syntax, or pass force:true to write anyway"}
    from ._tools._notebook import text_write_refusal
    nb_bad = text_write_refusal(p, content, args)
    if nb_bad:
        return nb_bad
    # Whether this call MADE the file: the cleanup inventory offers to delete
    # only what a result says was created (runtime/cleanup_detect.py).
    existed = p.exists()
    p.parent.mkdir(parents=True, exist_ok=True)
    from aiforge_core.runtime import line_endings
    line_endings.write(p, content)        # an existing file keeps its line endings
    return attach_oversize(
        {"ok": True, "path": str(p), "bytes": len(content),
         **({} if existed else {"created": True})}, str(p), content)


def _big_overwrite(p, args: dict) -> str:
    """Why overwriting ``p`` whole is refused ("" when it is fine).

    A file that ``file_read`` shows as an outline (same test: characters over
    the outline size, and it has symbols) was never seen whole. Rewriting it
    from that outline drops every body the model did not see. file_patch /
    multi_edit change it in place; ``overwrite: true`` (after a ``full: true``
    read) replaces it anyway."""
    if _truthy(args.get("overwrite")):
        return ""
    from aiforge_core.runtime.tools import code_outline
    limit = code_outline.big_file_chars()
    try:
        if not limit or not p.is_file() or p.is_symlink() or p.stat().st_size <= limit:
            return ""
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) <= limit or not code_outline.outline(str(p), text):
        return ""
    return (f"{p.name} is a big source file ({len(text)} chars), shown to you as an "
            "outline, not whole. Overwriting it would drop the code you did not see. "
            "Change it with file_patch or multi_edit; to really replace it, read it "
            "with full:true and call file_write again with overwrite:true.")


def _t_file_patch(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.syntax_guard import attach_oversize
    p = _resolve(cwd, args["path"])
    if not p.is_file():
        return {"ok": False, "error": "not_found"}
    body = p.read_text(encoding="utf-8")
    from aiforge_core.runtime.edit_match import replace_once
    old = args.get("old_text", args.get("old_str"))
    new = args.get("new_text", args.get("new_str"))
    if old is None or new is None:
        return {"ok": False, "error": "file_patch needs old_text and new_text "
                "(old_str / new_str are accepted too)"}
    hit = replace_once(body, old, new, _truthy(args.get("replace_all")))
    if not hit["ok"]:
        return hit
    new_body = hit["body"]
    bad = _syntax_check(str(p), new_body, args)
    if bad:
        return syntax_refusal(str(p), new_body, bad)
    from ._tools._notebook import text_write_refusal
    nb_bad = text_write_refusal(p, new_body, args)
    if nb_bad:
        return nb_bad
    from aiforge_core.runtime import line_endings
    line_endings.write(p, new_body)
    out = {"ok": True, "path": str(p)}
    from ._tools._edit_view import view
    now = view(body, new_body)
    if now:
        out["now_reads"] = now               # no read needed to see the result
    if hit["how"] != "exact":
        out["matched"] = hit["how"]          # what was forgiven, for the model
    return attach_oversize(out, str(p), new_body)


def _t_list_dir(args: dict, cwd: str) -> dict:
    p = _resolve(cwd, args.get("path", "."))
    if not p.is_dir():
        return {"ok": False, "error": f"not a dir: {args.get('path')}"}
    entries = [
        (c.name + "/") if c.is_dir() else c.name
        for c in sorted(p.iterdir())
    ]
    return {"ok": True, "entries": entries}


_BLANKET_GIT_REFUSAL = (
    "Blanket staging (git add -A / git add . / git commit -a) is disabled in "
    "chat to avoid committing unrelated files. Stage ONLY the files you "
    "changed: `git add <path1> <path2>` then `git commit -m \"...\"` then "
    "`git push`.")

_SERVER_START_REFUSAL = (
    "This starts a long-lived server/dev process that won't return, so "
    "run_command would block the whole turn. Use the `serve` tool instead — "
    "serve(cmd=\"…\") starts it in the background and gives you the URL "
    "immediately (stop it later with stop_service). If you must start it "
    "yourself, redirect its output on Linux: `cmd > app.log 2>&1 &` (a "
    "bare `&` child, and on other systems any child, is stopped when the "
    "command returns).")


def _run_refusal(cmd: str, args: dict, base: str, *,
                 background: bool = False) -> dict | None:
    """The pre-flight gates, all fail-CLOSED. None means the command may run.

    - a destructive delete without an explicit confirm;
    - blanket git staging, which in chat would sweep the user's UNRELATED files
      (and the agent's own artifacts) into a commit. We do NOT execute it — the
      soft error makes the agent loop re-issue a targeted `git add <paths>`;
    - a FOREGROUND server-start: it never returns, so run_command would poll it
      forever (no wall clock) and wedge the turn — the chat "network error"
      bug. Redirected to `serve`, which backgrounds it and returns the URL;
    - a literal `cd <missing dir>` / `bash <missing script>`, refused with an
      actionable error instead of the shell's cryptic "No such file or
      directory" (which the model then thrashes on).
    """
    from aiforge_core.runtime.tools import delete_guard
    allow_delete = delete_guard.allow_delete(
        ("AIFORGE_CHAT_ALLOW_DELETE", "AIFORGE_ALLOW_DELETE"))
    if not args.get(delete_guard.VCS_APPROVED_KEY) \
            and delete_guard.removes_vcs_history(cmd, base):
        return {"ok": False, "blocked": "vcs_history",
                "error": delete_guard.vcs_history_refusal(cmd)}
    if args.get("_refuse_outside_delete"):
        return {"ok": False, "blocked": "delete_outside",
                "error": delete_guard.OUTSIDE_REFUSAL.format(
                    paths=", ".join(args["_refuse_outside_delete"]))}
    if not allow_delete and not args.get("confirm_delete") \
            and delete_guard.is_destructive_delete(cmd, base):
        return {"ok": False, "blocked": "delete",
                "error": delete_guard.REFUSAL + " (re-issue with "
                         "confirm_delete=true after the user agrees.)"}
    if _is_blanket_git(cmd):
        return {"ok": False, "blocked": "blanket_git",
                "error": _BLANKET_GIT_REFUSAL}
    if _is_server_start(cmd, base) and not background:
        return {"ok": False, "blocked": "server_start",
                "error": _SERVER_START_REFUSAL}
    missing = _preflight_missing_path(cmd, base)
    if missing:
        return {"ok": False, "blocked": "missing_path", "error": missing}
    return None


def _marked_background(args: dict, cmd: str) -> bool:
    """True when the user or the model marked this command as background.

    ``background: true``, or a command that ends in a trailing ``&`` (not
    ``&&``). That process must keep running after this tool returns."""
    flag = args.get("background")
    if flag in (True, 1, "1", "true", "True", "yes"):
        return True
    s = (cmd or "").rstrip()
    return len(s) >= 2 and s.endswith("&") and not s.endswith("&&") \
        and s[-2] != "&"


def _without_trailing_amp(cmd: str) -> str:
    """Run a trailing ``&`` in the foreground of its own session.

    ``sleep 30 &`` makes the shell exit at once and leaves the child with
    no handle for Stop. Dropping that one ``&`` (not ``&&``) keeps the
    command as the session leader, so Stop still reaches it."""
    s = (cmd or "").rstrip()
    if len(s) >= 2 and s.endswith("&") and not s.endswith("&&") and s[-2] != "&":
        return s[:-1].rstrip()
    return cmd


def _start_background(cmd: str, base: str, deadline: float | None = None,
                      announce: bool | None = None) -> dict:
    """Spawn ``cmd`` and return a handle. Do not kill it on the way out
    (``deadline``: a ``time.monotonic()`` at which it is stopped;
    ``announce=False``: no chat line when it ends)."""
    from aiforge_core.runtime import chat_cancel
    cmd = _without_trailing_amp(cmd)
    from aiforge_core.runtime import cmd_jobs
    existing = cmd_jobs.live_same(cmd, base)
    if existing is not None:
        return {"ok": True, "background": True, "id": existing.key,
                "already_running": True, "pid": existing.proc.pid,
                "note": (f"Already running as {existing.key}. Do not start "
                         f"it again. command_wait(id='{existing.key}') until "
                         f"it finishes; command_kill only to stop it.")}
    spool = Spool()
    try:
        proc = subprocess.Popen(
            cmd, shell=True, cwd=base,
            stdout=spool.out, stderr=spool.err,
            start_new_session=True, env=live_output_env())
    except Exception as exc:  # noqa: BLE001
        spool.close()
        return {"ok": False, "error": str(exc)}
    spool.pgid = proc.pid
    try:
        sid = chat_cancel.active()
    except Exception:  # noqa: BLE001
        sid = None
    from aiforge_core.runtime import cmd_jobs
    job = cmd_jobs.adopt_spooled(proc, spool, cmd, base, explicit=True,
                                 session_id=sid, deadline=deadline,
                                 announce=announce)
    out = dict(getattr(job, "handle", {}) or {})
    out["id"] = job.key
    out["note"] = (out.get("note", "") + f" Check on it any time with "
                   f"command_output(id='{job.key}') or command_wait(id="
                   f"'{job.key}'); command_kill stops it.").strip()
    return out


def _label_job(res: dict, args: dict) -> dict:
    """Name a job in the Processes dock with the command's description."""
    if isinstance(res, dict) and res.get("id") and args.get("description"):
        from aiforge_core.runtime import cmd_jobs
        cmd_jobs.set_label(res["id"], args.get("description"))
    return res


#: ``mvnd`` too: the fast Maven loop runs a model's plain ``mvn`` as mvnd, and
#: without it here that build never got its JDK picked (a Java 24 service then
#: failed every compile with "class file has wrong version 68.0").
_JVM_BUILD = re.compile(r"(?:^|[\s;&|(/])(?:mvnd|mvn|mvnw|gradle|gradlew|javac|java|sbt|lein|kotlinc)\b")
_LEAD_CD = re.compile(r"^(\s*cd\s+\S+\s*&&\s*)")


def _with_jdk(cmd: str, home: str) -> str:
    """``cmd`` run with ``home`` as its JDK: the env goes after a leading
    ``cd X &&`` so it applies to the build, not to the cd."""
    env = f"JAVA_HOME={home} PATH={home}/bin:$PATH "
    m = _LEAD_CD.match(cmd)
    return (m.group(1) + env + cmd[m.end():]) if m else env + cmd


def _jdk_rerun(cmd: str, res: dict, args: dict, cwd: str) -> "dict | None":
    """A JVM build that failed because the JDK on PATH is too old, run once
    more with an installed JDK that fits. Fresh runs on a Java service
    (needs 24, system java 21) spent most of their 130-210 shell commands
    on it: 50-70 failing mvn runs, 20-40 `ls /usr/lib/jvm`, jar/javap
    probes — OpenCode, same model, did the whole job in ~14 calls.
    AIFORGE_CHAT_AUTO_JDK=0 turns it off."""
    if os.environ.get("AIFORGE_CHAT_AUTO_JDK", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    # The exit code alone is not enough: `mvn … 2>&1 | tail -50` exits 0 with
    # the JDK error hidden in its output (a real run then spent ~30 calls on
    # find/ls/cat in target/ wondering why nothing compiled).
    if args.get("_jdk_rerun") or not _JVM_BUILD.search(cmd):
        return None
    try:
        from ._turn._env_guard import _JDK_TOO_OLD, installed_jdks
    except Exception:  # noqa: BLE001
        return None
    text = f"{res.get('stdout') or ''}\n{res.get('stderr') or ''}"
    m = _JDK_TOO_OLD.search(text)
    if not m:
        return None
    raw = int(next(g for g in m.groups() if g))
    need = raw - 44 if raw >= 45 else raw
    fit = [h for v, h in installed_jdks() if v >= need]
    if not fit:
        return None
    home = fit[-1]                               # the oldest one that is new enough
    if f"JAVA_HOME={home}" in cmd:
        return None
    _JDK_FOR[_jdk_key(cwd)] = home               # every later build here starts with it
    again = _t_run_command({**args, "cmd": _with_jdk(cmd, home), "_jdk_rerun": True}, cwd)
    if isinstance(again, dict):
        again["toolchain"] = (
            f"the java on PATH is too old for this project (needs JDK {need}); this result is "
            f"from the same command run with JAVA_HOME={home}. Run build/test commands as: "
            f"{_with_jdk('<command>', home).strip()}")
    return again


#: The JDK that fitted, per repository, for this process.
_JDK_FOR: dict = {}
#: Repositories whose build file was already checked for a Java version.
_JDK_CHECKED: set = set()
_BUILD_JAVA = (
    ("pom.xml", re.compile(r"<(?:java\.version|maven\.compiler\.(?:release|target|source)|release)>"
                           r"\s*(?:1\.)?(\d+)\s*<")),
    ("build.gradle", re.compile(r"JavaLanguageVersion\.of\(\s*(\d+)|(?:source|target)Compatibility"
                                r"\s*=\s*['\"]?(?:JavaVersion\.VERSION_)?(?:1[._])?(\d+)")),
    ("build.gradle.kts", re.compile(r"JavaLanguageVersion\.of\(\s*(\d+)|jvmToolchain\(\s*(\d+)")),
)


def _default_java_major() -> "int | None":
    """The major version of the `java` on PATH (from its home's release file)."""
    import shutil
    from ._turn._env_guard import _jdk_major
    exe = shutil.which("java")
    if not exe:
        return None
    home = os.path.dirname(os.path.dirname(os.path.realpath(exe)))
    return _jdk_major(home)


def _jdk_upfront(cwd: str) -> None:
    """Pick the JDK BEFORE the first JVM build of a repository: when its
    build file asks for a newer Java than the one on PATH and a fitting JDK
    is installed, every build there runs with it from the start —
    foreground or background. The after-failure re-run only covers a build
    that finished in the foreground; on a Java service (pom: Java 24,
    PATH: 21) most Maven runs went to the background, failed with "class
    file has wrong version 68.0", and the model spent 30-60 calls on find,
    javac, jar and unzip — OpenCode gave up testing after 4 commands."""
    key = _jdk_key(cwd)
    if key in _JDK_FOR or key in _JDK_CHECKED:
        return
    _JDK_CHECKED.add(key)
    need = 0
    for name, rx in _BUILD_JAVA:
        try:
            with open(os.path.join(key, name), encoding="utf-8", errors="replace") as fh:
                text = fh.read(400_000)
        except OSError:
            continue
        for m in rx.finditer(text):
            v = int(next(g for g in m.groups() if g))
            need = max(need, v)
    if need < 9:
        return
    have = _default_java_major()
    if have is not None and have >= need:
        return
    from ._turn._env_guard import installed_jdks
    fit = [h for v, h in installed_jdks() if v >= need]
    if fit:
        _JDK_FOR[key] = fit[-1]                  # the oldest one that is new enough


def learn_jdk_from_output(text: str, cwd: str) -> "str | None":
    """A finished build's output (a background job read by command_wait)
    showing the JDK is too old: remember a fitting JDK for the repository and
    return the note for the model, else None."""
    if not text or not cwd or os.environ.get("AIFORGE_CHAT_AUTO_JDK", "1").strip().lower() in (
            "0", "false", "no", "off"):
        return None
    try:
        from ._turn._env_guard import _JDK_TOO_OLD, installed_jdks
        m = _JDK_TOO_OLD.search(text)
        if not m:
            return None
        raw = int(next(g for g in m.groups() if g))
        need = raw - 44 if raw >= 45 else raw
        fit = [h for v, h in installed_jdks() if v >= need]
        if not fit:
            return None
        _JDK_FOR[_jdk_key(cwd)] = fit[-1]
        return (f"this failed because the java on PATH is too old for the project (needs JDK "
                f"{need}). Run the same command again: build/test commands here now run with "
                f"JAVA_HOME={fit[-1]} automatically.")
    except Exception:  # noqa: BLE001
        return None


def _jdk_key(cwd: str) -> str:
    try:
        from aiforge_core.runtime import repo_ident
        return repo_ident.git_toplevel(cwd) or os.path.realpath(cwd or ".")
    except Exception:  # noqa: BLE001
        return os.path.realpath(cwd or ".")


#: The last finished run of each test command, per repository content.
_TEST_RUNS: dict = {}
_TEST_RUN_TTL_S = 1800
_RUN_KEY_PIPE = re.compile(r"\s*(?:2>&1\s*)?(?:\|\s*(?:tail|head|grep|egrep|less|more|cat|tee|sed|awk)\b.*"
                           r"|\|\|\s*true\s*)$")


def _run_key(cmd: str) -> str:
    """A test command without what does not change its result: the leading
    `cd X &&`, env prefixes, `timeout N`, output pipes and `|| true`."""
    c = _RUN_KEY_PIPE.sub("", cmd or "")
    c = _LEAD_CD.sub("", c)
    words = c.split()
    while words and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])
                     or words[0] == "timeout" or re.match(r"^\d+[smh]?$", words[0])):
        words = words[1:]
    return " ".join(words)


_FIRST_SPLIT = re.compile(r"\s*(?:\d?>>?|&>|\|\|?|;|&&)")


def test_identity(cmd: str) -> str:
    """WHICH test a command runs: the command up to its first redirect, pipe,
    `;` or `&&` (after a leading `cd X &&`), without env prefixes or `timeout`.
    For judging progress only — every way of saving or filtering the output
    is the same test. On a real Java service run the model ran one test
    class ~25 times at 4/18 failing as `mvn test … 2>&1 > /tmp/out.txt; grep
    <something new>`, each a "new" command, and was given an extension.
    (Result reuse keys on :func:`_run_key`, where a different grep matters.)"""
    c = _LEAD_CD.sub("", cmd or "")
    c = _FIRST_SPLIT.split(c, maxsplit=1)[0]
    words = c.split()
    while words and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])
                     or words[0] == "timeout" or re.match(r"^\d+[smh]?$", words[0])):
        words = words[1:]
    return " ".join(words)


def _reuse_on() -> bool:
    return os.environ.get("AIFORGE_CHAT_TEST_REUSE", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _test_reuse(cmd: str, cwd: str):
    """``(key, fingerprint, cached result or None)`` for a test command."""
    if not _reuse_on() or not is_test_command("run_command", {"cmd": cmd}):
        return None, None, None
    try:
        import time as _time
        from ._turn._outcomes import content_fingerprint
        root = _jdk_key(cwd)
        fp = content_fingerprint(root)
        if not fp:
            return None, None, None
        key = (root, _run_key(cmd))
        hit = _TEST_RUNS.get(key)
        if hit and hit[0] == fp and _time.time() - hit[2] < _TEST_RUN_TTL_S:
            return key, fp, hit[1]
        return key, fp, None
    except Exception:  # noqa: BLE001
        return None, None, None


#: A trailing `[2>&1] | tail [-n] N`: the tool keeps the last lines itself, and
#: the pipe hides progress until the end and replaces the exit code with tail's.
_TAIL_SUFFIX = re.compile(r"\s*\|\s*tail\s+(?:-n\s*)?-?\d+\s*$")


def _drop_tail_pipe(args: dict) -> "tuple[dict, bool]":
    if os.environ.get("AIFORGE_CHAT_KEEP_TAIL_PIPE", "0").strip().lower() in ("1", "true", "yes", "on"):
        return args, False
    cmd = str(args.get("cmd") or "")
    m = _TAIL_SUFFIX.search(cmd)
    if not m or not cmd[:m.start()].strip():
        return args, False
    head = re.sub(r"\s*2>&1\s*$", "", cmd[:m.start()]).rstrip()   # the tool keeps stderr too
    return {**args, "cmd": head}, True


#: A Maven invocation that compiles (compile/test/verify/package/install, or
#: a plugin goal like surefire:test run after a compile).
_MVN = re.compile(r"(?:^|[;&|(]\s*|\b(?:then|do)\s+)"
                  r"(?:\w+=\S+\s+)*(?:(?:timeout\s+\S+|time|nice|env)\s+)*"
                  r"(mvn|\./mvnw|mvnw)(?=\s)")
_MVN_GOAL = re.compile(r"\b(?:compile|test-compile|test|verify|package|install)\b")
_MVN_FAST_FLAG = "-Dmaven.compiler.useIncrementalCompilation=false"


def _fast_maven(args: dict) -> "tuple[dict, str]":
    """The model's own Maven runs compile only stale files, and use the Maven
    daemon (mvnd) when it is installed. On a real Java service (1,546 sources,
    annotation processors) every `mvn test` recompiled everything: 30 s for
    0.1 s of tests. With the flag 6 s, with mvnd 2 s. Only the model's inner
    loop: the finish check and graders run the command as the model wrote it
    (a full compile), so a stale class can never vouch for the result.
    AIFORGE_CHAT_FAST_MAVEN=0 turns it off; AIFORGE_CHAT_MVND=0 keeps mvn."""
    off = ("0", "false", "no", "off")
    if os.environ.get("AIFORGE_CHAT_FAST_MAVEN", "1").strip().lower() in off:
        return args, ""
    cmd = str(args.get("cmd") or "")
    m = _MVN.search(cmd)
    if not m or not _MVN_GOAL.search(cmd[m.end():]) or "useIncrementalCompilation" in cmd:
        return args, ""
    new = cmd[:m.end()] + f" {_MVN_FAST_FLAG}" + cmd[m.end():]
    used = "only stale files recompiled"
    if m.group(1) == "mvn" and os.environ.get("AIFORGE_CHAT_MVND", "1").strip().lower() not in off:
        import shutil
        mvnd = shutil.which("mvnd") or (os.path.expanduser("~/.local/bin/mvnd")
                                         if os.path.isfile(os.path.expanduser("~/.local/bin/mvnd")) else "")
        if mvnd:
            new = new[:m.start(1)] + mvnd + new[m.end(1):]
            used += ", Maven daemon"
    return {**args, "cmd": new}, used


def _t_run_command(args: dict, cwd: str) -> dict:
    """``| tail -N`` at the end is dropped (see _TAIL_SUFFIX): a real run piped
    every Maven build through it, was told to kill and re-run, and killed the
    same healthy build 15 times without one finishing."""
    args, dropped = _drop_tail_pipe(args)
    args, fast = _fast_maven(args)
    from aiforge_core.runtime import host_access
    mark = host_access.set_approved(bool(args.get(host_access.APPROVED_KEY)))
    try:
        res = _t_run_command_reuse(args, cwd)
    finally:
        host_access.reset_approved(mark)
    if fast and isinstance(res, dict):
        res["note"] = ((str(res.get("note")) + " ") if res.get("note") else "") + (
            f"(fast Maven run: {fast}; the final check builds in full)")
    if dropped and isinstance(res, dict):
        res["note"] = ((str(res.get("note")) + " ") if res.get("note") else "") + (
            "(the trailing `| tail` was dropped: the tool keeps the last lines itself, and "
            "the exit code is now the command's own)")
    _symbol_note(res, str(args.get("cmd") or ""), cwd)
    return res


def _symbol_note(res, cmd: str, cwd: str) -> None:
    """A failed build naming a type it cannot resolve: whether that type exists
    (project or dependency jars) and the closest real names, so the model does
    not grep for an invented API (aiforge_core.runtime.symbol_lookup)."""
    failed = (isinstance(res, dict) and not res.get("running")
              and res.get("code") not in (0, None))
    if failed:
        try:
            text = f"{res.get('stdout') or ''}\n{res.get('stderr') or ''}\n{res.get('output') or ''}"
            from aiforge_core.runtime import symbol_lookup
            line = symbol_lookup.note(text, _jdk_key(cwd), jvm=bool(_JVM_BUILD.search(cmd)))
            if line:
                res["symbols"] = line
        except Exception:  # noqa: BLE001 — a lookup never breaks the command result
            pass
    _remote_note(res, cmd, cwd)


def _remote_note(res, cmd: str, cwd: str) -> None:
    """A command run on another host (ssh/scp/rsync) while the local work is
    not pushed, or the host lacks the branch: say so, with the branch name and
    the commands that get the code there (aiforge_core.runtime.remote_sync)."""
    try:
        if not isinstance(res, dict) or res.get("running"):
            return
        from aiforge_core.runtime import remote_sync
        text = f"{res.get('stdout') or ''}\n{res.get('stderr') or ''}\n{res.get('output') or res.get('new_output') or ''}"
        line = remote_sync.note(cmd, text, cwd)
        if line:
            res["remote"] = line
    except Exception:  # noqa: BLE001
        return


def _t_run_command_reuse(args: dict, cwd: str) -> dict:
    """run_command, plus: a test command re-run on code that has not changed
    since its last finished run gets that run's result back at once. On a
    real Java service job the model re-ran the same Maven tests with no
    edit in between (only the `| tail`/`| grep` changed) — ~35 s each, the
    bulk of a turn whose model calls took 4 minutes in all."""
    cmd0 = args.get("cmd") or ""
    key, fp, cached = _test_reuse(cmd0, cwd)
    if cached is not None:
        import time as _time
        age = int(_time.time() - _TEST_RUNS[key][2])
        return {**cached, "reused": (
            f"the code has not changed since this test command last ran {age}s ago: this "
            "is that run's result. Change the code before running it again.")}
    res = _t_run_command_jdk(args, cwd)
    try:
        if key and isinstance(res, dict) and res.get("code") is not None \
                and not res.get("running") and not res.get("id"):
            import time as _time
            from ._turn._outcomes import content_fingerprint
            if content_fingerprint(key[0]) == fp:          # the run itself changed nothing
                _TEST_RUNS[key] = (fp, dict(res), _time.time())
                while len(_TEST_RUNS) > 100:
                    _TEST_RUNS.pop(next(iter(_TEST_RUNS)))
    except Exception:  # noqa: BLE001
        pass
    return res


def _t_run_command_jdk(args: dict, cwd: str) -> dict:
    cmd = args.get("cmd") or ""
    if _JVM_BUILD.search(cmd) and "JAVA_HOME=" not in cmd and os.environ.get(
            "AIFORGE_CHAT_AUTO_JDK", "1").strip().lower() not in ("0", "false", "no", "off"):
        try:
            _jdk_upfront(cwd)
        except Exception:  # noqa: BLE001
            pass
    home = (_JDK_FOR.get(_jdk_key(cwd)) if _JDK_FOR and _JVM_BUILD.search(cmd)
            and "JAVA_HOME=" not in cmd else None)
    if home and _JVM_BUILD.search(cmd) and "JAVA_HOME=" not in cmd \
            and os.environ.get("AIFORGE_CHAT_AUTO_JDK", "1").strip().lower() not in (
                "0", "false", "no", "off"):
        # The model often keeps typing the bare command; run it with the JDK
        # that already worked here instead of failing first every time.
        args = {**args, "cmd": _with_jdk(cmd, home), "_jdk_rerun": True}
    res = _t_run_command_once(args, cwd)
    try:
        again = _jdk_rerun(args.get("cmd") or "", res, args, cwd) if isinstance(res, dict) else None
    except Exception:  # noqa: BLE001 — a retry must never break the command
        again = None
    return again if again is not None else res


def _t_run_command_once(args: dict, cwd: str) -> dict:
    cmd = args["cmd"]
    root = _workspace_root()
    base = str(root) if root is not None else cwd
    background = _marked_background(args, cmd)
    refusal = _run_refusal(cmd, args, base, background=background)
    if refusal is not None:
        return refusal
    if background:
        return _label_job(_start_background(cmd, base), args)
    # No wall clock by default: a build that keeps printing (npm ci, mvn
    # package) runs until it is done. It is stopped when it goes silent — no
    # output, no CPU — for AIFORGE_CMD_IDLE_S, or at the wall clock the model
    # (``timeout``) or the operator (AIFORGE_CHAT_CMD_TIMEOUT_S) asked for.
    from aiforge_core.runtime.cmd_idle import idle_limit_s, wall_cap_s
    timeout = wall_cap_s(args.get("timeout"), "AIFORGE_CHAT_CMD_TIMEOUT_S")
    idle_s = idle_limit_s()
    spool = None
    try:
        spool = Spool()
        # Its own process group, so the Stop button can kill the whole tree
        # (the shell + its children).
        proc = subprocess.Popen(
            cmd, shell=True, cwd=base,
            stdout=spool.out, stderr=spool.err,
            start_new_session=True, env=live_output_env(),
        )
    except Exception as exc:  # noqa: BLE001
        if spool is not None:
            spool.close()
        return {"ok": False, "error": str(exc)}
    spool.pgid = proc.pid             # start_new_session: its own group
    import time as _time
    from aiforge_core.runtime import proc_logs
    started = _time.monotonic()
    # In the Processes dock from its first second, not only once handed off.
    shown = proc_logs.watch_foreground(proc, spool, cmd, base,
                                       args.get("description") or "")
    handed = False
    try:
        res = _run_to_end(proc, timeout, spool, idle_s, cmd=cmd)
        if not is_test_command("run_command", {"cmd": cmd}):
            # 40K is kept for a test or build run's failure list only; any
            # other command's result (UI event, action log, stored steps)
            # stays at the usual size.
            for key in ("stdout", "stderr"):
                if isinstance(res.get(key), str):
                    res[key] = res[key][-_MAX_OBS:]
        if res.get("_handoff"):
            handed = True
            try:
                out = _hand_off(proc, spool, cmd, base, res["_handoff"],
                                started, timeout, idle_s)
            except BaseException:
                proc_logs.drop_foreground(shown)
                shown = None
                raise
            proc_logs.end_foreground(shown, out.get("id"))
            shown = None
            return _label_job(out, args)
        return res
    finally:
        proc_logs.end_foreground(shown)     # before its output is closed
        if not handed:
            spool.release_children()
            spool.close()


def _hand_off(proc, spool, cmd, base, why, started, timeout, idle_s) -> dict:
    """Still running at the check-in (or it just printed an error / a
    prompt): do not wait it out. It becomes a job this turn owns, and the
    model sees what it has printed so far and decides."""
    from aiforge_core.runtime import chat_cancel, cmd_jobs
    try:
        sid = chat_cancel.active()
    except Exception:  # noqa: BLE001
        sid = None
    job = cmd_jobs.adopt_spooled(
        proc, spool, cmd, base, explicit=False, session_id=sid, idle_s=idle_s,
        deadline=(started + timeout) if timeout else None, started=started)
    return cmd_jobs.look(job, why)


def _run_to_end(proc, timeout: float, spool, idle_s: float = 0.0, cmd: str = "") -> dict:
    from aiforge_core.runtime import chat_cancel
    sid = chat_cancel.active()
    if sid is not None:
        try:
            chat_cancel.track_pgid(sid, os.getpgid(proc.pid))
        except Exception:  # noqa: BLE001
            pass
    from aiforge_core.runtime.cmd_jobs import checkin_s
    stopped = _await_exit(proc, timeout, sid, spool, idle_s, checkin_s(cmd))
    if stopped is not None:
        return stopped
    out, err = _collect_output(proc, spool)
    return {"ok": proc.returncode == 0, "code": proc.returncode,
            "stdout": out[-_MAX_CMD_KEEP:], "stderr": err[-_MAX_CMD_KEEP:]}
