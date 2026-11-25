"""Reads one per step while run_script is offered: point at run_script.

Offering the tool was not enough. On the first benchmark run with it offered
the model made 81 reads, one per step, and no script: each of those steps
re-read the whole conversation. After :data:`EVERY` single reads in a row
(and every ``2 * EVERY`` after that) the observation says so, with a short
example. A run_script call, an edit or a command starts the count again;
plan bookkeeping does not. Off switch: ``AIFORGE_CHAT_SCRIPT_NUDGE=0``.
"""
from __future__ import annotations

import os

#: Single reads in a row before the first note.
EVERY = 3

NOTE = (
    "[harness — not the user] {n} reads in a row, one per step, and every step "
    "re-reads this whole conversation. Do the reads you still need in ONE "
    "run_script call that makes them all and prints only the lines that "
    "matter. For example:\n"
    "run_script(code=\"for p in ['src/a.py', 'src/b.py']:\\n"
    "    print(p, text(t.grep('def total', p))[:600])\\n"
    "print(text(t.read_lines('src/c.py', 40, 120)))\")")


def _on() -> bool:
    return os.environ.get("AIFORGE_CHAT_SCRIPT_NUDGE", "1").strip().lower() not in (
        "0", "false", "no", "off")


def note(st, name: str, args) -> str:
    """The line to add after this step's result, or ""."""
    from .._tools._script import SCRIPT_TOOLS, code_mode_on
    if not _on() or not code_mode_on(native=bool(getattr(st, "native_on", False))):
        return ""
    if name in SCRIPT_TOOLS:
        n = st.single_reads = getattr(st, "single_reads", 0) + 1
        if n == EVERY or (n > EVERY and (n - EVERY) % (2 * EVERY) == 0):
            return NOTE.format(n=n)
        return ""
    if name != "plan_progress":
        st.single_reads = 0
    return ""
