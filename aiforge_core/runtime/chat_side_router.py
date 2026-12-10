"""Is a message typed during a run a NEW, separate task?

A message typed while the agent works goes to that run by default: it is
usually a correction or an addition, and the model working on the task is
the one that can tell. But a request that has nothing to do with the running
work ("also, what does the retry helper in net/ do?" while it fixes a build)
used to be folded into it too: the goals were rewritten around it and the
running task was disturbed and slowed down.

So one short model call reads the message against what the run is doing and
answers SEPARATE or RELATED. Only a clear SEPARATE starts a side task (its own
agent, in parallel, its answer posted back to the chat). RELATED, an unclear
answer, a slow or failed call, a short message — all stay with the run, as
before: a correction sent away is worse than an extra item on the run. With
a single model slot the call is not made at all (it would wait behind the
run, and so would the side task).

``AIFORGE_CHAT_AUTO_SIDE=0`` turns it off (only an explicit cue or the
"side task" action make a side task then).
"""
from __future__ import annotations

import contextvars
import logging
import os
import re
import threading
import time

log = logging.getLogger(__name__)

#: Shorter than this (words) is a correction or a go-ahead, never a new task.
_MIN_WORDS = 5
#: Words that point at the running work: "it", "that file", "instead", "also
#: fix"... a message that leans on the current task is part of it.
_POINTS_AT_RUN = re.compile(
    r"^\s*(?:also|and|but|instead|actually|wait|no\b|don'?t|do not|stop|"
    r"use\b|keep|make sure|remember|please also)"
    r"|\b(?:instead|as well|too|rather than|that one|the same|you(?:'re| are) "
    r"(?:doing|working)|current task|this task|the task)\b",
    re.I)

_SYSTEM = (
    "An AI agent is working on a task. The user typed a new message while it "
    "works. Decide whether the message belongs to the running task or is a "
    "separate, independent request.\n"
    "RELATED — it corrects, narrows, extends, approves, pauses or stops the "
    "running work, asks about it, refers to it (\"it\", \"that\", \"the file\"), "
    "or changes how it should be done. Also RELATED when unsure.\n"
    "SEPARATE — a new request that can be done fully on its own, without "
    "the running agent's work or knowledge, and that the running agent does "
    "not need to know about to finish its task.\n"
    "Answer with one word: SEPARATE or RELATED.")


def enabled() -> bool:
    return os.environ.get("AIFORGE_CHAT_AUTO_SIDE", "1").strip().lower() \
        not in ("0", "false", "no", "off")


def _timeout_s() -> float:
    try:
        return max(1.0, float(os.environ.get("AIFORGE_CHAT_AUTO_SIDE_TIMEOUT_S", "10")))
    except ValueError:
        return 10.0


def running_work(session_id) -> str:
    """What the run is doing: the chat's open goals, else its last request."""
    parts: list = []
    try:
        from aiforge_core.runtime import chat_goals
        data = chat_goals.goals(session_id)
        parts = [str(g.get("text") or g.get("title") or "").strip()
                 for g in data.get("goals") or [] if g.get("status") == "open"]
        parts = [p for p in parts if p]
    except Exception:  # noqa: BLE001
        parts = []
    if not parts:
        try:
            from aiforge_core.runtime import chat_store
            for m in reversed(chat_store.get_messages(session_id) or []):
                if m.get("role") == "user" and str(m.get("content") or "").strip():
                    parts = [str(m["content"]).strip()]
                    break
        except Exception:  # noqa: BLE001
            pass
    return "\n".join(f"- {p[:600]}" for p in parts[:8])


def quick_related(text: str) -> bool:
    """Cheap first look: True when the message obviously belongs to the run
    (too short to be a task of its own, or it leans on the running work)."""
    t = (text or "").strip()
    return len(t.split()) < _MIN_WORDS or bool(_POINTS_AT_RUN.search(t))


def _parallel_ok(role: str) -> bool:
    """The model server can take this call beside the running turn's. With
    one slot it would queue behind the run (up to the timeout, for nothing:
    a side task would wait for the run too), so the message stays with it."""
    try:
        from aiforge_core.llm import slots
        return slots.parallel_ok(role, slots.CHAT_ROLE)
    except Exception:  # noqa: BLE001 — unknown: no model call
        return False


def is_separate(session_id, text: str, role: str = "chat") -> bool:
    """True only when the model clearly says the message is a separate task."""
    if not enabled() or session_id is None or quick_related(text):
        return False
    if not _parallel_ok(role):
        return False
    work = running_work(session_id)
    if not work:
        return False
    ask = (f"RUNNING TASK:\n{work}\n\nNEW MESSAGE FROM THE USER:\n{text.strip()[:2000]}\n\n"
           "One word: SEPARATE or RELATED.")
    box: dict = {}

    def call():
        try:
            from aiforge_core.llm import client, model_wait
            with model_wait.optional():
                box["out"] = client.complete(role, [
                    {"role": "system", "content": _SYSTEM},
                    {"role": "user", "content": ask},
                ], max_tokens=20, temperature=0, timeout_s=int(_timeout_s()))
        except Exception as exc:  # noqa: BLE001 — unsure means: the run reads it
            log.debug("side router call failed: %s", exc)

    worker = threading.Thread(target=contextvars.copy_context().run, args=(call,),
                              daemon=True, name="side-router")
    worker.start()
    until = time.monotonic() + _timeout_s() + 2
    while worker.is_alive() and time.monotonic() < until:
        worker.join(0.2)
    words = re.findall(r"\b(SEPARATE|RELATED)\b", str(box.get("out") or "").upper())
    return bool(words) and words[-1] == "SEPARATE"


__all__ = ["enabled", "is_separate", "quick_related", "running_work"]
