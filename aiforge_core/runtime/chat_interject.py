"""Per-session mid-run steering queue for chat runs (Gap A).

While a chat turn is in flight (the simple/plan ReAct loop in
``chat_agent.run_chat_agent`` or the team-mode ADK driver in
``chat_pipeline``), the user can inject a guidance message WITHOUT pressing
Stop. The message is queued here and folded into the agent's working
context at the next safe step, so the agent adjusts course mid-run.

Modeled on ``chat_cancel``: per-session, thread-safe (one lock + dict),
cleared on ``finish``/``clear`` so stale steers can't leak into the next
turn.

Usage:
    chat_interject.push(session_id, "actually, also handle the empty case")
    ...                                   # from the /steer endpoint
    for text in chat_interject.drain(session_id):   # in the run loop
        convo.append({"role": "user",
                      "content": chat_steer.steer_directive(text)})
    ...
    chat_interject.clear(session_id)      # alongside chat_cancel.finish
"""
from __future__ import annotations

import threading

_LOCK = threading.Lock()
_QUEUES: dict[int, list[str]] = {}
# Steers a consumer has ALREADY folded into the model's working context but
# hasn't yet acknowledged back to the SSE stream (team mode's before_model
# callback runs deep inside the ADK graph with no direct queue handle — it
# records what it applied here; chat_pipeline's event loop, which DOES hold
# the queue, polls this each iteration and emits the same "📌 Got your
# message" acknowledgment the simple-mode ReAct loop shows inline).
_APPLIED: dict[int, list[str]] = {}
# Sessions whose in-flight run actually DRAINS the steer queue: the
# simple/plan ReAct loop (chat_agent), the parallel-team subtask loop
# (parallel_subtasks, folds into SPEC.md), and the sequential team ADK
# driver's Doer/Refiner before_model callback (chat_steer_callback). Only
# best-of-N never drains, so a steer there would queue forever — the
# /steer endpoint reports it unsupported instead of falsely claiming
# "queued". Marked by the message handler per run.
_STEERABLE: set[int] = set()
# Sessions whose steerable run has ended (``clear``) and no new one has
# started: a message refused there arrived late, it is not a best-of-N run.
_ENDED: set[int] = set()


def set_steerable(session_id: int, on: bool) -> None:
    """Mark whether ``session_id``'s current run can consume steer messages."""
    if session_id is None:
        return
    with _LOCK:
        if on:
            _STEERABLE.add(session_id)
            _ENDED.discard(session_id)
        else:
            _STEERABLE.discard(session_id)
            _ENDED.discard(session_id)        # a run that never reads steers
            _GOAL_READERS.discard(session_id)
            _GOALS.pop(session_id, None)      # no run reads them now


def is_steerable(session_id: int) -> bool:
    """True if the session's in-flight run drains the steer queue."""
    if session_id is None:
        return False
    with _LOCK:
        return session_id in _STEERABLE


def push(session_id: int, text: str, *, require_steerable: bool = False,
         kind: str = "steer") -> bool:
    """Queue a message for ``session_id``. Empty/blank text is a no-op.

    Returns True if the message was queued.

    ``kind`` is what the consumer needs to know to phrase it correctly. Two
    very different things arrive here: a message the user TYPED mid-run
    (``steer`` — their latest instruction, which may replace the request), and
    the guidance they typed on an approval card when REJECTING one tool call
    (``reject`` — a correction to that action, never a new task). Wrapping the
    second in the first's wording told an agent to abandon a half-finished
    build because someone said "use tmp/ instead".

    When ``require_steerable`` is True the steerability check and the enqueue
    happen under the SAME lock acquisition — an atomic test-and-set. This closes
    the /steer TOCTOU (CC3): a separate ``is_steerable()`` then ``push()`` could
    let a steer be queued the instant a run-end ``clear()`` flips the session
    un-steerable, leaking a stale steer into the next turn. The endpoint now
    relies on this return value instead of a pre-check.
    """
    if session_id is None:
        return False
    if text is None:
        return False
    text = str(text).strip()
    if not text:
        return False
    with _LOCK:
        if require_steerable and session_id not in _STEERABLE:
            return False
        _QUEUES.setdefault(session_id, []).append((str(kind or "steer"), text))
    return True


def drain(session_id: int) -> list[str]:
    """Return + remove all pending message TEXTS for ``session_id`` (FIFO).

    Kind-blind, for consumers that treat every entry the same (the parallel
    runner folds them into SPEC.md, where both kinds read as instructions).
    Use :func:`drain_items` when the wording depends on the kind.
    """
    return [text for _kind, text in drain_items(session_id)]


