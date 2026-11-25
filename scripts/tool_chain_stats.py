#!/usr/bin/env python3
"""How many chat tool calls a read-only script tool could fold together.

Reads chat traces (``<cfg>/chat_traces/session_*.jsonl``) of finished runs and
reports, per run and in total:

* ``llm`` model requests and ``tools`` tool calls (from ``result.json`` when the
  run directory has one, else tools only);
* each tool call's kind: ``read`` (a call the loop may batch, or a read-only
  shell command), ``write`` (a file edit), ``cmd`` (any other command),
  ``book`` (plan bookkeeping) or ``other``;
* ``shell_read``: a read-only shell line (``cd D && grep x f | head``) that the
  loop does not batch today; it counts as a read below;
* ``script``: a run_script call; ``script_calls`` counts the reads inside;
* read runs: reads in a row with no write, command or other call between
  them. A run of k reads is at most k model calls today and could be one
  script call, so ``foldable`` = sum of (k - 1);
* dependent reads: reads whose arguments name something (a path, a symbol)
  that first appeared in an earlier tool result of the same turn. Those are
  the calls the existing batching cannot join, because the model had to see
  the earlier result before it could ask;
* read result chars: what the reads put into the model's context.

Usage::

    python scripts/tool_chain_stats.py RUN_DIR [RUN_DIR ...] [--json OUT]

A RUN_DIR is a bench run (``RUN_DIR/cfg/chat_traces``) or a config dir
(``RUN_DIR/chat_traces``). Only reads files; never changes them.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shlex
import sys

try:  # the loop's own lists, so the report matches what the loop batches
    from aiforge_core.runtime.chat_agent._native import (
        _BATCHABLE,
        ORDERED_FILE_CALLS,
        _readonly_command,
    )
except Exception:  # noqa: BLE001 — still usable outside the repo

    _BATCHABLE = frozenset({
        "file_read", "read_files", "read_lines", "list_dir", "find", "grep",
        "git_status", "git_diff", "git_log", "git_blame", "memory_lookup",
        "skill_search", "plan_progress"})
    ORDERED_FILE_CALLS = frozenset({"file_write", "file_create", "file_patch"})

    def _readonly_command(cmd) -> bool:
        return False

#: Programs that only read in every form a pipeline stage uses them in
#: (``sed -i``, ``sort -o``, ``find -delete`` and the like are refused by flag).
PIPE_READERS = frozenset({
    "cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "wc", "sort", "uniq",
    "cut", "tr", "nl", "ls", "find", "awk", "sed", "javap", "jar", "unzip",
    "file", "stat", "du", "diff", "cmp", "echo", "pwd", "which", "tree", "xargs",
    "basename", "dirname", "readlink", "realpath", "column", "jq", "git",
    "true", "test", "printf", "strings", "od", "hexdump", "md5sum", "sha256sum",
})
_STAGE_SPLIT = re.compile(r"\s*(?:\|\||&&|\||;)\s*")
_HARMLESS_REDIRECT = re.compile(r"\s*\d?>&\d(?=\s|$)|\s*\d?>\s*/dev/null(?=\s|$)")
#: Flags that make a reading program write (or never end), per program.
_WRITE_FLAGS = {
    "tail": re.compile(r"^(-[a-zA-Z0-9]*[fF]|--follow|--retry)"),
    "sed": re.compile(r"^(-i|--in-place|-[a-zA-Z]*i)"),
    "sort": re.compile(r"^(-o|--output)"),
    "tree": re.compile(r"^-o$"),
    "find": re.compile(r"^-(exec|execdir|delete|ok|okdir|fprint|fprint0|fprintf|fls)$"),
}
_AWK_WRITES = re.compile(r"\bprintf?\b[^;}]*>|\bsystem\s*\(|\|\s*getline|\bclose\s*\(")
#: sed commands that write a file (w, W) or run one (e).
_SED_WRITES = re.compile(r"(?:^|[;{}/$\d])\s*[wWe](?:\s|$)")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_TIMEOUT_ARG = re.compile(r"^-|^\d+(\.\d+)?[smhd]?$")


def _git_reads(argv: list[str]) -> bool:
    return _readonly_command(shlex.join(argv))


def readonly_pipeline(cmd) -> bool:
    """True for a shell line that looks like a read: ``cd DIR && grep -n x f |
    head``, ``git diff --stat 2>&1``, ``jar tf a.jar | grep Foo``. A counting
    heuristic for this report only: it is NOT a safety check (it accepts lines
    such as ``xargs`` or ``VAR=`` forms that can write), so nothing may run a
    command because this returned True."""
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    text = _HARMLESS_REDIRECT.sub(" ", cmd)
    if any(ch in text for ch in "<>`") or "$(" in text or "\n" in text:
        return False
    for stage in _STAGE_SPLIT.split(text.strip()):
        if not stage:
            continue
        try:
            argv = shlex.split(stage)
        except ValueError:
            return False
        while argv and _ASSIGN.match(argv[0]):
            argv = argv[1:]                       # VAR=value prefix
        if argv and argv[0] == "timeout":
            argv = argv[1:]
            while argv and _TIMEOUT_ARG.match(argv[0]):
                argv = argv[1:]
        if not argv:
            continue
        prog = argv[0].rsplit("/", 1)[-1]
        if prog == "cd":
            continue
        if prog not in PIPE_READERS:
            return False
        flags = _WRITE_FLAGS.get(prog)
        if flags and any(flags.match(a) for a in argv[1:]):
            return False
        if prog == "git" and not _git_reads(argv):
            return False
        if prog == "sed" and any(_SED_WRITES.search(a) for a in argv[1:]
                                 if not a.startswith("-")):
            return False
        if prog == "awk" and _AWK_WRITES.search(stage):
            return False
        if prog == "jar" and not (len(argv) > 1 and argv[1].startswith("t")):
            return False
        if prog == "unzip" and "-l" not in argv and "-p" not in argv:
            return False
        if prog == "xargs":
            rest = [a for a in argv[1:] if not a.startswith("-")]
            if not rest or rest[0] not in PIPE_READERS or rest[0] in ("xargs", "find"):
                return False
            flags = _WRITE_FLAGS.get(rest[0])
            if flags and any(flags.match(a) for a in rest[1:]):
                return False
    return True


#: Calls that edit files (the batched ones plus the other editing tools).
WRITE_CALLS = ORDERED_FILE_CALLS | {
    "file_edit", "edit_file", "apply_patch", "file_append", "file_delete",
    "file_replace", "multi_edit"}
BOOKKEEPING = {"plan_progress", "task_board", "todo"}

#: A name a call could have taken from an earlier result: a path or an
#: identifier of 4+ characters.
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_./-]{3,}")
#: Words too common to count as "came from that result".
_COMMON = {
    "true", "false", "none", "null", "self", "path", "paths", "file", "files",
    "line", "lines", "test", "tests", "src", "main", "start", "end", "pattern",
    "query", "name", "args", "content", "with", "from", "this", "that", "return",
}


def kind_of(name: str, args) -> str:
    """read / shell_read / script / write / cmd / book / other for one tool
    call. ``shell_read`` is a read-only shell line the loop does not batch;
    ``script`` is a run_script call (its reads are counted in script_calls)."""
    if name == "run_script":
        return "script"
    if name in BOOKKEEPING:
        return "book"
    if name in WRITE_CALLS:
        return "write"
    if name == "run_command":
        cmd = (args.get("cmd") or args.get("command")) if isinstance(args, dict) else None
        if _readonly_command(cmd):
            return "read"
        return "shell_read" if readonly_pipeline(cmd) else "cmd"
    if name in _BATCHABLE:
        return "read"
    return "other"


def _tokens(val) -> set[str]:
    text = val if isinstance(val, str) else json.dumps(val, default=str)
    out = set()
    for t in _TOKEN.findall(text or ""):
        t = t.strip("./-")
        if len(t) >= 4 and t.lower() not in _COMMON:
            out.add(t)
            if "/" in t:  # a path also names its file
                out.add(t.rsplit("/", 1)[-1])
    return out


def _result_text(res) -> str:
    if isinstance(res, dict):
        for key in ("content", "output", "stdout", "matches", "text"):
            if res.get(key):
                return res[key] if isinstance(res[key], str) else json.dumps(
                    res[key], default=str)
    return json.dumps(res, default=str) if res is not None else ""


def turn_stats(turn: dict) -> dict:
    """Counts for one traced turn."""
    known = _tokens(turn.get("prompt") or "")  # what the model was told
    seen_in_results: set[str] = set()
    kinds = {"read": 0, "shell_read": 0, "script": 0, "write": 0, "cmd": 0,
             "book": 0, "other": 0}
    script_calls = 0
    runs: list[int] = []
    cur = 0
    dependent = 0
    read_chars = 0
    for step in turn.get("actions") or []:
        if not isinstance(step, dict) or step.get("type") != "tool":
            continue
        name = step.get("name") or "?"
        args = step.get("args")
        kind = kind_of(name, args)
        kinds[kind] += 1
        arg_tokens = _tokens(args)
        if kind == "script" and isinstance(step.get("result"), dict):
            script_calls += int(step["result"].get("n_calls") or 0)
        if kind in ("read", "shell_read", "script"):
            cur += 1
            new = arg_tokens - known
            if new & seen_in_results:
                dependent += 1
            read_chars += len(_result_text(step.get("result")))
        elif kind != "book":
            if cur:
                runs.append(cur)
            cur = 0
        known |= arg_tokens
        seen_in_results |= _tokens(_result_text(step.get("result"))[:20000])
    if cur:
        runs.append(cur)
    return {
        "tools": sum(kinds.values()),
        **kinds,
        "read_runs": len(runs),
        "longest_run": max(runs) if runs else 0,
        "foldable": sum(k - 1 for k in runs),
        "dependent_reads": dependent,
        "read_chars": read_chars,
        "script_calls": script_calls,
    }


def _trace_files(run_dir: str) -> list[str]:
    for sub in ("cfg/chat_traces", "chat_traces"):
        files = sorted(glob.glob(os.path.join(run_dir, sub, "session_*.jsonl")))
        if files:
            return files
    return []


def run_stats(run_dir: str) -> dict | None:
    files = _trace_files(run_dir)
    if not files:
        return None
    total: dict = {}
    for f in files:
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                try:
                    turn = json.loads(line)
                except ValueError:
                    continue
                for k, v in turn_stats(turn).items():
                    if k == "longest_run":
                        total[k] = max(total.get(k, 0), v)
                    else:
                        total[k] = total.get(k, 0) + v
    total["run"] = os.path.basename(os.path.normpath(run_dir))
    res = os.path.join(run_dir, "result.json")
    if os.path.isfile(res):
        try:
            with open(res, encoding="utf-8") as fh:
                r = json.load(fh)
            total["llm"] = sum((d.get("llm_requests") or 0) for d in r.get("detail") or []
                               if isinstance(d, dict))
            total["tokens_in"] = (r.get("usage") or {}).get("tokens_in") or 0
        except (OSError, ValueError):
            pass
    grade = os.path.join(run_dir, "grade.txt")
    if os.path.isfile(grade):
        with open(grade, encoding="utf-8") as fh:
            m = re.search(r"total=(\d+)\s+passed=(\d+)", fh.read())
        if m:
            total["grade"] = f"{m.group(2)}/{m.group(1)}"
    return total


_COLS = ("tools", "llm", "read", "shell_read", "script", "script_calls",
         "write", "cmd", "book", "other", "read_runs",
         "longest_run", "foldable", "dependent_reads", "read_chars")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--json", help="also write every row to this file")
    a = ap.parse_args(argv)
    rows = [r for r in (run_stats(d) for d in a.runs) if r]
    if not rows:
        print("no chat traces found", file=sys.stderr)
        return 1
    print("run\tgrade\t" + "\t".join(_COLS))
    for r in rows:
        print(f"{r['run']}\t{r.get('grade', '')}\t"
              + "\t".join(str(r.get(c, "")) for c in _COLS))
    tot = {c: sum(r.get(c, 0) or 0 for r in rows) for c in _COLS if c != "longest_run"}
    print(f"TOTAL ({len(rows)} runs)\t\t" + "\t".join(
        str(tot.get(c, "")) for c in _COLS))
    if tot["tools"]:
        reads = tot["read"] + tot["shell_read"]
        print(f"reads {reads / tot['tools']:.0%} of calls (batchable today "
              f"{tot['read'] / tot['tools']:.0%}, read-only shell "
              f"{tot['shell_read'] / tot['tools']:.0%}); foldable "
              f"{tot['foldable'] / tot['tools']:.0%} of calls; dependent reads "
              f"{tot['dependent_reads'] / max(1, reads):.0%} of reads")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
