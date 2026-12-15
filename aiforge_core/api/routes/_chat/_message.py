"""Message, attach, stop, kill-all, steer, and approve endpoints."""
from __future__ import annotations

import json

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from typing import Literal

from pydantic import BaseModel, Field

from aiforge_core.api.routes._sse import sse_response
from aiforge_core.runtime.background import spawn as _spawn

from ._core import (
    _NEW_CHAT,
    _af_log,
    _default_cwd,
    router,
)
from ._history import (
    _chat_history_for_agent,
)
from ._prep import (
    _apply_edit_resend,
    _apply_provisional_title,
    _apply_resume_brief,
    _expand_slash_command,
    _gen_title,
    _rehome_context_workspace,
)
from ._producer import (
    _produce,
    _stream,
)
from ._routing import _first_team_turn
from ._sched_fold import (  # noqa: F401 — re-exported for callers and tests
    _cut_background_watches,
    _fold_into_scheduled_agent,
)


class _SessionMsgBody(BaseModel):
    content: str = Field(..., min_length=1)
    role: str | None = Field(None, description="override the session's model (archetype)")
    mode: str = Field("simple", description="'simple' (single agent) | 'plan' (read-only single agent) | 'team' (full ADK flow)")
    review_edits: bool = Field(False, description="Hold every file-mutating tool call for human Approve/Reject (with diff) before it lands, in simple/plan mode. Default OFF — file writes/patches auto-apply. Opt in per-request here, or globally with AIFORGE_CHAT_REVIEW_EDITS=1.")
    edit_from_message_id: int | None = Field(None, description="Edit-and-resend: truncate history at this user message (restoring the workspace to that turn's checkpoint) before running this new content")
    builder: str | None = Field(None, description="task builder charter: job|skill|workflow|rule — runs an interactive single-agent builder that ends by calling the matching finalize tool (bypasses the enhancer/team pipeline)")
    quick: bool = Field(False, description="Quick mode: one doer, a hard step cap (AIFORGE_CHAT_QUICK_STEPS, default 6) instead of an open-ended ReAct loop. For small asks — a rename, a one-line fix, a question — where the agent's own exploration costs more than the change.")
    persist: bool = Field(False, description="Keep going (big tasks): instead of stopping when it is stuck or out of step/time budget, the turn starts over from a fresh context with a handoff and keeps working on the goal. Bounded by AIFORGE_CHAT_PERSIST_RETRIES fresh starts (default 8) and AIFORGE_CHAT_PERSIST_MAX_S seconds (default 4 h).")
    single_agent: bool = Field(False, description="Execute with the one chat agent. An approved plan sets this so a build-shaped plan is not auto-escalated into the team pipeline.")
    context: Literal["one", "split"] | None = Field(None, description="How the chat holds its context: 'one' (one agent, one rolling context, kept across messages — the default) | 'split' (a multi-file build is split into subtasks, each in a fresh context). Unset: AIFORGE_CHAT_CONTEXT, else 'one'.")
    resume: bool | None = Field(None, description="Resume the previous STOPPED turn instead of redoing it: prepends a brief of what already landed and what is still pending. null = decide automatically (re-sending the same words after a stopped turn resumes); true = resume even though the wording changed; false = FORCE a clean rerun and ignore the partial work.")


@router.post("/api/chat/sessions/{session_id}/message", responses={404: {"description": "Not found"}, 409: {"description": "Conflict"}})
def chat_session_message(session_id: int, body: _SessionMsgBody) -> StreamingResponse:
    """Append a user message, run the full-FS coding agent over the whole
    session history (Claude-CLI-style: many tool steps, builds repos),
    stream every step as SSE, and persist the assistant reply + steps.
    Auto-titles a fresh session. The model is the session's role
    (model picker)."""
    return _message_turn(session_id, body)


def _message_turn(session_id: int, body: _SessionMsgBody,
                  wake: dict | None = None) -> StreamingResponse:
    """Start the turn. ``wake``: the harness starts it (``runtime/chat_wake``)
    to carry on after a command the earlier turn left running; the text is a
    harness note, so nothing reads it as the user's words."""
    from aiforge_core.runtime import chat_runs
    # One starter at a time per chat, from the check for a run in flight to
    # the start of the new one.
    with chat_runs.start_lock(session_id):
        return _message_turn_locked(session_id, body, wake)