def drain_items(session_id: int) -> "list[tuple[str, str]]":
    """Return + remove all pending ``(kind, text)`` pairs (FIFO)."""
    if session_id is None:
        return []
    with _LOCK:
        msgs = _QUEUES.pop(session_id, None)
    out: list = []
    for m in (msgs or []):
        # Tolerate a bare string: an older process (or a test) may have queued
        # one before the kind existed.
        out.append(m if isinstance(m, tuple) else ("steer", str(m)))
    return out


#: The user's goal edits from the progress panel, for the running chat loop
#: only: kept apart from typed messages, so no other reader (a too-late
#: reply, a cancelled turn's goal pass, a team run's SPEC, a retry wait)
#: takes the harness note for something the user typed.
_GOALS: dict = {}
#: Chats whose run is the chat loop, the one reader of ``_GOALS`` (a team run
#: or a pipeline is steerable too, but never reads them).
_GOAL_READERS: set = set()


def set_goal_reader(session_id: int, on: bool) -> None:
    if session_id is None:
        return
    with _LOCK:
        if on:
            _GOAL_READERS.add(session_id)
        else:
            _GOAL_READERS.discard(session_id)
            _GOALS.pop(session_id, None)


def reads_goals(session_id: int) -> bool:
    """A run of the chat will read a goals note at its next step."""
    with _LOCK:
        return session_id in _STEERABLE and session_id in _GOAL_READERS


def push_goals(session_id: int, text: str) -> bool:
    """Queue a goals note for the running turn; False (nothing queued) when
    no chat loop runs — the edit is saved and the next turn sees it."""
    text = str(text or "").strip()
    if session_id is None or not text:
        return False
    with _LOCK:
        if session_id not in _STEERABLE or session_id not in _GOAL_READERS:
            return False
        _GOALS.setdefault(session_id, []).append(text)
    return True


def pending_goals(session_id: int) -> bool:
    """A goals note waits: the reply in flight, a long wait or the rest of a
    batch stops for it, as for a typed message."""
    if session_id is None:
        return False
    with _LOCK:
        return bool(_GOALS.get(session_id))


def drain_goals(session_id: int) -> list:
    """Return + remove the queued goals notes (oldest first)."""
    if session_id is None:
        return []
    with _LOCK:
        return list(_GOALS.pop(session_id, None) or [])


def pending(session_id: int) -> bool:
    """True if there are queued steer messages for ``session_id``."""
    if session_id is None:
        return False
    with _LOCK:
        return bool(_QUEUES.get(session_id))


def peek_texts(session_id: int) -> list:
    """The queued message texts, oldest first, without removing them.

    A running scheduler or task reads these before it decides whether to
    stop. Draining here would drop a direction the model still has to see."""
    if session_id is None:
        return []
    with _LOCK:
        msgs = list(_QUEUES.get(session_id) or [])
    out = []
    for m in msgs:
        text = m[1] if isinstance(m, tuple) else str(m)
        text = str(text).strip()
        if text:
            out.append(text)
    return out


def clear(session_id: int) -> None:
    """Drop any queued steer messages for ``session_id`` (no leak across turns)."""
    close(session_id)


def close(session_id: int) -> "list[tuple[str, str]]":
    """End the session's run for steering and take what it never read.

    One lock acquisition: the run stops accepting messages (a ``push`` with
    ``require_steerable`` is refused from here on, and counts as late) AND the
    queue is drained. A separate drain then clear left a gap in which a
    message was accepted and then dropped by the clear, unseen. Returns the
    unread ``(kind, text)`` pairs, oldest first."""
    if session_id is None:
        return []
    with _LOCK:
        msgs = _QUEUES.pop(session_id, None)
        _GOALS.pop(session_id, None)
        _GOAL_READERS.discard(session_id)
        if session_id in _STEERABLE:
            _ENDED.add(session_id)
        _STEERABLE.discard(session_id)
        _APPLIED.pop(session_id, None)
    return [m if isinstance(m, tuple) else ("steer", str(m)) for m in (msgs or [])]


def run_ended(session_id: int) -> bool:
    """True when the session's steerable run has just ended (a steer refused
    now came too late, rather than to a run that never reads steers)."""
    if session_id is None:
        return False
    with _LOCK:
        return session_id in _ENDED


def mark_applied(session_id: int, texts: list[str]) -> None:
    """Record steer(s) a consumer already folded into the model's working
    context, for a later ``pop_applied`` to acknowledge back to the UI."""
    if session_id is None or not texts:
        return
    with _LOCK:
        _APPLIED.setdefault(session_id, []).extend(texts)


def pop_applied(session_id: int) -> list[str]:
    """Return + clear steers applied since the last call (FIFO)."""
    if session_id is None:
        return []
    with _LOCK:
        texts = _APPLIED.pop(session_id, None)
    return list(texts) if texts else []
