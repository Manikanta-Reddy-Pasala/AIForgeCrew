"""The loop side of ``batch_tools`` (the tool itself: ``_tools/_batch_tools``).

A checked batch becomes queued steps at the FRONT of ``st.pending_steps`` —
the queue a native reply's extra reads already use. So every inner call is a
step like any other: ``_loop._gated_action`` runs the stall/repeat guard,
plan mode, the approval and policy gate, PreToolUse hooks, the scope
allowlist and the action log for it, and ``_batch._pop_queued_step`` stops
the batch on cancel, a steer, the deadline or a context overflow. The plain
reads among the calls start together (``_batch._start_parallel_reads``).

What this module adds: the ``$N.key`` dataflow (a call's arguments are
filled from earlier results when its turn comes), the cap on the characters a
batch hands back, and its bookkeeping (``st.tool_batch``).
"""
from __future__ import annotations

import json


def _state(st) -> "dict | None":
    return getattr(st, "tool_batch", None)


def clear(st) -> None:
    st.tool_batch = None


def after_call(st, name, args, result) -> None:
    """Bookkeeping once a call has its result: a batch call's result is kept
    for later ``$N`` references; a checked ``batch_tools`` queues its calls."""
    tb = _state(st)
    if tb is not None and tb.get("current") is not None:
        n = tb.pop("current")
        tb["results"][n] = result if isinstance(result, dict) else {"result": result}
        try:
            tb["chars"] += len(json.dumps(result, default=str))
        except (TypeError, ValueError):
            pass
    if name != "batch_tools" or not isinstance(result, dict) or not result.get("ok"):
        return
    calls = result.get("calls") or []
    if not calls:
        return
    from .._native import _action_text
    texts = [_action_text(c["tool"], c.get("args") or {}) for c in calls]
    from .._tools._batch_tools import max_chars
    st.tool_batch = {"queue": list(texts), "numbers": list(range(1, len(texts) + 1)),
                     "results": {}, "current": None, "chars": 0,
                     "max_chars": max_chars()}
    st.pending_steps[:0] = texts
    # the results are the model's to read before anything condenses them
    if not getattr(st, "batch_unread", False):
        st.batch_mark = len(st.convo)
    st.batch_unread = True


def _drop_rest(st, why: str) -> None:
    tb = _state(st)
    if tb is None:
        return
    left = [t for t in st.pending_steps if any(t is q for q in tb["queue"])]
    st.pending_steps[:] = [t for t in st.pending_steps
                           if not any(t is q for q in tb["queue"])]
    n = len(left)
    clear(st)
    if n:
        from ._convo import _append_directive
        _append_directive(st, (
            f"[batch note — not the user] {n} call(s) of your batch_tools did not "
            f"run: {why}. Request any you still need."))


def on_pop(st, text):
    """The step to run for ``text`` just taken off the queue: a batch call
    gets its ``$N`` references filled in. None when the batch was dropped
    and nothing else is queued."""
    tb = _state(st)
    if tb is None or not tb["queue"] or tb["queue"][0] is not text:
        return text
    if tb["chars"] > tb["max_chars"]:
        st.pending_steps.insert(0, text)          # dropped with the rest
        _drop_rest(st, (f"the batch's results already passed {tb['max_chars']} "
                        "characters (AIFORGE_BATCH_TOOLS_MAX_CHARS)"))
        return st.pending_steps.pop(0) if st.pending_steps else None
    tb["queue"].pop(0)
    number = tb["numbers"].pop(0)
    tb["current"] = number
    from .._prompt import _parse
    from .._tools._batch_tools import RefError, allowed, has_refs, substitute
    step = _parse(text)
    args = step.get("args") if isinstance(step.get("args"), dict) else {}
    if step.get("kind") != "action" or not has_refs(args):
        return text
    from .._native import _action_text
    try:
        filled = substitute(args, tb["results"])
    except RefError as exc:
        return _action_text("batch_tools", {"_ref_error": f"call {number} "
                                            f"({step.get('tool')}): {exc}"})
    # The batch was checked read-only BEFORE its references were filled; a
    # value from an earlier result (file text, a grep hit) can turn a
    # read-only command into something else, so check the filled call again.
    if not allowed(step.get("tool") or "", filled):
        return _action_text("batch_tools", {"_refused": (
            f"call {number} ({step.get('tool')}) is no longer read-only once its "
            "$N references are filled in, so it was not run. Call it on its own "
            "if you still need it.")})
    return _action_text(step["tool"], filled)


__all__ = ["after_call", "clear", "on_pop"]
