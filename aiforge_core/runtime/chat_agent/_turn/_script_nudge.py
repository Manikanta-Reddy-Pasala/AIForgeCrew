"""Reads one per step while run_script is offered: point at run_script.

Offering the tool was not enough. On the first benchmark run with it offered
the model made 81 reads, one per step, and no script: each of those steps
re-read the whole conversation. Replays of recorded requests
(``scripts/script_adoption_probe.py``): with no note 0 of 6 next calls were
run_script, with a soft note and an example 1 of 6, with this directive note
2 of 6 early in a run (4 of 10 in a second replay). A wording that left the
edit open ("if you already have what you need, make the change") got 0 of 10:
the model took the way out. Both wordings drew a prose reply instead of a
tool call in 4 of 10 replays. On one benchmark run the note came as the model
finished reading; it explained its plan in prose and looped (65 extra calls).

After :data:`EVERY` single reads in a row
(and every ``2 * EVERY`` after that) the observation says so. A run_script
call, an edit or a command starts the count again; plan bookkeeping does
not. Off switch: ``AIFORGE_CHAT_SCRIPT_NUDGE=0``.
"""
from __future__ import annotations

import os

#: Single reads in a row before the first note. 3 also hit short looks that
#: were about to end (a model done reading after 3 files looped in prose);
#: in 158 recorded runs a run of 5+ single reads happened 680 times (3+:
#: 1,221) and still held 44% of the reads that could have been one script.
EVERY = 5

NOTE = (
    "[harness — not the user] {n} single reads in a row, each one a full step "
    "that re-reads this whole conversation. Your next step must be ONE "
    "run_script call that makes all the reads you still need (lib.symbol, "
    "lib.method, lib.callers, lib.tests_for, open(), t.grep) and prints only the "
    "lines that matter. "
    "Do not call grep, read_lines, file_read or find directly in your next step.")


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