def _message_turn_locked(session_id: int, body: _SessionMsgBody,
                         wake: dict | None) -> StreamingResponse:
    from aiforge_core.runtime import chat_store
    try:
        from aiforge_core.llm.interactive_gate import note_interactive
        note_interactive()
    except Exception:  # noqa: BLE001
        pass

    session = chat_store.get_session(session_id)
    if not session:
        raise HTTPException(404, f"session {session_id} not found")
    from aiforge_core.runtime import chat_keep_going
    chat_keep_going.set_for(session_id, bool(body.persist))

    # Reject an overlapping run for the same session (two tabs, or a reattach
    # racing a send). Letting a 2nd producer start would replace this session's
    # cancel/approve token, so the 1st run's Stop becomes a no-op and BOTH
    # producers persist a turn (duplicate/garbled history). The client already
    # guards on `busy`; this is the server-side backstop. Use /attach to watch
    # the in-flight run instead.
    from aiforge_core.runtime import chat_runs
    if chat_runs.is_running(session_id) and not chat_runs.settle(session_id):
        raise HTTPException(409, "a run is already in progress for this session "
                                 "— stop it or attach to it before sending again")
    # A scheduled agent owns this chat and no user turn is in flight. An
    # explicit stop ends it; an extra detail steers it. A question, a new
    # request, per-turn options, or a run that is already ending fall through
    # to a normal turn, so no message is swallowed.
    if wake is None:
        _cut_background_watches(session_id, body.content)
        folded = _fold_into_scheduled_agent(session_id, body.content, body)
        if folded is not None:
            return folded

    role = body.role or session.get("role") or "chat"
    if body.role and body.role != session.get("role"):
        chat_store.set_session_role(session_id, body.role)

    # Edit-and-resend: when the client edits an earlier user turn, restore the
    # workspace to that turn's checkpoint (so the re-run starts from the same
    # state the original did) and truncate the conversation at that message
    # before appending the edited content. Best-effort restore — a missing
    # checkpoint just means history truncation without a workspace rollback.
    _apply_edit_resend(session, session_id, body)
    # Custom slash commands (Claude Code / Cursor parity, LOCAL files only).
    # A leading "/<name> args" whose <name> matches a user-defined command file
    # (.aiforge/commands/<name>.md or .claude/commands/<name>.md) expands to that
    # markdown template with $ARGUMENTS/$1.. substituted. Do it HERE — before the
    # message is persisted, titled, folded into `history`, or read as `prompt` —
    # so ONE interception covers simple, plan AND team modes (all of them derive
    # their prompt from body.content / the persisted history downstream). A
    # non-command message, a "/" typo, or an unknown /name expands to None and is
    # left verbatim. The built-in /help (and /commands) needs no user file and is
    # answered inline without invoking the model. Fail-open: any error → raw text.
    _cmd_expanded, _cmd_help_text = _expand_slash_command(session, body)
    # Persist the run mode on the user turn so the UI can badge which mode each
    # turn/session ran in (was composer-only client state, never stored).
    _turn_mode = body.mode if body.mode in ("simple", "plan", "team") else "simple"
    # "Give me a plan for …" typed with the toggle on Simple is a plan turn:
    # read-only, ending in a plan to approve (see runtime/plan_request).
    # Never for a side task: its text starts with the parent chat's recent
    # messages, and a "plan" word in THEM turned a "create a config file"
    # task into a read-only 8-step plan turn that could not write anything.
    _plan_ask = wake is None and _turn_mode == "simple" and not session.get("parent_id") and (
        _asks_for_plan(body) or _answers_plan_question(session_id, body))
    if _plan_ask:
        _turn_mode = "plan"
    import time as _time
    _turn_t0 = _time.time()   # wall-clock start → per-turn duration (all 3 modes)
    _user_msg_id = chat_store.add_message(session_id, "user", body.content,
                                          mode=_turn_mode)
    # A target the message carries ("match this output: ```…```") is stored
    # verbatim now; the board seed reads the store (runtime/targets). A
    # temporary chat keeps nothing on disk, so it stores no target.
    try:
        from aiforge_core.runtime import chat_private as _cp_t
        from aiforge_core.runtime import targets as _targets
        if not _cp_t.is_temporary(session_id):
            _turn_no = sum(1 for r in chat_store.get_messages(session_id)
                           if r.get("role") == "user")
            _targets.capture(session_id, body.content, turn=_turn_no)
    except Exception as exc:  # noqa: BLE001 — never block the turn on target storage
        _af_log.warning("target capture failed: %s", exc)
    if wake is None:        # a wake note is the harness's text, not the user's
        _note_correction(session_id, body.content, session)
    # Provisional title now (instant), upgraded to a model-generated one after
    # the turn (see _produce). _fresh marks a still-unnamed session.
    _fresh_title = (session.get("title") or _NEW_CHAT) == _NEW_CHAT
    _apply_provisional_title(session_id, body, _fresh_title)

    # Fold each assistant turn's tool digest into history + keep did-work-but-
    # blank turns + merge same-role runs, so the agent remembers what it DID
    # (not just what it said) on follow-ups.
    _rows = chat_store.get_messages(session_id)
    history = _chat_history_for_agent(_rows)
    # The chat's own worktree when it has one (made on its first turn, see
    # _producer._ensure_chat_worktree); the project folder otherwise. The
    # session's `cwd` stays the project: that is the chat's identity.
    from aiforge_core.runtime import chat_worktree
    # Every mode (simple, plan, team) runs in that SAME worktree: one worktree
    # per chat for its whole life, whatever the mode switches.
    cwd = chat_worktree.workdir_of(session) \
        or session.get("cwd") or _default_cwd()
    from aiforge_core.runtime import chat_private
    _temporary = chat_private.is_temporary(session_id)
    # A temporary chat runs as one read-only agent (runtime/chat_private):
    # no team, no split into subtasks, no escalation.
    if _temporary:
        body.single_agent = True
        body.context = "one"
        body.builder = None         # builders save jobs/skills/rules
    team = body.mode == "team" and not _temporary
    agent_mode = "plan" if (body.mode == "plan" or _plan_ask) else "act"
    prompt = body.content.strip()

    # RESUME. A retry after a STOPPED turn used to re-run the request from
    # nothing: the agent re-read what it had read and re-wrote what it had
    # written, then usually died in the same place. The failed attempt's work
    # is on disk — this hands the model the inventory of it (what landed, what
    # is still pending, what it failed on) so the retry finishes the remainder
    # instead of repeating the whole job. Automatic when the same words are
    # re-sent (what the Retry button does); `resume: true` forces it when the
    # user rephrased. Empty string when the last turn finished normally, so a
    # normal follow-up is untouched.
    _resume_brief = _apply_resume_brief(_rows, prompt, cwd, body, history,
                                        session_id)
    # Context-keyed workspace: if this chat is about a durable context (a Jira
    # ticket key like PROJ-42, or a Confluence page) and the session is still on
    # an EPHEMERAL folder (the default/session-<id> scratch), switch its cwd to
    # the SHARED ~/.aiforge/work/<kind>/<key>/ folder — so that ticket's images,
    # pages and scratch persist across every session that touches it. A session
    # already pinned to a context or to a real repo the user chose is left as-is.
    if wake is None and not _temporary:
        cwd = _rehome_context_workspace(cwd, prompt, session_id)
    # A command this turn leaves running wakes the agent when it finishes —
    # for an ordinary turn only (runtime/chat_wake).
    from aiforge_core.runtime import chat_wake
    # (Not a side task: its answer is already posted to the parent chat.)
    if (not team and agent_mode == "act" and not body.builder
            and not session.get("parent_id") and not _temporary):
        import os as _os
        _review = bool(body.review_edits) or _os.environ.get(
            "AIFORGE_CHAT_REVIEW_EDITS", "0") in ("1", "true", "yes", "on")
        chat_wake.bind_turn(session_id, _user_msg_id, _wake_request(body.content, _rows), {
            "review_edits": _review, "context": body.context,
            "quick": bool(body.quick), "persist": bool(body.persist)}, woke_from=wake)
    else:
        chat_wake.unbind_turn(session_id)
    # A Team turn runs the team: the mode is the user's pick for this message
    # and no classifier downgrades it to the single agent.
    _auto_downgraded = False
    _parallel_team = False   # finalized in _produce(), once `team` is settled

    # Upgrade a freshly-named session to a concise MODEL-generated title,
    # CONCURRENTLY with the turn (a fast ~20-token call) so it neither blocks
    # the response nor lingers the stream. The client's post-turn session
    # refresh picks it up. Best-effort.
    if _fresh_title and not _temporary:
        _spawn(lambda: _gen_title(prompt, session_id), name="gen-title")

    from aiforge_core.runtime import chat_cancel
    _cancel_token = chat_cancel.start(session_id)
    # Steering is accepted in every mode: simple/plan drain mid-run steers in the
    # ReAct loop; parallel folds them into SPEC.md (stream_parallel_team) to guide
    # the remaining subtasks + reconcile. (Sequential team clears them at end.)
    from aiforge_core.runtime import chat_interject as _chat_interject
    _chat_interject.set_steerable(session_id, True)
    # Gap D — arm/disarm the pre-apply review gate for this run. Cleared on
    # chat_approve.finish() in every termination path (simple/parallel here,
    # team in chat_pipeline), so it never leaks into the next turn. The
    # actual set_review_edits() call is deferred to the top of `_produce()`
    # (needs the post-classify `team` value — see the auto-route note above).


    # Records which path the run actually took, so the persistence gate below
    # matches. ``driver`` is True ONLY once the sequential team ADK driver
    # (chat_pipeline) has been launched — it self-persists and owns the run's
    # lifetime. Every other path (simple/plan, parallel, best-of-N, OR a team
    # run that crashes in the pre-stream orchestrator before the driver starts)
    # persists + cleans up inline here.
    _path = {"parallel": False, "driver": False}


    # The PRODUCER runs on a background daemon thread and publishes every event
    # into the per-session run registry (chat_runs). It NO LONGER yields to the
    # HTTP response, so a client that navigates away (aborting the fetch) can't
    # kill the run — the thread runs to completion and persists the full turn.
    # The HTTP response (and any later /attach) just SUBSCRIBES and tails the
    # buffer. This is the same survive-the-disconnect pattern team mode already
    # used internally, now applied to every mode. (chat_runs imported above for
    # the is_running concurrency guard.)
    run = chat_runs.start(session_id)
    # This run's own cancel token (a kill-all and a new turn replace the one
    # held by session id) and how it was asked for (a message typed as it ends
    # starts its turn the same way: runtime/chat_late_steers).
    run.cancel_token = _cancel_token
    run.turn_opts = _turn_opts(body)
    import types as _types
    pc = _types.SimpleNamespace(
        _cmd_help_text=_cmd_help_text, body=body, history=history, cwd=cwd,
        role=role, session_id=session_id, _resume_brief=_resume_brief,
        _cmd_expanded=_cmd_expanded, prompt=prompt, _turn_t0=_turn_t0, team=team,
        _auto_downgraded=_auto_downgraded, _parallel_team=_parallel_team,
        _path=_path, agent_mode=agent_mode, _turn_mode=_turn_mode, run=run,
        _wake=wake is not None,
        _user_msg_id=_user_msg_id,
        _first_team_turn=bool(team and _first_team_turn(_rows, _user_msg_id)))

    _spawn(lambda: _produce(pc), name="chat-produce")


    return sse_response(_stream(pc), label=f"chat-session-{session_id}")


