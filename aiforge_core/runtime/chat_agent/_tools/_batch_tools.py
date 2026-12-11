"""``batch_tools``: several read-only tool calls in ONE step.

A local model asked for five lookups usually spends five round trips on them
(1,016 of 1,018 benchmark replies carried one call, native batching or not).
``batch_tools`` takes the list explicitly::

    {"calls": [{"tool": "grep", "args": {"pattern": "def load", "path": "src"}},
               {"tool": "read_files", "args": {"paths": "$1.files"}},
               {"tool": "git_log", "args": {"limit": 5}}]}

It is declarative, not code: a list of calls, run in order (the plain reads
among them start together, see ``_turn/_batch._start_parallel_reads``), with
one kind of dataflow — a string argument ``"$N.key"`` (1-based) is replaced by
that key of call N's result (``$N``, ``$N.a.b``, ``$N.list[0]``; ``files`` =
the distinct file paths of a grep/find result; ``"${N.key}"`` inside a longer
string). Nothing is evaluated.

This handler only checks the list. The chat loop (``_turn/_tool_batch``)
queues the calls, and each one then runs through the SAME path as a call the
model made itself: policy / approval, plan mode, hooks, scope, the repeat and
stuck guards, the action log, cancel and the turn deadline.
"""
from __future__ import annotations

import json
import os
import re

#: Tools a batch may hold: reads only (writes and commands need their result
#: seen before the next decision, and they have their own gates' prompts).
_EXTRA_READS = frozenset({"lsp", "code_search", "notebook_read", "pptx_read",
                          "pptx_templates", "context_gather"})

_WHOLE_REF = re.compile(r"^\$(\d+)((?:\.[A-Za-z_][\w-]*|\[-?\d+\])*)$")
_INNER_REF = re.compile(r"\$\{(\d+)((?:\.[A-Za-z_][\w-]*|\[-?\d+\])*)\}")
_STEP = re.compile(r"\.([A-Za-z_][\w-]*)|\[(-?\d+)\]")


def max_calls() -> int:
    try:
        return max(1, int(os.environ.get("AIFORGE_BATCH_TOOLS_MAX", "10")))
    except (TypeError, ValueError):
        return 10


def max_chars() -> int:
    """Most result characters one batch hands back before the rest is dropped."""
    try:
        return max(2000, int(os.environ.get("AIFORGE_BATCH_TOOLS_MAX_CHARS", "60000")))
    except (TypeError, ValueError):
        return 60000


def allowed(name: str, args: dict) -> bool:
    from .._native import BATCHABLE_READS, _readonly_command
    if name == "batch_tools":
        return False
    if name in BATCHABLE_READS or name in _EXTRA_READS:
        return True
    if name != "run_command" or not isinstance(args, dict):
        return False
    # every spelling the call carries must be read-only, not just the first
    cmds = [args[k] for k in ("cmd", "command") if args.get(k) not in (None, "")]
    return bool(cmds) and all(_readonly_command(c) for c in cmds)


def _call_of(item) -> "tuple[str, object]":
    if not isinstance(item, dict):
        return "", None
    name = item.get("tool") or item.get("name") or item.get("function") or ""
    args = item.get("args", item.get("arguments", item.get("input", {})))
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            return str(name), None
    if args is None:
        args = {}
    return str(name), args


def refs_in(value) -> "list[int]":
    """Call numbers (1-based) a value refers to."""
    out: list[int] = []
    if isinstance(value, str):
        m = _WHOLE_REF.match(value)
        if m:
            out.append(int(m.group(1)))
        out += [int(x.group(1)) for x in _INNER_REF.finditer(value)]
    elif isinstance(value, dict):
        for v in value.values():
            out += refs_in(v)
    elif isinstance(value, list):
        for v in value:
            out += refs_in(v)
    return out


def has_refs(args) -> bool:
    return bool(refs_in(args))


