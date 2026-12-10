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
    """``fn(session_id, text, opts)`` starts a turn as if the user typed it;
    ``opts`` holds the mode and options of the run the message was typed in
    (see :func:`run_opts`)."""
    global _starter
    _starter = fn
    try:
        from aiforge_core.runtime import chat_runs
        chat_runs.on_finish(_on_finish)
    except Exception:  # noqa: BLE001
        log.debug("late steers: finish hook not registered", exc_info=True)


def run_opts(run) -> dict:
    """The mode and options the run ``run`` was started with (empty if none
    were recorded): the late message's turn runs the same way."""
    opts = getattr(run, "turn_opts", None) if run is not None else None
    return dict(opts) if isinstance(opts, dict) else {}


def keep(session_id, texts: list, opts: "dict | None" = None) -> bool:
    """Keep the unread messages of a run that is ending. True when they will
    start the next turn (the caller tells the user so). ``opts``: the mode and
    options of that run (the first ones kept win)."""
    texts = [str(t).strip() for t in texts or [] if str(t or "").strip()]
    if session_id is None or not texts or not enabled() or _starter is None:
        return False
    with _LOCK:
        entry = _KEPT.setdefault(int(session_id), {"texts": [], "opts": {}})
        entry["texts"].extend(texts)
        if opts and not entry["opts"]:
            entry["opts"] = dict(opts)
    return True


def close_run(session_id, cancelled: bool, opts: "dict | None" = None) -> "dict | None":
    """The run of ``session_id`` is ending: stop it taking messages and take
    the ones no step read, in one step (``chat_interject.close``). Not stopped:
    they are kept to start the next turn; the reply event to store with the
    turn (and show) is returned. Stopped: their change to the chat's goals is
    kept, as for any message a stopped run never read."""
    from aiforge_core.runtime import chat_interject, chat_steer
    items = chat_interject.close(session_id)
    texts = [t for k, t in items if k != "reject"]
    if not texts:
        return None
    if cancelled:
        try:
            from aiforge_core.runtime import chat_goals
            if chat_goals.enabled():
                chat_goals.keep_unread(session_id, texts)
        except Exception:  # noqa: BLE001 — never block a turn's end over goals
            pass
        return None
    said = (chat_steer.LATE_AUTOSENT if keep(session_id, texts, opts)
            else chat_steer.LATE_REPLY)
    return chat_steer.reply_event(texts, said)


def _mode_of(session_id: int) -> str:
    """Only for a message kept without its run's options: the last user
    turn's mode."""
    try:
        from aiforge_core.runtime import chat_store
        for m in reversed(chat_store.get_messages(session_id) or []):
            if m.get("role") == "user" and m.get("mode") in ("simple", "plan", "team"):
                return m["mode"]
    except Exception:  # noqa: BLE001
        pass
    return "simple"


def _on_finish(session_id) -> None:
    with _LOCK:
        entry = _KEPT.pop(int(session_id), None)
    if entry and entry.get("texts"):
        deliver(int(session_id), entry["texts"], entry.get("opts"))


#: Stored with the message when no turn could be started for it.
NOT_STARTED = ("This message arrived as the run was ending, and no new turn "
               "could be started for it. Send it again to run it.")


def _store_unsent(session_id: int, text: str, opts: dict) -> None:
    """No turn could take the message: it is kept in the chat (the user's
    words and a notice under them) instead of being lost without a word."""
    try:
        from aiforge_core.runtime import chat_store
        mode = opts.get("mode") if opts.get("mode") in ("simple", "plan", "team") \
            else "simple"
        chat_store.add_message(session_id, "user", text, mode=mode)
        chat_store.add_message(session_id, "assistant", NOT_STARTED, mode=mode)
    except Exception as exc:  # noqa: BLE001
        log.warning("late message of chat %s not stored: %s", session_id, exc)


def deliver(session_id: int, texts: list, opts: "dict | None" = None) -> bool:
    """Start a turn with ``texts``, or fold them into the run that started
    first. After ``_HANDOFF_S`` without either: kept for the end of the run
    that is going (if one is), else stored in the chat with a notice."""
    from aiforge_core.runtime import chat_interject, chat_runs
    text = "\n\n".join(texts)
    opts = dict(opts or {})
    if not opts.get("mode"):
        opts["mode"] = _mode_of(session_id)
    end = time.monotonic() + _HANDOFF_S
    while True:
        if chat_runs.settle(session_id, timeout=5.0):
            try:
                _starter(session_id, text, opts)
                return True
            except Exception as exc:  # noqa: BLE001 — another start won the race
                log.info("late message of chat %s: start refused (%s)", session_id, exc)
        elif chat_interject.push(session_id, text, require_steerable=True):
            return True                 # a run is working: it reads it next step
        if time.monotonic() > end:
            break
        time.sleep(1.0)
    if chat_runs.is_running(session_id) and keep(session_id, texts, opts):
        # A run that reads no messages (best-of-N) holds the chat: the
        # message starts the turn after it.
        log.info("late message of chat %s: kept for the end of the run going", session_id)
        return False
    log.warning("late message of chat %s not delivered: stored with a notice", session_id)
    _store_unsent(session_id, text, opts)
    return False


__all__ = ["enabled", "set_starter", "keep", "deliver", "close_run", "run_opts",
           "NOT_STARTED"]