@router.get("/api/chat/sessions/{session_id}/attach")
def chat_session_attach(session_id: int) -> StreamingResponse:
    """Re-attach to an in-flight run after navigating back to the Chat view.

    Replays the run's buffered events (so the client rebuilds the live turn
    from the start — thoughts, tools, subtasks, the in-progress answer) and
    then tails live events to completion. If no run is in flight for this
    session, emits a single ``done`` immediately so the client knows there's
    nothing live to resume (and can just show the persisted history)."""
    from aiforge_core.runtime import chat_runs

    def _gen():
        # First event always tells the client whether there's a live run, so it
        # can decide to show progress (running) or just keep the persisted
        # history (not running) — no guessing from the event stream.
        run = chat_runs.get(session_id)
        running = bool(run and not run.done)
        _att = {"type": "attached", "running": running}
        if running and run is not None:
            _att["started_at"] = run.started_at   # epoch secs → true elapsed
        yield f"data: {json.dumps(_att)}\n\n"
        if not running or run is None:
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
            return
        q = run.subscribe()
        for ev in chat_runs.iter_subscription(run, q):
            yield f"data: {json.dumps(ev)}\n\n"

    return sse_response(_gen(), label=f"chat-attach-{session_id}")


@router.post("/api/chat/sessions/{session_id}/stop")
def chat_session_stop(session_id: int) -> dict:
    """Stop the in-flight chat run for this session — signals the agent
    loop / ADK pipeline to halt and kills any subprocess groups it
    spawned (builds, test runs). Idempotent."""
    from aiforge_core.runtime import chat_approve, chat_cancel
    # The run stops taking steps NOW; its processes then get Ctrl-C and a
    # moment, and only after that the instant kills below.
    chat_cancel.request(session_id)
    jobs_n = 0
    try:
        # FIRST, before the instant kills below: every process the chat
        # started (background ones, services, pane commands too) gets Ctrl-C
        # and a moment to shut down cleanly, then TERM, then KILL.
        from aiforge_core.runtime import cmd_jobs
        jobs_n = cmd_jobs.stop_session(session_id)
    except Exception:  # noqa: BLE001
        pass
    active = chat_cancel.cancel(session_id)
    chat_approve.cancel(session_id)   # unblock any pending approval gate
    bg_n = 0
    try:
        from aiforge_core.runtime import bg_work
        bg_n = bg_work.stop_session(session_id)
    except Exception:  # noqa: BLE001
        bg_n = 0
    bg_n = max(bg_n, jobs_n)
    try:
        from aiforge_core.jobs import scheduler as jobs_scheduler
        if jobs_scheduler.request_stop_session(session_id):
            active = True
    except Exception:  # noqa: BLE001
        pass
    try:
        from aiforge_core.runtime import handoff_store
        handoff_store.on_stop(session_id)     # Stop refreshes the saved handoff
    except Exception:  # noqa: BLE001
        pass
    side_n = 0
    try:
        # The side tasks the router split off this chat's messages are part
        # of what the user is stopping.
        from ._side_tasks import stop_auto
        side_n = stop_auto(session_id)
    except Exception:  # noqa: BLE001
        side_n = 0
    return {"stopped": bool(active or bg_n or side_n), "session_id": session_id}


