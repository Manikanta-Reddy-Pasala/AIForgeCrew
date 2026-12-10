"""Messages typed while a run was ending: they start the next turn.

A message sent while the agent works is folded into its next step. One sent
while the run was already ending — the final answer being written, the
done check, the save — reached no step: the turn only said "send it again",
and to the user the agent simply ignored it.

Now such a message is kept and, once the run has finished, starts a new turn
of the same chat with that text, the way a typed message would (same mode,
the chat's Keep going setting). If a new run is already going by then (the
user typed again, or a wake turn won the start), the message is folded into
that run instead.

``AIFORGE_CHAT_LATE_AUTOSEND=0`` turns it off (the old "send it again").
"""
from __future__ import annotations

import logging
import os
import threading
import time

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_KEPT: dict = {}
_starter = None
#: How long to keep trying to hand the message to a run that is starting.
_HANDOFF_S = 60.0


def enabled() -> bool:
    return os.environ.get("AIFORGE_CHAT_LATE_AUTOSEND", "1").strip().lower() \
        not in ("0", "false", "no", "off")


def set_starter(fn) -> None:
    """``fn(session_id, text, mode)`` starts a turn as if the user typed it."""
    global _starter
    _starter = fn
    try:
        from aiforge_core.runtime import chat_runs
        chat_runs.on_finish(_on_finish)
    except Exception:  # noqa: BLE001
        log.debug("late steers: finish hook not registered", exc_info=True)


def keep(session_id, texts: list) -> bool:
    """Keep the unread messages of a run that is ending. True when they will
    start the next turn (the caller tells the user so)."""
    texts = [str(t).strip() for t in texts or [] if str(t or "").strip()]
    if session_id is None or not texts or not enabled() or _starter is None:
        return False
    with _LOCK:
        _KEPT.setdefault(int(session_id), []).extend(texts)
    return True


def _mode_of(session_id: int) -> str:
    try:
        from aiforge_core.runtime import chat_store
        for m in reversed(chat_store.get_messages(session_id) or []):
            if m.get("role") == "user" and m.get("mode") in ("simple", "plan"):
                return m["mode"]
    except Exception:  # noqa: BLE001
        pass
    return "simple"


def _on_finish(session_id) -> None:
    with _LOCK:
        texts = _KEPT.pop(int(session_id), None)
    if texts:
        deliver(int(session_id), texts)


def deliver(session_id: int, texts: list) -> bool:
    """Start a turn with ``texts``, or fold them into the run that started
    first. Gives up (logged) only after ``_HANDOFF_S``."""
    from aiforge_core.runtime import chat_interject, chat_runs
    text = "\n\n".join(texts)
    end = time.monotonic() + _HANDOFF_S
    while True:
        if chat_runs.settle(session_id, timeout=5.0):
            try:
                _starter(session_id, text, _mode_of(session_id))
                return True
            except Exception as exc:  # noqa: BLE001 — another start won the race
                log.info("late message of chat %s: start refused (%s)", session_id, exc)
        elif chat_interject.push(session_id, text, require_steerable=True):
            return True                 # a run is working: it reads it next step
        if time.monotonic() > end:
            log.warning("late message of chat %s not delivered", session_id)
            return False
        time.sleep(1.0)


__all__ = ["enabled", "set_starter", "keep", "deliver"]