def plan(args: dict) -> "tuple[list[dict], str]":
    """``(calls, "")`` — each ``{"tool", "args"}`` — or ``([], why not)``."""
    from .._registry import TOOLS
    from ._aliases import resolve
    raw = args.get("calls")
    if raw is None:
        raw = args.get("tools", args.get("steps"))
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return [], "calls must be a JSON list of {\"tool\", \"args\"}"
    if not isinstance(raw, list) or not raw:
        return [], 'missing "calls": a list of {"tool": name, "args": {...}}'
    cap = max_calls()
    if len(raw) > cap:
        return [], (f"{len(raw)} calls; at most {cap} per batch "
                    "(AIFORGE_BATCH_TOOLS_MAX) — split it")
    calls: list[dict] = []
    for i, item in enumerate(raw, 1):
        name, cargs = _call_of(item)
        if not name:
            return [], f"call {i} has no tool name"
        if not isinstance(cargs, dict):
            return [], f"call {i} ({name}): args must be a JSON object"
        name, cargs = resolve(name, cargs, TOOLS)
        if name not in TOOLS:
            return [], f"call {i}: unknown tool {name!r}"
        if not allowed(name, cargs):
            return [], (f"call {i}: {name} cannot run in a batch — only read-only "
                        "lookups can (file_read, read_files, read_lines, grep, find, "
                        "list_dir, git_status/diff/log/blame, codegraph_*, jira/"
                        "confluence/gitlab reads, a read-only run_command such as "
                        "`ls` or `git log`). Call it on its own.")
        for r in refs_in(cargs):
            if not 1 <= r < i:
                return [], (f"call {i}: ${r} must name an EARLIER call "
                            f"(1..{i - 1}; calls are numbered from 1)")
        calls.append({"tool": name, "args": cargs})
    return calls, ""


def _t_batch_tools(args: dict, cwd: str) -> dict:
    """Check the batch; the chat loop runs the calls (see module docstring)."""
    if isinstance(args, dict) and args.get("_ref_error"):
        # a queued call whose $N reference could not be filled (_turn/_tool_batch)
        return {"ok": False, "error": f"batch reference failed: {args['_ref_error']}"}
    if isinstance(args, dict) and args.get("_refused"):
        # a queued call that failed the read-only check after $N substitution
        return {"ok": False, "error": f"batch call refused: {args['_refused']}"}
    calls, err = plan(args if isinstance(args, dict) else {})
    if err:
        return {"ok": False, "error": err,
                "hint": ('{"calls": [{"tool": "grep", "args": {"pattern": "x"}}, '
                         '{"tool": "read_files", "args": {"paths": "$1.files"}}]}')}
    return {"ok": True, "queued": len(calls), "calls": calls,
            "note": (f"{len(calls)} calls queued; each result follows as its own "
                     "observation, in order, before your next step. A call a gate "
                     "refuses stops the rest.")}


# ─────────────────────────── dataflow ──────────────────────────────────────

class RefError(ValueError):
    pass


def _files_of(value) -> list:
    """Distinct file paths in a grep/find style result."""
    seq = value
    if isinstance(value, dict):
        for k in ("matches", "files", "paths", "results", "entries", "hits"):
            if isinstance(value.get(k), list):
                seq = value[k]
                break
        else:
            if isinstance(value.get("content"), str):
                seq = value["content"].splitlines()
            else:
                seq = []
    out: list = []
    for it in seq if isinstance(seq, list) else []:
        p = ""
        if isinstance(it, dict):
            p = str(it.get("path") or it.get("file") or "")
        elif isinstance(it, str):
            p = re.split(r":\d+[:\-]", it, maxsplit=1)[0].strip()
            p = p.split(":", 1)[0] if not p.startswith("/") and ":" in p else p
        if p and p not in out:
            out.append(p)
    return out


def _walk(result, path: str, n: int):
    cur = result
    for key, idx in _STEP.findall(path or ""):
        if key:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            elif key == "files":
                cur = _files_of(cur)
            else:
                have = ", ".join(sorted(cur)[:15]) if isinstance(cur, dict) else type(cur).__name__
                raise RefError(f"${n}{path}: no key {key!r} (it has: {have})")
        else:
            i = int(idx)
            if not isinstance(cur, list) or not -len(cur) <= i < len(cur):
                raise RefError(f"${n}{path}: index [{i}] is out of range")
            cur = cur[i]
    return cur


def _lookup(results: dict, n: int, path: str):
    if n not in results:
        raise RefError(f"${n}: call {n} has no result (it did not run)")
    return _walk(results[n], path, n)


def substitute(value, results: dict):
    """``value`` with every ``$N…`` reference replaced from ``results``
    (call number → result dict). Raises :class:`RefError`."""
    if isinstance(value, str):
        m = _WHOLE_REF.match(value)
        if m:
            return _lookup(results, int(m.group(1)), m.group(2))

        def one(mm):
            got = _lookup(results, int(mm.group(1)), mm.group(2))
            return got if isinstance(got, str) else json.dumps(got, default=str)
        return _INNER_REF.sub(one, value)
    if isinstance(value, dict):
        return {k: substitute(v, results) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, results) for v in value]
    return value


__all__ = ["RefError", "allowed", "has_refs", "max_calls", "max_chars", "plan",
           "refs_in", "substitute", "_t_batch_tools"]