@router.get("/api/chat/sessions/{session_id}/handoff",
            responses={404: {"description": "Not found"}})
def chat_session_handoff(session_id: int) -> dict:
    """What the agent knows about this chat's unfinished work (goal, what is
    verified done, what failed, last error, next step) — the saved handoff the
    next turn resumes from, or the live one while a run is going. No model."""
    from aiforge_core.runtime import chat_store, handoff_store
    if not chat_store.get_session(session_id):
        raise HTTPException(404, f"session {session_id} not found")
    return {"session_id": session_id, **handoff_store.view(session_id)}


@router.get("/api/chat/sessions/{session_id}/actions",
            responses={404: {"description": "Not found"}})
def chat_session_actions(session_id: int, failed_only: bool = False,
                         limit: int = 100) -> dict:
    """What this chat did and what it left behind: the action log (each tool
    action with its outcome, newest last) and the cleanup inventory (files,
    running commands, packages, containers, branches — what, where, how to
    undo). Built from the stored tool steps and the live job table. No model."""
    from aiforge_core.runtime import action_log, chat_store
    if not chat_store.get_session(session_id):
        raise HTTPException(404, f"session {session_id} not found")
    out = action_log.view(session_id, failed_only=failed_only, limit=limit)
    out.pop("ok", None)
    return {"session_id": session_id, **out}


