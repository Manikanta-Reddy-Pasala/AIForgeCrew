"""Per-session cancellation for chat runs.

A chat turn (simple ReAct agent OR the full ADK team pipeline) runs
server-side, often spawning subprocesses (builds, test runs) and, in team
mode, a background thread driving the agent graph. Closing the browser
stream alone does NOT stop that work. This registry lets the Stop button
(``POST /api/chat/sessions/{id}/stop``) signal the run to halt AND kill
any subprocess groups it started.

Usage:
    token = chat_cancel.start(session_id)
    ...                               # in the run loop: if token.cancelled: break
    chat_cancel.track_pgid(session_id, os.getpgid(proc.pid))
    ...
    chat_cancel.finish(session_id)    # in finally

    chat_cancel.cancel(session_id)    # from the /stop endpoint
"""
from __future__ import annotations

import contextvars
import threading
from dataclasses import dataclass, field

# The session a run loop / its tools belong to. Set at the top of the run
# (and re-set inside the team-mode driver thread) so run_command / bash can
# register their subprocess groups + poll for cancellation without an
# explicit param threaded through every call site.
_active: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "chat_session", default=None)


def set_active(session_id: int | None) -> None:
    _active.set(session_id)


def active() -> int | None:
    return _active.get()


@dataclass
class _Token:
    event: threading.Event = field(default_factory=threading.Event)
    pgids: set[int] = field(default_factory=set)

    @property
    def cancelled(self) -> bool:
        return self.event.is_set()


_LOCK = threading.Lock()
_RUNS: dict[int, _Token] = {}

# The token of the run THIS context works for, with its session id. After a
# kill-all and a new turn of the same chat, the registry holds the new run's
# token: a killed run still winding down read that one by session id — saw
# "not cancelled" and carried on. Its own context reads its own token instead.
_bound: contextvars.ContextVar["tuple[int, _Token] | None"] = contextvars.ContextVar(
    "chat_cancel_token", default=None)


def bind(session_id: int | None, token: "_Token | None") -> None:
    """Make ``token`` the one :func:`get` returns for ``session_id`` in this
    context (the run's own thread). ``None`` unbinds."""
    if session_id is None or token is None:
        _bound.set(None)
    else:
        _bound.set((session_id, token))


def start(session_id: int) -> _Token:
    """Begin a cancellable run for ``session_id`` (replaces any prior). The
    run's own thread then binds the returned token (:func:`bind`)."""
    with _LOCK:
        tok = _Token()
        _RUNS[session_id] = tok
        return tok


def get(session_id: int) -> _Token | None:
    bound = _bound.get()
    if bound is not None and bound[0] == session_id:
        return bound[1]
    with _LOCK:
        return _RUNS.get(session_id)


def is_cancelled(session_id: int) -> bool:
    tok = get(session_id)
    return bool(tok and tok.cancelled)


def track_pgid(session_id: int, pgid: int) -> None:
    """Record a subprocess process-group id so cancel() can kill it."""
    tok = get(session_id)
    if tok is not None and pgid > 0:
        with _LOCK:
            tok.pgids.add(pgid)


def request(session_id: int) -> bool:
    """Tell the run to stop (no new step starts) without signalling its
    processes yet — the chat's Stop first gives them Ctrl-C and a moment
    (cmd_jobs.stop_session), then :func:`cancel` kills what is left.
    Returns True if a run was active."""
    tok = get(session_id)
    if tok is None:
        return False
    tok.event.set()
    return True


def cancel(session_id: int) -> bool:
    """Signal the run to stop and SIGTERM/SIGKILL its subprocess groups.

    Returns True if a run was active.
    """
    tok = get(session_id)
    if tok is None:
        return False
    tok.event.set()
    # Snapshot under the lock — track_pgid mutates this set concurrently, and a
    # bare list() during that mutation can raise "set changed size during
    # iteration" and abort the kill loop, leaving later pgids un-signalled.
    with _LOCK:
        _pgids = list(tok.pgids)
    from aiforge_core.runtime import proc_signals
    for pgid in _pgids:
        # One audited place decides whether a group may be signalled — it
        # refuses group 0 and this process's own group, which is what a stale
        # pgid computes to once the child has been reaped.
        proc_signals.stop_group(pgid, pause_s=0.0)
    return True


def finish(session_id: int) -> None:
    with _LOCK:
        _RUNS.pop(session_id, None)


def finish_if_owner(session_id: int, token: _Token | None) -> bool:
    """Drop the run token only when it is still the one ``token`` is.

    A scheduled agent must not pop a token a later user turn replaced.
    """
    if token is None:
        return False
    with _LOCK:
        if _RUNS.get(session_id) is token:
            _RUNS.pop(session_id, None)
            return True
    return False


def active_sessions() -> list[int]:
    """Session ids with a currently-tracked run (cancelled or not)."""
    with _LOCK:
        return list(_RUNS)


def cancel_all() -> list[int]:
    """Cancel EVERY tracked run (force-stop escape hatch). Returns the ids that
    were signalled. Used by the chat 'reset / kill all' control to recover from
    a run that wedged its session (e.g. a team run that won't release its
    lock)."""
    ids = active_sessions()
    for sid in ids:
        cancel(sid)
    return ids
