"""``explore``: answer a question about the code in a separate, small context.

A turn's cost on a local model is mostly prompt re-reads: every step sends
the whole conversation again, and reading code fills that conversation. On
the benchmark the main agent spent 4-9M input tokens on a single job, most
of it re-reading files it had read many steps before. Claude Code keeps its
main context small by handing searches to an Explore subagent that reads in
its own context and returns only what it found.

``explore(question, path?)`` does the same with AIForge's nested agent
(``spawn_task``'s machinery, read-only plan mode): the child reads (with
run_script and lib when code mode is on), and the parent gets back a short
answer with exact file:line references and the excerpts that matter.

Off unless ``AIFORGE_CHAT_EXPLORE`` is ``on``; ``AIFORGE_CHAT_EXPLORE_STEPS``
(default 16) and ``AIFORGE_CHAT_EXPLORE_CHARS`` (default 6000) bound it.
"""
from __future__ import annotations

import os

BRIEF = (
    "You are an EXPLORE helper for another agent. Answer ONLY the question "
    "below by reading the code: find where things are defined and used, read "
    "the relevant bodies, follow the calls that matter. Do not edit anything "
    "and do not run builds or tests. Read several things per step when you "
    "can (run_script with lib.symbol / lib.method / lib.callers / "
    "lib.tests_for, or read_files). When you know the answer, FINAL with:\n"
    "1. the answer in a few sentences;\n"
    "2. the exact places: path:line for each relevant definition and use;\n"
    "3. the code excerpts that matter (only the lines needed, at most ~60 "
    "lines in all), each with its path and line numbers;\n"
    "4. anything you could not find or are unsure of.\n"
    "Be exact and brief: the other agent will act on this without reading "
    "the files again.\n\nQuestion: ")


def explore_on() -> bool:
    return os.environ.get("AIFORGE_CHAT_EXPLORE", "off").strip().lower() in (
        "1", "true", "yes", "on")


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(int(os.environ.get(name, str(default))), hi))
    except ValueError:
        return default


def _t_explore(args: dict, cwd: str) -> dict:
    if not explore_on():
        return {"ok": False, "error": "explore is turned off (AIFORGE_CHAT_EXPLORE): "
                "read with the read tools directly"}
    question = str((args or {}).get("question") or (args or {}).get("task") or "").strip()
    if len(question) < 8:
        return {"ok": False, "error": "explore needs a question (what to find out, "
                "with the names and paths you know)"}
    path = str((args or {}).get("path") or "").strip()
    if path:
        question += f"\n(Start in: {path})"
    from ._spawn import _SPAWN_DEPTH, nested_slot, run_child
    token = nested_slot()
    if token is None:
        return {"ok": False, "error": "already inside a helper agent: read it yourself"}
    steps = _int_env("AIFORGE_CHAT_EXPLORE_STEPS", 16, 4, 40)
    cap = _int_env("AIFORGE_CHAT_EXPLORE_CHARS", 6000, 1000, 20000)
    try:
        answer, error = run_child(BRIEF + question, "plan", cwd, steps)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"explore failed ({exc}): read it yourself"}
    finally:
        _SPAWN_DEPTH.reset(token)
    if not answer:
        return {"ok": False, "error": (error or "the helper found no answer")[:500]
                + " — read it yourself"}
    if len(answer) > cap:
        answer = answer[:cap] + "\n…[cut: ask a narrower question for more]"
    return {"ok": True, "answer": answer, "max_steps": steps}