@router.post("/api/chat/kill-all")
def chat_kill_all() -> dict:
    """Force-reset ALL in-flight chat state — the 'kill all' escape hatch.

    Recovers from a wedged run that left a session looking busy or made a new
    chat sit on 'waiting for another team run to finish' (the team run lock was
    held by a run that won't release it). Cancels every tracked run, clears the
    approval + steer gates, finishes every live-run buffer, and force-releases
    the team run-serialization lock. Idempotent and safe to hit any time."""
    from aiforge_core.runtime import (
        chat_approve,
        chat_cancel,
        chat_interject,
        chat_pipeline,
        chat_runs,
    )
    sessions = chat_cancel.cancel_all()
    for sid in sessions:
        chat_approve.cancel(sid)
        chat_approve.finish(sid)
        chat_interject.clear(sid)
        # NOTE: do NOT chat_cancel.finish(sid) here — that pops the cancel token
        # microseconds after cancel_all() set it, before the (slow, between-poll)
        # producer can observe it, so the run kept executing. Leave the token
        # SET; each run's own finally pops it once it has actually torn down.
    chat_runs.finish_all()
    try:
        from aiforge_core.runtime import bg_work
        bg_work.stop_all()
    except Exception:  # noqa: BLE001
        pass
    try:
        from aiforge_core.jobs import scheduler as jobs_scheduler
        jobs_scheduler.stop_all()
    except Exception:  # noqa: BLE001
        pass
    lock_freed = chat_pipeline.force_release_run_lock()
    return {"killed": sessions, "count": len(sessions),
            "team_lock_released": lock_freed}


