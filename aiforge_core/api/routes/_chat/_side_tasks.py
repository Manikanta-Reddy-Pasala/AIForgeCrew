"""Side tasks: a second (third, …) agent run alongside the one a chat is on.

A chat session holds exactly one run — its Stop, steer, approvals and live
stream are all keyed by the session. So a message that arrives while a run is
in flight, and is an independent task rather than a correction, does not get
squeezed into that session. It becomes a CHILD chat: its own session, its own
run, the same folder. Everything per-session keeps working per task.

What this module decides:

* steer or task — a message typed during a run goes to that run (the model
  working on it reads it and decides what it means); a side task is made only
  on the user's explicit action or an explicit cue ("run another agent …");
* now or queued — a task that only reads starts at once (within the model
  server's parallel slots). A task that edits files waits while another run in
  the same chat is editing, and starts by itself when that run ends;
* reporting back — when a side task finishes, its answer is appended to the
  parent chat, labelled, once the parent is not mid-turn.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ._core import router

_log = logging.getLogger("aiforge.chat.side_tasks")
_LOCK = threading.RLock()

QUEUED, RUNNING, DONE, STOPPED = "queued", "running", "done", "stopped"

# The user asking, in so many words, for a second run.
_SIDE_CUE_RE = re.compile(
    r"\b(?:another|a\s+separate|a\s+second|a\s+new|one\s+more)\s+"
    r"(?:agent|task|chat|run)\b"
    r"|\bin\s+parallel\b|\bmeanwhile\b|\bin\s+the\s+meantime\b"
    r"|\bside\s+task\b|\bat\s+the\s+same\s+time\b|\bspin\s+(?:off|up)\b",
    re.IGNORECASE)
#: "the / my / that side task" points at one already running ("is the side
#: task done? stop it if not", "check on the side task"): the run's business,
#: not an order for a new agent; "a / another side task" asks for a new one.
_EXISTING_SIDE_RE = re.compile(r"\b(?:the|my|your|that|this|those)\s+(?:side|sub)[\s-]*tasks?\b", re.I)
_NEW_SIDE_RE = re.compile(r"\b(?:a|an|another|new|second|one\s+more)\s+(?:side|sub)[\s-]*tasks?\b", re.I)
_ANSWER_CHARS = 12000
_CONTEXT_TURNS = 6
_CONTEXT_CHARS = 400


class _SideBody(BaseModel):
    content: str = Field(..., min_length=1)
    mode: str = Field("simple", description="simple | plan | team — for a task")
    as_: str = Field("auto", alias="as",
                     description="auto | task | steer — auto lets the server decide")

    model_config = {"populate_by_name": True}


# ── deciding ─────────────────────────────────────────────────────────────────

def classify(text: str, mode: str = "simple") -> str:
    """``"steer"`` or ``"task"`` for a message typed while a run is going.

    A message typed during a run goes to that run: the model working on the
    task reads it at its next step and decides what it means — a correction, an
    extra requirement, a question, a go-ahead. Nothing here guesses that from
    the wording (a '?', the length, a list, the opening word): those guesses
    sent corrections away as side tasks and left the run on the wrong course.

    A side task is something the user asks for on purpose: the explicit action
    (``as: "task"`` on the request) or a cue typed in the message ("another
    agent", "in parallel", "meanwhile", "side task"). ``mode`` no longer
    matters; it stays for callers that pass it."""
    del mode
    return _classify(text)[0]


def _classify(text: str) -> "tuple[str, bool]":
    """``(kind, by_default)``: ``by_default`` is True when nothing in the
    message decided it — only then may the side router look at it."""
    t = (text or "").strip()
    if not t:
        return "steer", False
    try:
        from aiforge_core.runtime.run_interrupt import (
            text_cuts_running_work,
            text_replaces_work,
        )
        if text_cuts_running_work(t) or text_replaces_work(t):
            return "steer", False
    except Exception:  # noqa: BLE001
        pass
    try:
        from aiforge_core.runtime import chat_status
        if chat_status.is_status_request(t):
            # "is the side task done?" names a side task; it asks about one,
            # it does not order a new one (a fresh agent with that sentence
            # as its whole request went off doing work nobody asked for)
            return "steer", False
    except Exception:  # noqa: BLE001
        pass
    if _EXISTING_SIDE_RE.search(t) and not _NEW_SIDE_RE.search(t):
        return "steer", False
    if re.match(r"^\W*(?:side|sub)[\s-]*tasks?\s+(?:status|progress|done|result)", t, re.I):
        return "steer", False    # "side task status?"
    return ("task", False) if _SIDE_CUE_RE.search(t) else ("steer", True)


def edits_files(text: str, mode: str) -> bool:
    """Whether a task is expected to change files. Team runs always are; a plan
    never is; otherwise the wording decides."""
    if mode == "team":
        return True
    if mode == "plan":
        return False
    from ._overlap import has_edit_intent
    return has_edit_intent(text)


def parallel_limit(role: str = "chat") -> int:
    """Runs one chat family may have going at once (the parent included):
    ``AIFORGE_CHAT_SIDE_TASKS_MAX``, else what the model server serves in
    parallel. 1 means a side task waits for the running turn."""
    raw = os.environ.get("AIFORGE_CHAT_SIDE_TASKS_MAX", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    try:
        from aiforge_core.llm import slots
        return max(1, int(slots.llm_slots(role)))
    except Exception:  # noqa: BLE001
        return 1


# ── state helpers ────────────────────────────────────────────────────────────

def _is_running(session_id: int) -> bool:
    from aiforge_core.runtime import chat_runs
    return chat_runs.is_running(session_id)


def _last(rows: list, role: str) -> "dict | None":
    return next((m for m in reversed(rows) if m.get("role") == role), None)


def _parent_edits(parent: dict) -> bool:
    """Whether the parent's running turn is one that changes files."""
    from aiforge_core.runtime import chat_store
    last_user = _last(chat_store.get_messages(parent["id"]) or [], "user") or {}
    return edits_files(last_user.get("content") or "",
                       last_user.get("mode") or "simple")


def _set_task(child: dict, **fields) -> dict:
    from aiforge_core.runtime import chat_store
    task = {**(child.get("task") or {}), **fields}
    chat_store.set_session_task(child["id"], child.get("parent_id"), task)
    child["task"] = task
    return child


def _gave_up(text: str) -> bool:
    """The answer says the work was not finished: a stop or failure banner, or
    the harness's own closing line."""
    from aiforge_core.runtime.chat_agent._turn._done_check import UNFINISHED_HEAD
    from aiforge_core.runtime.chat_agent._turn._finish import _OPEN_ITEMS_HEAD
    text = text.strip()
    return (text.startswith(("(stopped", "⚠"))
            or f"\n_{UNFINISHED_HEAD}" in text or f"\n_{_OPEN_ITEMS_HEAD}" in text)


def _settle_finished(child: dict) -> dict:
    """A task marked running whose run is gone has ended: done when it left an
    answer, stopped when it did not (Stop, a crash, or an API restart) or when
    the answer itself says the work was not finished. That answer is kept
    (``partial``) and shown like any other, marked as not finished."""
    task = child.get("task") or {}
    if task.get("state") != RUNNING or _is_running(child["id"]):
        return child
    from aiforge_core.runtime import chat_store
    rows = chat_store.get_messages(child["id"]) or []
    answered = bool(rows) and rows[-1].get("role") == "assistant" \
        and bool((rows[-1].get("content") or "").strip())
    partial = answered and _gave_up(rows[-1].get("content") or "")
    return _set_task(child, state=DONE if answered and not partial else STOPPED,
                     ended=time.time(), **({"partial": True} if partial else {}))


def _children(parent_id: int) -> list[dict]:
    from aiforge_core.runtime import chat_store
    return [_settle_finished(c) for c in chat_store.child_sessions(parent_id)]


# ── starting ─────────────────────────────────────────────────────────────────

def _context_preamble(parent: dict) -> str:
    """A short view of the parent conversation, so the side agent knows what
    "that file" or "the bug" refers to."""
    from aiforge_core.runtime import chat_store
    rows = [m for m in chat_store.get_messages(parent["id"]) or []
            if m.get("role") in ("user", "assistant")
            and (m.get("content") or "").strip()][-_CONTEXT_TURNS:]
    if not rows:
        return ""
    lines = [f"{m['role']}: {' '.join((m.get('content') or '').split())[:_CONTEXT_CHARS]}"
             for m in rows]
    return ("This is a SIDE TASK started from another chat that is still "
            "working on its own request. Do only what is asked below; do not "
            "continue that chat's work. Its recent messages, for reference "
            "only:\n" + "\n".join(lines) + _live_status(parent)
            + "\n\nThe side task:\n")


def _live_status(parent: dict) -> str:
    """What that chat's run is doing right now, so a side agent asked about it
    ("which file is it on?", "is it stuck?") answers from fact."""
    try:
        from aiforge_core.runtime import chat_runs, chat_status
        run = chat_runs.get(parent["id"])
        if run is None or run.done:
            return ""
        from aiforge_core.runtime import cmd_jobs
        return ("\n\nLive status of that chat's running work (read-only; you "
                "are not to touch it):\n"
                + chat_status.render(chat_status.snapshot(
                    run, jobs=cmd_jobs.for_session(parent["id"]))))
    except Exception:  # noqa: BLE001 — a status line never blocks a task
        return ""


def _start(child: dict, parent: dict) -> None:
    """Start the child's run on its own producer thread."""
    from ._message import _SessionMsgBody, chat_session_message
    task = child.get("task") or {}
    _set_task(child, state=RUNNING, started=time.time())
    try:
        # The response is a lazy stream nobody reads here: the run lives on its
        # own thread and the UI attaches to it like any other chat.
        # The parent chat's Keep going carries over: a side task does real
        # work too, and must not give up sooner than the chat it came from.
        try:
            from aiforge_core.runtime import chat_keep_going
            persist = bool(chat_keep_going.on(parent["id"]))
        except Exception:  # noqa: BLE001
            persist = False
        chat_session_message(child["id"], _SessionMsgBody(
            content=_context_preamble(parent) + (task.get("prompt") or ""),
            mode=task.get("mode") or "simple", quick=False, persist=persist))
    except Exception as exc:  # noqa: BLE001
        _log.warning("side task %s failed to start: %s", child["id"], exc)
        _set_task(child, state=STOPPED, ended=time.time(), error=str(exc)[:300])


def pump(parent_id: int) -> None:
    """Start every queued task that may run now."""
    from aiforge_core.runtime import chat_store
    with _LOCK:
        parent = chat_store.get_session(parent_id)
        if not parent:
            return
        kids = _children(parent_id)
        parent_running = _is_running(parent_id)
        running = [c for c in kids if (c.get("task") or {}).get("state") == RUNNING]
        count = len(running) + (1 if parent_running else 0)
        editing = (parent_running and _parent_edits(parent)) or any(
            (c.get("task") or {}).get("edits") for c in running)
        limit = parallel_limit(parent.get("role") or "chat")
        for c in kids:
            task = c.get("task") or {}
            if task.get("state") != QUEUED:
                continue
            if count >= limit or (task.get("edits") and editing):
                continue
            _start(c, parent)
            count += 1
            editing = editing or bool(task.get("edits"))


def create(parent_id: int, content: str, mode: str = "simple",
           auto: bool = False) -> dict:
    """Make a side task under ``parent_id`` and start it if it may run now.
    ``auto``: the side router made it, not the user (Stop of the chat stops
    it too — see :func:`stop_auto`)."""
    from aiforge_core.runtime import chat_store
    parent = chat_store.get_session(parent_id)
    if not parent:
        raise HTTPException(404, f"session {parent_id} not found")
    if parent.get("parent_id"):
        # A side task's own side tasks belong to the same family.
        parent = chat_store.get_session(parent["parent_id"]) or parent
    mode = mode if mode in ("simple", "plan", "team") else "simple"
    text = content.strip()
    title = " ".join(text.split())[:60] or "Side task"
    with _LOCK:
        child = chat_store.create_session(title, parent.get("cwd"),
                                          role=parent.get("role") or "chat",
                                          # a temporary chat's side task keeps
                                          # nothing either
                                          temporary=bool(parent.get("temporary")))
        chat_store.set_session_task(child["id"], parent["id"], {
            "state": QUEUED, "prompt": text, "mode": mode,
            "edits": edits_files(text, mode), "posted": False,
            "created": time.time(), **({"auto": True} if auto else {})})
        # Same workspace as the chat it belongs to: it reads what that chat has
        # written and edits are serialised (see pump), not copied.
        if parent.get("workdir"):
            chat_store.set_session_workdir(child["id"], parent["workdir"])
        # It works in the parent's folder, so it keeps the parent's approvals
        # choice — a chat set to "on" for a sensitive repo stays gated.
        try:
            from aiforge_core.config import approval_settings
            approval_settings.copy_session(parent["id"], child["id"])
        except Exception:  # noqa: BLE001 — the child then uses the defaults
            pass
        # …and the parent's model.
        try:
            from aiforge_core.config import chat_models
            chat_models.copy_session(parent["id"], child["id"])
        except Exception:  # noqa: BLE001 — the child then uses the global pick
            pass
    pump(parent["id"])
    return _view(chat_store.get_session(child["id"]) or child)


def stop_auto(parent_id: int) -> int:
    """Stop of the chat: the side tasks the router started from its messages
    stop with it (queued ones never start). The user asked for one message's
    work in that chat, not for a separate chat; one they started themselves
    keeps going. Returns how many were stopped."""
    from ._message import chat_session_stop
    stopped = 0
    with _LOCK:
        kids = [c for c in _children(parent_id) if (c.get("task") or {}).get("auto")]
        for c in kids:
            if (c.get("task") or {}).get("state") == QUEUED:
                _set_task(c, state=STOPPED, ended=time.time())
                stopped += 1
    running = [c for c in kids if (c.get("task") or {}).get("state") == RUNNING]

    def _stop_one(cid: int) -> None:
        try:
            chat_session_stop(cid)
        except Exception as exc:  # noqa: BLE001 — the chat's own Stop goes on
            _log.warning("side task %s not stopped: %s", cid, exc)

    # Each child's Stop waits out its own command's grace period; one at a
    # time that held the parent's Stop response N x (grace + kill). They are
    # stopped side by side, still before this returns.
    threads = [threading.Thread(target=_stop_one, args=(c["id"],),
                                name=f"side-stop-{c['id']}", daemon=True)
               for c in running]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return stopped + len(running)


# ── reporting back ───────────────────────────────────────────────────────────

def _post_results(parent_id: int) -> int:
    """Append each finished, unposted side task's answer to the parent chat.
    Waits (returns 0) while the parent is mid-turn so its own turn's rows stay
    together."""
    from aiforge_core.runtime import chat_store
    with _LOCK:
        if _is_running(parent_id) or not chat_store.get_session(parent_id):
            return 0
        posted = 0
        for c in _children(parent_id):
            task = c.get("task") or {}
            if task.get("posted") or task.get("state") not in (DONE, STOPPED):
                continue
            if task.get("state") == DONE or task.get("partial"):
                answer = _last(chat_store.get_messages(c["id"]) or [],
                               "assistant") or {}
                prompt = " ".join((task.get("prompt") or "").split())[:200]
                chat_store.add_message(
                    parent_id, "assistant",
                    f"**Side task{' (not finished)' if task.get('partial') else ''}:** {prompt}\n\n{(answer.get('content') or '').strip()}",
                    [{"type": "side_task", "session_id": c["id"],
                      "title": c.get("title")}],
                    mode=task.get("mode") or "simple")
                posted += 1
            _set_task(c, posted=True)
        return posted


def on_run_finished(session_id: int) -> None:
    """A chat run ended: settle it if it was a side task, post finished side
    tasks back, and start whatever was waiting on it."""
    from aiforge_core.runtime import chat_store
    sess = chat_store.get_session(session_id)
    if not sess:
        return
    parent_id = sess.get("parent_id") or session_id
    if not sess.get("parent_id") and not chat_store.child_sessions(session_id):
        return                           # an ordinary chat with no side tasks
    _post_results(parent_id)
    pump(parent_id)


def install() -> None:
    from aiforge_core.runtime import chat_runs
    chat_runs.on_finish(on_run_finished)


install()


# ── API ──────────────────────────────────────────────────────────────────────

_QUIET_STATUS_S = 20.0


def _live_state(child: dict) -> str:
    """What a running side task is doing, so the chat never shows a bare
    spinner. Silence is named: with a single model slot the side run is
    usually waiting for the model behind the main run."""
    try:
        from aiforge_core.runtime import chat_runs
        run = chat_runs.get(child["id"])
        if run is None or run.done:
            return "starting…"
        quiet = time.time() - run.last_event_at
        phase = run.phase or ""
        if phase and quiet < _QUIET_STATUS_S:
            return phase
        parent_id = child.get("parent_id")
        ahead = 0
        if parent_id and _is_running(parent_id):
            ahead = 1
        if parent_id:
            ahead += sum(1 for c in _children(parent_id)
                         if c["id"] != child["id"]
                         and (c.get("task") or {}).get("state") == RUNNING)
        mins = f"{int(quiet)}s" if quiet < 90 else f"{int(quiet // 60)}m"
        if ahead:
            return (f"waiting for the model, queued behind {ahead} other "
                    f"run{'s' if ahead != 1 else ''} (quiet {mins})")
        return f"{phase or 'waiting for the model'} (quiet {mins})"
    except Exception:  # noqa: BLE001
        return ""


def _view(child: dict) -> dict:
    from aiforge_core.runtime import chat_store
    task = child.get("task") or {}
    state = task.get("state") or QUEUED
    preview, full = "", ""
    if state == DONE or task.get("partial"):
        answer = _last(chat_store.get_messages(child["id"]) or [], "assistant") or {}
        full = (answer.get("content") or "").strip()[:_ANSWER_CHARS]
        preview = " ".join(full.split())[:240]
    return {"id": child["id"], "title": child.get("title"), "state": state,
            "prompt": task.get("prompt") or "", "mode": task.get("mode") or "simple",
            "edits": bool(task.get("edits")), "posted": bool(task.get("posted")),
            "created": task.get("created"), "started": task.get("started"),
            "ended": task.get("ended"), "error": task.get("error"),
            "preview": preview,
            "status": _live_state(child) if state == RUNNING else "",
            # The whole answer, so the chat can show it the moment it is ready
            # instead of after the main run ends.
            "answer": full}


def status_of(session_id: int, run) -> dict:
    """The answer to "what is the status?" for a live run — from the run's own
    record, no model call."""
    from aiforge_core.runtime import chat_interject, chat_status
    try:
        pending = len(chat_interject.peek_texts(session_id))
    except Exception:  # noqa: BLE001
        pending = 0
    try:
        tasks = [_view(c) for c in _children(session_id)]
    except Exception:  # noqa: BLE001
        tasks = []
    try:
        from aiforge_core.runtime import cmd_jobs
        jobs = cmd_jobs.for_session(session_id)
    except Exception:  # noqa: BLE001
        jobs = []
    try:
        from aiforge_core.runtime import handoff_store
        ho = handoff_store.view(session_id).get("handoff")
    except Exception:  # noqa: BLE001
        ho = None
    snap = chat_status.snapshot(run, pending_steers=pending, side_tasks=tasks,
                                jobs=jobs, handoff=ho,
                                leftovers=chat_status.leftover_jobs(session_id, jobs))
    return {"text": chat_status.render(snap), "snapshot": snap}


@router.get("/api/chat/sessions/{session_id}/status",
            responses={404: {"description": "Not found"}})
def chat_run_status(session_id: int) -> dict:
    """What the session's run is doing right now (no model involved)."""
    from aiforge_core.runtime import chat_runs, chat_store
    if not chat_store.get_session(session_id):
        raise HTTPException(404, f"session {session_id} not found")
    run = chat_runs.get(session_id)
    if run is None or run.done:
        text = "**Status** — nothing is running in this chat."
        try:
            from aiforge_core.runtime import chat_status as _cs
            left = _cs.leftover_text(_cs.leftover_jobs(session_id))
            if left:
                text = ("**Status** — no turn is running in this chat.\n" + left)
        except Exception:  # noqa: BLE001
            pass
        try:
            from aiforge_core.runtime import chat_status, handoff_store
            v = handoff_store.view(session_id)
            if v["unfinished"]:
                text += ("\nThe last turn ended unfinished"
                         f" ({v['handoff'].get('status')}). Say \"continue\" "
                         "and it picks up from this:\n"
                         + "\n".join(chat_status.handoff_lines(v["handoff"])))
        except Exception:  # noqa: BLE001
            pass
        return {"running": False, "text": text}
    return {"running": True, **status_of(session_id, run)}


@router.get("/api/chat/sessions/{session_id}/tasks",
            responses={404: {"description": "Not found"}})
def chat_side_tasks(session_id: int) -> dict:
    """The side tasks of a chat, oldest first, with their state."""
    from aiforge_core.runtime import chat_store
    sess = chat_store.get_session(session_id)
    if not sess:
        raise HTTPException(404, f"session {session_id} not found")
    # Also the catch-up after an API restart: nothing else would notice that a
    # task finished, or start one that was queued.
    _post_results(session_id)
    pump(session_id)
    return {"tasks": [_view(c) for c in _children(session_id)],
            "limit": parallel_limit(sess.get("role") or "chat"),
            "running": _is_running(session_id),
            "bg_running": _bg_running(session_id)}


def _bg_running(session_id: int) -> int:
    """How many background commands / watches of the chat are still going."""
    try:
        from aiforge_core.runtime import bg_work
        return len(bg_work._running_for(session_id))
    except Exception:  # noqa: BLE001
        return 0


def _role_of(session_id: int) -> str:
    try:
        from aiforge_core.runtime import chat_store
        return (chat_store.get_session(session_id) or {}).get("role") or "chat"
    except Exception:  # noqa: BLE001
        return "chat"


def _separate(session_id: int, text: str) -> bool:
    try:
        from aiforge_core.runtime import chat_side_router
        return chat_side_router.is_separate(session_id, text, _role_of(session_id))
    except Exception:  # noqa: BLE001 — unsure: the run reads it
        return False


def _late_event(text: str) -> dict:
    from aiforge_core.runtime import chat_steer
    return chat_steer.reply_event(text, chat_steer.LATE_AUTOSENT)


@router.post("/api/chat/sessions/{session_id}/side",
             responses={404: {"description": "Not found"}})
def chat_side_message(session_id: int, body: _SideBody) -> dict:
    """A message typed while this chat is busy. Returns what was done with it:
    ``{"action": "steer", …}`` folded into the running turn,
    ``{"action": "task", "task": …}`` started (or queued) as a side task, or
    ``{"action": "send"}`` when nothing is running and it is an ordinary turn."""
    from aiforge_core.runtime import chat_store
    if not chat_store.get_session(session_id):
        raise HTTPException(404, f"session {session_id} not found")
    want = body.as_ if body.as_ in ("task", "steer") else "auto"
    if want != "task" and not _is_running(session_id):
        return {"action": "send"}
    if want != "task":
        from aiforge_core.runtime import chat_runs, chat_status
        if chat_status.is_status_request(body.content):
            run = chat_runs.get(session_id)
            if run is not None and not run.done:
                out = status_of(session_id, run)
                # Into the run's stream and the turn's stored steps: a card
                # held only by the open page was gone when the turn ended.
                from aiforge_core.runtime import chat_steer
                # The question itself first: the user's own bubble in the
                # chat, the answer right under it.
                chat_runs.note(session_id, chat_steer.steer_event(body.content, routed="status"))
                noted = chat_runs.note(session_id, chat_steer.reply_event(
                    body.content, out["text"]))
                return {"action": "status", "noted": noted, **out}
    auto_side = False
    if want == "auto":
        want, by_default = _classify(body.content)
        if want == "steer" and by_default and _separate(session_id, body.content):
            # The router's call takes a moment: the run may have ended
            # meanwhile. Gone: the message is an ordinary turn. Ending (it
            # takes no more messages): the late path below starts the next
            # turn with it, as for any message typed as the run ends.
            from aiforge_core.runtime import chat_interject
            if not _is_running(session_id):
                return {"action": "send"}
            if not chat_interject.run_ended(session_id):
                # Nothing to do with the running work: its own agent, in
                # parallel, so the run is neither disturbed nor slowed down.
                want, auto_side = "task", True
    if want == "steer":
        from aiforge_core.runtime import chat_runs, chat_status

        from ._message import _SteerBody, chat_session_steer
        res = chat_session_steer(session_id, _SteerBody(content=body.content))
        if res.get("queued"):
            run = chat_runs.get(session_id)
            res["where"] = chat_status.waiting_on(run) if run is not None else ""
        if res.get("queued") or not res.get("unsupported"):
            return {"action": "steer", **res}
        from aiforge_core.runtime import chat_interject, chat_late_steers
        if chat_interject.run_ended(session_id) and chat_late_steers.enabled():
            # The run stopped reading messages a moment ago (it is saving its
            # answer): the message starts the next turn, not a side task.
            import threading
            threading.Thread(target=chat_late_steers.deliver,
                             args=(session_id, [body.content],
                                   chat_late_steers.run_opts(chat_runs.get(session_id))),
                             name="chat-late-message", daemon=True).start()
            ev = _late_event(body.content)
            # The run has answered, so note() keeps nothing now: show it live
            # at least (its next turn stores the message itself).
            if not chat_runs.note(session_id, ev):
                chat_runs.publish(session_id, ev)
            return {"action": "steer", "queued": True, "session_id": session_id,
                    "late": True, "text": ev["text"]}
        # This run cannot be steered (best-of-N): the message still deserves
        # an answer, so it runs beside it.
    task = create(session_id, body.content, body.mode, auto=auto_side)
    # Started beside the run, but typed in THIS chat: it shows here as the
    # user's bubble too, not only as a toast and a side task elsewhere.
    from aiforge_core.runtime import chat_runs, chat_steer
    chat_runs.note(session_id, chat_steer.steer_event(body.content, routed="task"))
    out = {"action": "task", "task": task}
    if auto_side:
        out["auto"] = True              # the router decided, not the user
        chat_runs.note(session_id, {
            "type": "thought", "role": "system",
            "text": "↗ separate from the running task — started as a side task "
                    "so this run is not disturbed"})
    if parallel_limit(_role_of(session_id)) <= 1:
        out["single_slot"] = True       # it waits for the running turn
    return out
