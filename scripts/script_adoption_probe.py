#!/usr/bin/env python3
"""Does the model reach for run_script? Replay recorded chat requests.

Takes full chat requests recorded by a proxy (one JSON body per line, the
``/chat/completions`` requests that carry ``tools``), keeps those where
run_script is offered and the model has just made ``--min-reads`` single
read calls in a row, and asks the model again ``--samples`` times per
variant:

* ``as-is``: the recorded request;
* ``nudge``: the same, with the loop's run_script note
  (``chat_agent/_turn/_script_nudge.NOTE``) added as the last message.

It reports how often the model's next call is run_script, so prompt or note
wording can be compared in minutes instead of whole benchmark runs. The
requests go to ``--base-url`` exactly as recorded (same model and settings).

Usage::

    python scripts/script_adoption_probe.py FULL.ndjson --base-url http://127.0.0.1:1240/v1 \\
        [--samples 3] [--max-requests 8] [--min-reads 2]
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
import urllib.request

try:
    from aiforge_core.runtime.chat_agent._tools._script import SCRIPT_TOOLS
    from aiforge_core.runtime.chat_agent._turn._script_nudge import NOTE
except Exception:  # noqa: BLE001 — usable outside the repo with defaults
    SCRIPT_TOOLS = {"file_read": (), "read_files": (), "read_lines": (), "list_dir": (),
                    "find": (), "grep": (), "git_log": (), "git_diff": ()}
    NOTE = ("[harness — not the user] {n} reads in a row, one per step. Do the "
            "reads you still need in ONE run_script call.")


def _tool_names(body: dict) -> set[str]:
    return {(t.get("function") or {}).get("name") for t in body.get("tools") or []}


def trailing_reads(messages: list[dict]) -> int:
    """Single read calls the model made in a row at the end of the history."""
    n = 0
    for m in reversed(messages):
        if m.get("role") == "tool":
            continue
        if m.get("role") == "assistant":
            calls = m.get("tool_calls") or []
            names = [(c.get("function") or {}).get("name") for c in calls]
            if len(names) == 1 and names[0] in SCRIPT_TOOLS:
                n += 1
                continue
            break
        if m.get("role") == "user" and str(m.get("content") or "").lstrip().startswith(
                ("OBSERVATION", "[")):
            continue                    # a result or a harness note, not the user
        break
    return n


def candidates(path: str, min_reads: int, limit: int) -> list[tuple[dict, int]]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                body = json.loads(line)
            except ValueError:
                continue
            if "run_script" not in _tool_names(body):
                continue
            n = trailing_reads(body.get("messages") or [])
            if n >= min_reads:
                out.append((body, n))
    if len(out) > limit:                       # spread over the run
        step = len(out) / limit
        out = [out[int(i * step)] for i in range(limit)]
    return out


SHOW_TEXT = False


def first_call(base_url: str, body: dict, timeout: int) -> str:
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps({**body, "stream": False}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        msg = json.load(resp)["choices"][0]["message"]
    calls = msg.get("tool_calls") or []
    if not calls and SHOW_TEXT:
        print("  TEXT:", (msg.get("content") or "")[:600].replace("\n", " | "), flush=True)
    return ((calls[0].get("function") or {}).get("name") or "?") if calls else "(text)"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("requests")
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--max-requests", type=int, default=8)
    ap.add_argument("--min-reads", type=int, default=2)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--note", action="append", default=[],
                    help="extra note variant (a file path or text; {n} = reads); repeatable")
    ap.add_argument("--no-as-is", action="store_true", help="skip the recorded request")
    ap.add_argument("--narrow", action="store_true",
                    help="also try each note with the single read tools taken out of "
                         "the tool list for that step")
    ap.add_argument("--max-tokens", type=int, default=0,
                    help="set max_tokens on every request (recorded ones may have none, "
                         "and a server default such as mlx_lm's 512 cuts scripts off)")
    ap.add_argument("--show-text", action="store_true",
                    help="print the start of each reply that has no tool call")
    a = ap.parse_args(argv)
    global SHOW_TEXT
    SHOW_TEXT = a.show_text
    picked = candidates(a.requests, a.min_reads, a.max_requests)
    if a.max_tokens:
        picked = [({**b, "max_tokens": a.max_tokens}, n) for b, n in picked]
    if not picked:
        print("no recorded request offers run_script after enough single reads",
              file=sys.stderr)
        return 1
    import os
    notes = {"nudge": NOTE}
    for k, v in enumerate(a.note, 1):
        if os.path.isfile(v):
            with open(v, encoding="utf-8") as fh:
                v = fh.read()
        notes[f"note{k}"] = v
    names = ([] if a.no_as_is else ["as-is"]) + list(notes)
    if a.narrow:
        names += [k + "+narrow" for k in notes]
    totals = {name: collections.Counter() for name in names}
    for i, (body, n) in enumerate(picked):
        variants = {"as-is": body} if not a.no_as_is else {}
        for key, text in notes.items():
            msgs = [*body["messages"], {"role": "user", "content": text.replace("{n}", str(n))}]
            variants[key] = {**body, "messages": msgs}
            if a.narrow:
                tools = [t for t in body.get("tools") or []
                         if (t.get("function") or {}).get("name") not in SCRIPT_TOOLS]
                variants[key + "+narrow"] = {**body, "messages": msgs, "tools": tools}
        for name, req in variants.items():
            for _ in range(a.samples):
                try:
                    got = first_call(a.base_url, req, a.timeout)
                except Exception as exc:  # noqa: BLE001
                    got = f"error:{type(exc).__name__}"
                totals[name][got] += 1
                print(f"request {i} ({n} reads) {name}: {got}", flush=True)
    for name, c in totals.items():
        total = sum(c.values())
        print(f"{name}: run_script {c['run_script']}/{total}  {dict(c.most_common(5))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