def _stop_commands_for(session_id: int, text: str) -> int:
    try:
        from aiforge_core.runtime import cmd_jobs
        return cmd_jobs.stop_for_text(session_id, text)
    except Exception:  # noqa: BLE001 — a steer must still be queued
        return 0


def _asks_for_plan(body) -> bool:
    """A typed message that asks for a plan and not for the work. Never an
    approved plan being carried out, a resumed turn, or a builder interview."""
    if (getattr(body, "single_agent", False) or getattr(body, "resume", None)
            or getattr(body, "builder", None)):
        return False
    try:
        from aiforge_core.runtime import plan_request
        return plan_request.asks_for_plan_only(body.content)
    except Exception:  # noqa: BLE001 — unsure: the mode the user chose stands
        return False


def _answers_plan_question(session_id: int, body) -> bool:
    """The plan agent asked its one question and this message is the answer:
    the turn is still the plan. Without this the answer ("use Postgres") ran
    in act mode with the plan request in its history, and was carried out."""
    if (getattr(body, "single_agent", False) or getattr(body, "builder", None)
            or getattr(body, "resume", None)):
        return False
    try:
        from aiforge_core.runtime import chat_store, plan_request
        if not plan_request.enabled() \
                or plan_request.turns_plan_down(body.content):
            return False
        rows = chat_store.get_messages(session_id) or []
        user = next((m for m in reversed(rows) if m.get("role") == "user"), None)
        if not rows or rows[-1].get("role") != "assistant" or not user:
            return False
        asked = any(s.get("type") == "awaiting" or s.get("awaiting_input")
                    for s in (rows[-1].get("steps") or []) if isinstance(s, dict))
        return bool(asked and user.get("mode") == "plan")
    except Exception:  # noqa: BLE001 — unsure: the mode the user chose stands
        return False


class _SteerBody(BaseModel):
    content: str = Field(..., description="mid-run guidance to fold in")


@router.post("/api/chat/sessions/{session_id}/steer")
def chat_session_steer(session_id: int, body: _SteerBody) -> dict:
    """Inject a steer message into the IN-FLIGHT run for this session WITHOUT
    stopping it (Gap A — mid-run steering). The message is queued and folded
    into the agent's working context at its next safe step, so the agent
    adjusts course mid-run. No-op (queued:false) for blank content.

    Drained by: simple/plan's ReAct loop, the parallel-team subtask loop
    (folds into SPEC.md), and the sequential team ADK driver's Doer/Refiner
    before_model callback (chat_steer_callback). Only best-of-N never
    drains, so steering there would queue a message no loop ever reads —
    detect that and report it unsupported rather than falsely claiming the
    steer was queued."""
    from aiforge_core.runtime import chat_interject
    # Atomic test-and-set: push() itself checks steerability under its lock, so
    # there's no window between the check and the enqueue for a run-end clear()
    # to slip a stale steer into the next turn (CC3).
    queued = chat_interject.push(session_id, body.content, require_steerable=True)
    # "stop it" / "kill the build" ends the commands this run handed back to
    # the model now — not only when the agent next calls command_wait. Only
    # when the steer reached a run: a refused one (no run, blank, a run that
    # cannot be steered) must not kill anything behind the user's back.
    stopped = _stop_commands_for(session_id, body.content) if queued else 0
    if queued:
        # Stored here for every kind of run; the chat loop also stores it when
        # it drains the steer (whichever is first; the second is a no-op), so
        # its board item cannot be missed.
        _capture_steer_target(session_id, body.content)
        _note_correction(session_id, body.content, steer=True)
        out = {"queued": True, "session_id": session_id}
        if stopped:
            out["commands_stopped"] = stopped
        return out
    # Refused — distinguish blank content from a non-steerable (best-of-N) run.
    if not (body.content or "").strip():
        return {"queued": False, "session_id": session_id, "reason": "empty content"}
    return {"queued": False, "unsupported": True, "session_id": session_id,
            "reason": "steering not available for this run"}


def _note_correction(session_id: int, content: str, session=None, *,
                     steer: bool = False) -> None:
    """The user's message corrects the agent ("that's the wrong repo", "don't
    touch the tests"): keep it for the rest of the chat (runtime/chat_lessons)
    and hand it to project memory for later chats. It used to survive only
    as a 120-char "earlier ask" until the next condense or two."""
    try:
        from aiforge_core.runtime import chat_lessons, chat_store
        if not chat_lessons.enabled() or not chat_lessons.is_correction(content):
            return
        rows = chat_store.get_messages(session_id)
        said = ""
        for r in reversed(rows):
            if r.get("role") == "assistant" and str(r.get("content") or "").strip():
                said = str(r.get("content"))
                break
        if steer:
            said = ""       # it corrects the run in flight, not the last answer
        elif not said:
            return          # nothing was said yet: an instruction, not a correction
        turn = sum(1 for r in rows if r.get("role") == "user")
        entry = chat_lessons.note_correction(session_id, content, said, turn)
        if entry is None or not chat_lessons.is_strong_correction(content):
            return
        try:
            from aiforge_core.runtime import rule_capture
            sess = session if session is not None else chat_store.get_session(session_id)
            repo = rule_capture.repo_key((sess or {}).get("cwd") or "") or None
        except Exception:  # noqa: BLE001
            repo = None
        chat_lessons.remember_in_project(session_id, entry, repo)
    except Exception as exc:  # noqa: BLE001 — never block a turn on lessons
        _af_log.debug("correction not kept: %s", exc)


def _capture_steer_target(session_id: int, content: str) -> None:
    """A target pasted while the run works ("expected output: ```…```") is
    stored like one in a new message; the loop puts it on the board when it
    drains the steer. Before, it lived only in the steer text, cut to 300
    chars in the pinned task."""
    try:
        from aiforge_core.runtime import chat_private as _cp_t
        from aiforge_core.runtime import chat_store
        from aiforge_core.runtime import targets as _targets
        if _cp_t.is_temporary(session_id):
            return
        turn = sum(1 for r in chat_store.get_messages(session_id)
                   if r.get("role") == "user")
        _targets.capture(session_id, content, turn=turn)
    except Exception as exc:  # noqa: BLE001 — never block a steer on storage
        _af_log.warning("steer target capture failed: %s", exc)
        before = {r.get("id"): len(r.get("versions") or []) for r in _targets.list(session_id)}
        turn = sum(1 for r in chat_store.get_messages(session_id)
                   if r.get("role") == "user")
        rows = _targets.capture(session_id, content, turn=turn)
        # Only what this steer made: a new row, or a new version of one.
        return [(r.get("id"), before.get(r.get("id"))) for r in rows
                if before.get(r.get("id")) != len(r.get("versions") or [])]
    except Exception as exc:  # noqa: BLE001 — never block a steer on storage
        _af_log.warning("steer target capture failed: %s", exc)
        return []


class _ApproveBody(BaseModel):
    decision: str = Field(..., description="'approve' | 'reject'")
    id: int | None = Field(None, description="approval seq id echoed from the event")
    note: str | None = None


@router.post("/api/chat/sessions/{session_id}/approve")
def chat_session_approve(session_id: int, body: _ApproveBody) -> dict:
    """Resolve a pending approval gate (#1) — the chat run is blocked
    waiting for the user's Approve/Reject on a risky/ask-policy action."""
    from aiforge_core.runtime import chat_approve
    ok = chat_approve.resolve(session_id, body.decision, body.note or "", body.id)
    return {"resolved": ok, "decision": body.decision, "session_id": session_id}


def _wake_request(content: str, rows: list) -> str:
    """The request a command left running by this turn belongs to: the
    message, or — for a bare "continue" / "yes go on" — the request it
    continues (a later wake note quoting "continue" would say nothing)."""
    try:
        from aiforge_core.runtime import chat_resume
        from aiforge_core.runtime.chat_agent._turn import _goahead
        if chat_resume._CONTINUE_RE.match(chat_resume._txt(content)) or _goahead.is_go_ahead(content):
            return chat_resume._request_behind(rows[:-1]) or content
    except Exception:  # noqa: BLE001
        pass
    return content


def _start_wake_turn(session_id: int, text: str, ctx: dict) -> None:
    """A turn started by the harness (``runtime/chat_wake``): the same road a
    typed message takes, with the options of the turn it continues. The
    producer runs on its own thread, so the response is not read here; an
    open page attaches to the run."""
    opts = (ctx or {}).get("opts") or {}
    # single_agent: the note is not a request to size up for the team.
    body = _SessionMsgBody(content=text, context=opts.get("context"),
                           single_agent=True, quick=bool(opts.get("quick")),
                           persist=bool(opts.get("persist")))
    _message_turn(session_id, body, wake=ctx)


def _register_wake() -> None:
    from aiforge_core.runtime import chat_wake
    chat_wake.set_starter(_start_wake_turn)


_register_wake()


def _start_late_turn(session_id: int, text: str, opts) -> None:
    """A message typed while the last run was ending (runtime/chat_late_steers):
    it starts the next turn exactly as if it had been sent then — the mode and
    options of the run it was typed in, the chat's Keep going setting."""
    from aiforge_core.runtime import chat_keep_going
    opts = opts if isinstance(opts, dict) else {"mode": opts}
    mode = opts.get("mode") if opts.get("mode") in ("simple", "plan", "team") else "simple"
    extra = {k: opts[k] for k in _LATE_OPTS if opts.get(k) is not None}
    body = _SessionMsgBody(content=text, mode=mode,
                           persist=chat_keep_going.on(session_id), **extra)
    _message_turn(session_id, body)


#: Options of a run that a message typed as it ended carries into its turn.
_LATE_OPTS = ("role", "review_edits", "quick", "single_agent", "context")


def _turn_opts(body) -> dict:
    """The mode the user chose (not a plan auto-upgrade for one message) and
    the options a late message's turn repeats."""
    opts = {"mode": body.mode if body.mode in ("simple", "plan", "team") else "simple"}
    for k in _LATE_OPTS:
        v = getattr(body, k, None)
        if v not in (None, False, ""):
            opts[k] = v
    return opts


def _register_late() -> None:
    from aiforge_core.runtime import chat_late_steers
    chat_late_steers.set_starter(_start_late_turn)


_register_late()
