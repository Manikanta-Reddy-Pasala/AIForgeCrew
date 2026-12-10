"""The team run's turn bookkeeping: its subtask panel, session binding, queue
tail, final answer, the hand-off before the Learner, the persisted turn when it
stops early or falls back, and the event loop the driver thread runs on."""
from __future__ import annotations

import logging
import os
import queue
import time
from collections.abc import Callable

from .chat_pipeline_events import _guard_edit_claim, _team_change_events

log = logging.getLogger(__name__)


def _dur(started_at: "float | None") -> "float | None":
    """Per-turn wall-clock seconds since ``started_at`` (None → unknown)."""
    return round(time.time() - started_at, 2) if started_at else None


_SENTINEL = object()
# The driver posted the answer and persisted the turn; only the Learner is still
# running. Ends the client's tail like the sentinel does (see _hand_off_turn).
_HANDED_OFF = object()


def _finalize_subtasks(items: list[dict] | None, run_ok: bool,
                       cancelled: bool) -> list[dict]:
    """Reconcile the Planner's subtask panel to the run outcome.

    The chat (sequential team) pipeline shows a Planner-decomposed task
    list but the Doer executes it in one pass — there's no per-subtask
    completion signal, so without this the panel sits at "0/N pending"
    after the run reports complete. Mutates each item's status in place
    (the same dicts are persisted in ``steps`` → reload agrees) and
    returns the matching ``subtask_update`` events to stream live.

    done on a clean finish; failed on error / user-stop.
    """
    if not items:
        return []
    status = "done" if (run_ok and not cancelled) else "failed"
    out: list[dict] = []
    for it in items:
        it["status"] = status
        out.append({"type": "subtask_update",
                    "slug": it.get("slug"), "status": status})
    return out


async def _team_final_state(svc, session) -> dict:
    """The ADK session state at run end, {} on any error."""
    try:
        sess = await svc.get_session(app_name="aiforge-chat", user_id="chat",
                                     session_id=session.id)
        return dict(sess.state or {})
    except Exception:
        return {}


def _promote_team_answer(by_role: dict, st: dict, final: str,
                         enhancer_blocked) -> str:
    """The conversational answer. Learner/validator/refiner emit JSON verdicts,
    not prose, and run AFTER the Doer — so never let them win. ``doer_outcome``
    is the key the Doer actually writes (native + the local text_doer
    FunctionNode, which emits no ADK "doer"-authored events, so on a LOCAL
    endpoint the answer used to fall through to the Researcher or a bare
    "Done.")."""
    if enhancer_blocked:
        return (f"I need more detail before I can build this — {enhancer_blocked}. "
                f"Could you say what to build/change and where?")
    return (readable_outcome(by_role.get("doer"))
            or readable_outcome(st.get("doer_outcome"))
            or by_role.get("researcher") or final or "Done.")


def readable_outcome(value) -> str:
    """The Doer's closing JSON (``{file_diffs, compile_status, test_status,
    turn_log}``) as a reply a person can read: its one-line log, the files,
    the check states. That JSON is the contract the next stage reads; live, a
    Team run that worked answered the user with it verbatim. Any other text is
    returned unchanged."""
    import json
    data = value
    if isinstance(value, str):
        body = value.strip()
        if body.startswith("```"):
            body = body.strip("`").strip()
            body = body[4:].strip() if body.lower().startswith("json") else body
        if not (body.startswith("{") and body.endswith("}")):
            return value
        try:
            data = json.loads(body)
        except ValueError:
            return value
    if not isinstance(data, dict) or not ({"turn_log", "file_diffs"} & set(data)):
        return value if isinstance(value, str) else ""
    lines = [str(data.get("turn_log") or "").strip()]
    paths = [str(f["path"]) for f in data.get("file_diffs") or []
             if isinstance(f, dict) and f.get("path")]
    if paths:
        lines.append("Files changed: " + ", ".join(f"`{p}`" for p in paths[:20]))
    checks = [f"{label} {data[key]}" for key, label in
              (("compile_status", "build"), ("test_status", "tests"))
              if data.get(key) and str(data[key]).lower() != "skipped"]
    if checks:
        lines.append("Checks: " + ", ".join(checks) + ".")
    if data.get("blocker"):
        lines.append(f"Blocked: {data['blocker']}")
    return "\n\n".join(ln for ln in lines if ln) or (
        value if isinstance(value, str) else "")


# The team graph's stages, in run order, and the state key each leaves behind
# (for a stage whose text never reached ``by_role``).
_STAGES = (("triage", "triage_verdict"), ("enhancer", "enhanced_body"),
           ("researcher", "research_brief_md"), ("planner", "plan_md"),
           ("verifier", "verifier_verdict"), ("doer", "doer_outcome"))


def _recovery_enabled() -> bool:
    """AIFORGE_TEAM_DOER_RECOVERY=0 ends a team run that never reached its Doer
    with the honest "nothing was implemented" message instead of running the
    Doer on the plan."""
    return os.environ.get("AIFORGE_TEAM_DOER_RECOVERY", "1").strip().lower() \
        not in ("0", "false", "no", "off")


def _doer_ran(by_role: dict, st: dict) -> bool:
    return bool(by_role.get("doer") or st.get("doer_outcome"))


def _stage_reached(by_role: dict, st: dict) -> str:
    """The last pipeline stage that produced output ("" when none did)."""
    reached = ""
    for role, key in _STAGES:
        if by_role.get(role) or st.get(key):
            reached = role
    return reached


def _stalled_before_doer(by_role, st, enhancer_blocked, raw_prompt) -> bool:
    """A run for a request that asked for CHANGES that ended with no Doer: only
    research/triage/planning text exists. Promoting it (the Researcher's brief
    "for the Planner") presented a plan as the finished work."""
    if enhancer_blocked or _doer_ran(by_role, st):
        return False
    from .chat_router import wants_changes
    return wants_changes(raw_prompt or "")


def _recovery_brief(raw_prompt: str, by_role: dict, st: dict, stage: str) -> str:
    """What the Doer is handed when the team stopped before it: the request, and
    whatever the earlier stages worked out, labelled as input rather than output."""
    parts = [raw_prompt.strip(), "",
             "---",
             f"[The team's earlier stages ({stage or 'none'}) ended before the "
             "implementation step ran, so NOTHING has been changed yet. Do the "
             "work now: edit the files and run the checks. Do not write a plan, "
             "a review or a brief — those are input, not the deliverable. If "
             "you truly find nothing to change, say so with the evidence.]"]
    for label, text in (("Plan", st.get("plan_md") or by_role.get("planner")),
                        ("Research notes",
                         st.get("research_brief_md")
                         or by_role.get("researcher")),
                        ("Restated request",
                         st.get("enhanced_body") or by_role.get("enhancer"))):
        text = str(text or "").strip()
        if text:
            parts += ["", f"{label} from the earlier stages:", text[:6000]]
    return "\n".join(parts)


def _run_doer_on_plan(q, steps, cwd, session_id, brief: str) -> str:
    """Run the single agent (writable) on the brief, streaming its events into
    the turn. Returns its final message ("" if it produced none)."""
    from .chat_agent import run_chat_agent
    final = ""
    for ev in run_chat_agent([{"role": "user", "content": brief}], cwd=cwd,
                             session_id=session_id, mode="act"):
        if ev.get("type") == "done":
            continue
        _extra = ev.get("type") == "message" and ev.get("supplementary")
        if ev.get("type") == "message" and not _extra:
            final = ev.get("text") or final
        if ev.get("type") in ("thought", "tool", "error") or _extra:
            steps.append(ev)
        q.put(ev)
    return final


def _no_implementation_message(stage: str, reason: str, plan: str,
                               attempted: bool, agent_text: str) -> str:
    """The plain closing message for a run that changed nothing. Starts with
    "(stopped" — the marker chat_persist reads, so Retry resumes the turn."""
    where = (f"the {stage} stage" if stage else "its first stage")
    lines = [f"(stopped) Nothing was implemented. The team run ended after "
             f"{where} and never reached the step that edits files"
             + (f": {reason}" if reason else
                " (no error was reported; check the run's log for the cause)")
             + "."]
    if attempted:
        lines.append("I then ran the implementation step directly on the plan, "
                     "and it also made no file changes"
                     + (f". It said: {agent_text.strip()[:1500]}"
                        if agent_text.strip() else "."))
    lines.append('Send "retry" to continue from here.')
    if plan.strip():
        lines += ["", "What the earlier stages produced (a plan/notes, NOT the "
                      "finished work):", plan.strip()[:3000]]
    return "\n".join(lines)


async def _compute_team_outcome(svc, session, by_role, final, enhancer_blocked,
                                cwd, seq_start_sha, *, raw_prompt="", q=None,
                                steps=None, session_id=None, reason="",
                                recover=True, only_if_stalled=False):
    """``(message, change_events, ok)`` for a team run. ``ok`` is False when the
    request wanted changes and none were made. With ``only_if_stalled``, None
    unless the run ended with no Doer (the caller has its own answer otherwise).

    A run that ended with no Doer is never answered with the Researcher's or
    Planner's text. With ``recover`` the Doer is run on the plan first (the
    stage that failed is not retried from scratch: its output is the input);
    whatever happens, the closing message names the stage it stopped at."""
    import asyncio
    st = await _team_final_state(svc, session)
    try:
        from aiforge_core.runtime import handoff_store
        handoff_store.note_team_state(session_id, st)
    except Exception:  # noqa: BLE001
        pass
    if not _stalled_before_doer(by_role, st, enhancer_blocked, raw_prompt):
        if only_if_stalled:
            return None
        msg = _promote_team_answer(by_role, st, final, enhancer_blocked)
        change_events = _team_change_events(cwd, seq_start_sha, enhancer_blocked)
        msg = _guard_edit_claim(msg, cwd, seq_start_sha, enhancer_blocked,
                                change_events)
        return msg, change_events, True
    stage = _stage_reached(by_role, st)
    agent_text, attempted = "", False
    if recover and q is not None and _recovery_enabled():
        attempted = True
        q.put({"type": "thought", "role": "system",
               "text": (f"The team run ended after the {stage or 'first'} stage "
                        "without editing any file"
                        + (f" ({reason})" if reason else "")
                        + ". Running the implementation step on the plan now "
                          "instead of stopping.")})
        try:
            agent_text = await asyncio.to_thread(
                _run_doer_on_plan, q, steps if steps is not None else [], cwd,
                session_id, _recovery_brief(raw_prompt, by_role, st, stage))
        except Exception as exc:  # noqa: BLE001 — report it, never raise
            log.warning("team doer recovery failed: %s", exc)
            reason = reason or f"the recovery step failed: {exc}"
    change_events = _team_change_events(cwd, seq_start_sha, None)
    if not seq_start_sha and attempted and agent_text.strip():
        return agent_text, [], True      # no git baseline: cannot diff, trust it
    if change_events:
        msg = agent_text or "Done."
        return _guard_edit_claim(msg, cwd, seq_start_sha, None,
                                 change_events), change_events, True
    plan = str(st.get("plan_md") or by_role.get("planner") or "")
    return (_no_implementation_message(stage, reason, plan, attempted,
                                       agent_text), [], False)


async def _compute_team_answer(svc, session, by_role, final, enhancer_blocked,
                               cwd, seq_start_sha) -> "tuple[str, list]":
    """The final answer text + change events for a team run. The Changes diff is
    computed BEFORE surfacing the answer so the claim-vs-reality guard can
    cross-check an "applied fixes" claim against the ACTUAL diff."""
    msg, change_events, _ok = await _compute_team_outcome(
        svc, session, by_role, final, enhancer_blocked, cwd, seq_start_sha)
    return msg, change_events


def _bind_team_session(session_id, q) -> None:
    """Bind this driver thread to ``session_id`` so Stop can cancel it, attach an
    interactive approver + mark the run steerable, and expose the session to the
    Doer's subtask_update tool + the request meter (env AND thread contextvar —
    the env var is process-global and never cleared, so it can't be trusted for
    metering; the driver runs in a bare Thread that inherits no context)."""
    from aiforge_core.runtime import chat_cancel
    chat_cancel.set_active(session_id)
    if session_id is None:
        return
    # This driver reads its own run's cancel token, not whichever a later turn
    # of the chat registered after a kill-all.
    from aiforge_core.runtime import chat_runs
    chat_cancel.bind(session_id, getattr(chat_runs.get(session_id), "cancel_token", None))
    # A wait for a model that is down (llm/model_wait) shows in the team chat.
    from aiforge_core.llm import model_wait
    model_wait.bind_status_sink(lambda st: q.put(
        {"type": "thought", "role": "system", "text": st.get("text", "")}))
    from aiforge_core.runtime import chat_approve, chat_interject
    from aiforge_core.runtime import request_context as _rc
    chat_approve.set_emitter(session_id, q.put)
    chat_interject.set_steerable(session_id, True)
    os.environ["AIFORGE_CURRENT_SESSION"] = str(session_id)
    _rc.set_session_id(session_id)
    from aiforge_core.llm import request_health as _rh
    _rh.bind_turn()                 # the turn's stall budget starts here


def _close_turn(session_id, cwd, raw_prompt, final_text, steps, sub_items,
                run_ok, started_at, q, chat_run=None) -> None:
    """Reconcile the subtask panel to the outcome, persist the turn and clear
    the session's approver/cancel/steer state — the latter only while this
    turn's ``chat_run`` is still the session's current run (after a kill-all a
    new turn may own those gates)."""
    from aiforge_core.runtime import chat_cancel
    cancelled = bool(session_id is not None
                     and chat_cancel.is_cancelled(session_id))
    # Reconcile the subtask panel (done on a clean finish, failed on error/stop)
    # — emit live updates AND mutate the persisted item dicts (same objects in
    # `steps`) so a reload shows the same.
    for ev in _finalize_subtasks(sub_items, run_ok, cancelled):
        q.put(ev)
    if session_id is not None:
        try:
            from aiforge_core.runtime import handoff_store
            handoff_store.close_team_turn(session_id, raw_prompt, sub_items,
                                          run_ok, cancelled)
        except Exception:  # noqa: BLE001
            pass
        from aiforge_core.runtime import chat_runs as _runs
        own = chat_run is None or _runs.get(session_id) is chat_run
        try:
            # What was said beside the run (a status answer, the reply to a
            # mid-run message) is stored with the turn.
            if own:
                steps.extend(_runs.take_notes(session_id))
        except Exception:  # noqa: BLE001
            pass
        if own:
            _take_late_messages(session_id, cancelled, chat_run, steps, q.put)
        try:
            from aiforge_core.runtime import chat_persist
            chat_persist.persist_turn(
                session_id=session_id, cwd=cwd, prompt=raw_prompt,
                final_text=final_text, steps=steps, team=True,
                cancelled=cancelled, awaiting=False, mode="team",
                duration_s=_dur(started_at))
        except Exception:  # noqa: BLE001
            pass
        from aiforge_core.runtime import chat_approve, chat_interject, chat_runs
        if chat_run is not None and chat_runs.get(session_id) is not chat_run:
            return
        chat_approve.clear_emitter(session_id)
        chat_approve.finish(session_id)
        chat_cancel.finish(session_id)
        # Closed (and its unread messages taken) above; this only catches a
        # path that never got there, so nothing queued leaks into the next turn.
        chat_interject.clear(session_id)


def _take_late_messages(session_id, cancelled, chat_run, steps, emit) -> None:
    """The run stops taking messages and takes the ones no step read, in one
    step: they start the next turn (runtime/chat_late_steers) and the reply
    saying so is stored with this turn and shown. Clearing them unread lost a
    message typed while the team run was finishing, without a word."""
    try:
        from aiforge_core.runtime import chat_late_steers, chat_runs
        run = chat_run if chat_run is not None else chat_runs.get(session_id)
        ev = chat_late_steers.close_run(session_id, cancelled,
                                        chat_late_steers.run_opts(run))
        if ev is not None:
            steps.append(ev)
            emit(ev)
    except Exception as exc:  # noqa: BLE001 — never blocks saving the turn
        log.warning("late messages not kept (session %s): %s", session_id, exc)


def _hand_off_turn(q, session_id, cwd, raw_prompt, final_text, steps,
                   sub_items, started_at, chat_run=None) -> None:
    """Close the turn while the Learner still runs. The answer is already on
    the queue: reconcile, persist and clear exactly as the teardown would, then
    end the client's tail. The producer finishes the chat run once it has
    published the answer and ``done``, so the UI settles and a follow-up is
    accepted with this answer in its history. The Learner runs on holding the
    team run lock (a team follow-up waits for it) and persists its facts; the
    teardown then only releases the lock.

    The caller marks the run handed off BEFORE calling this, and the marker is
    posted even if closing raises: the turn is persisted at most once, never
    again by the teardown."""
    try:
        _close_turn(session_id, cwd, raw_prompt, final_text, steps, sub_items,
                    True, started_at, q, chat_run)
    finally:
        q.put(_HANDED_OFF)


def _answer_ready(event) -> bool:
    """True when ``event`` means the answer is final: the validator gate routed
    ``done`` (the Learner is next), or the Learner itself spoke. The Learner
    distils facts for memory; nothing it says reaches the answer
    (:func:`_promote_team_answer`)."""
    from .graph_pipeline import ROUTE_DONE
    if getattr(event, "author", None) == "learner":
        return True
    path = getattr(getattr(event, "node_info", None), "path", None) or ""
    node = str(path).rsplit("/", 1)[-1].split("@", 1)[0]
    if node == "learner":
        return True
    route = getattr(getattr(event, "actions", None), "route", None)
    return node == "validator_gate" and route == ROUTE_DONE


def _persist_stop_before_start(session_id, cwd, raw_prompt, started_at) -> None:
    """Persist a stopped turn for a Stop that landed while WAITING on the run
    lock — the api _produce finally skips persistence for the team path
    (``_path["driver"]`` is already set), so without this a Stop-before-start
    leaves the user msg with NO assistant turn on reload."""
    from aiforge_core.runtime import chat_approve, chat_cancel
    chat_approve.clear_emitter(session_id)
    chat_approve.finish(session_id)
    try:
        from aiforge_core.runtime import chat_persist
        chat_persist.persist_turn(
            session_id=session_id, cwd=cwd, prompt=raw_prompt,
            final_text="(stopped before the run started)", steps=[], team=True,
            cancelled=True, awaiting=False, mode="team",
            duration_s=_dur(started_at))
    except Exception:  # noqa: BLE001
        pass
    chat_cancel.finish(session_id)


def _tail_team_queue(q, flags: dict):
    """Yield events off the team run's queue until the sentinel (or the
    hand-off), tracking errored/stopped/saw_real/handed_off in ``flags``. A
    10s ``get`` timeout emits a ``ping`` heartbeat — a slow local model can
    leave minute-long gaps and without periodic output the SSE connection idles
    and the browser/proxy drops it."""
    while True:
        try:
            item = q.get(timeout=10)
        except queue.Empty:
            yield {"type": "ping"}
            continue
        if item is _SENTINEL:
            return
        if item is _HANDED_OFF:
            flags["handed_off"] = True
            return
        if item.get("type") == "error":
            flags["errored"] = True
            if item.get("stopped"):
                flags["stopped"] = True
        else:
            flags["saw_real"] = True
        yield item


def _persist_fallback_turn(session_id, cwd, raw_prompt, fb_final, fb_steps,
                           started_at) -> None:
    """Persist the fallback agent's turn (team _gen skips persistence for team)
    and finish the session's cancel/approve/steer state so nothing leaks into the
    next turn."""
    from aiforge_core.runtime import chat_cancel as _cc
    from aiforge_core.runtime import chat_persist
    cancelled_fb = _cc.is_cancelled(session_id)
    try:        # what was said beside the run is stored with the turn
        from aiforge_core.runtime import chat_runs
        fb_steps = [*fb_steps, *chat_runs.take_notes(session_id)]
    except Exception:  # noqa: BLE001
        pass
    late: list = []
    _take_late_messages(session_id, cancelled_fb, None, late, lambda ev: None)
    fb_steps = [*fb_steps, *late]
    chat_persist.persist_turn(
        session_id=session_id, cwd=cwd, prompt=raw_prompt, final_text=fb_final,
        steps=fb_steps, team=False, cancelled=cancelled_fb, awaiting=False,
        mode="team", duration_s=_dur(started_at))
    _cc.finish(session_id)
    from aiforge_core.runtime import chat_approve as _ca
    from aiforge_core.runtime import chat_interject as _ci
    _ca.finish(session_id)          # a fallback torn down mid-approval would
    _ci.clear(session_id)           # otherwise leak _PENDING/_REVIEW for next turn
    return late[0] if late else None


def _run_pipeline_fallback(raw_prompt, cwd, session_id, started_at):
    """Run the lightweight single agent as a fallback and yield its events. The
    fallback agent doesn't persist itself, so its answer is persisted here so it
    survives a reload. Best-effort — a fallback failure just ends the stream."""
    try:
        from aiforge_core.runtime import chat_cancel as _cc

        from .chat_agent import run_chat_agent
        if session_id is not None:
            # re-arm so Stop can halt the fallback (and this thread reads it)
            _cc.bind(session_id, _cc.start(session_id))
        yield {"type": "agent", "role": "fallback",
               "text": "(pipeline unavailable — using the lightweight agent)"}
        fb_final = ""
        fb_steps: list[dict] = []
        for ev in run_chat_agent([{"role": "user", "content": raw_prompt}],
                                 cwd=cwd, session_id=session_id):
            _extra = ev.get("type") == "message" and ev.get("supplementary")
            if ev.get("type") == "message" and not _extra:
                fb_final = ev.get("text", "")
            elif ev.get("type") in ("thought", "tool", "error") or _extra:
                fb_steps.append(ev)
            if ev.get("type") != "done":
                yield ev
        if session_id is not None:
            late = _persist_fallback_turn(session_id, cwd, raw_prompt, fb_final,
                                          fb_steps, started_at)
            if late is not None:
                yield late          # the reply to a message typed as it ended
    except Exception:
        pass


async def _close_team_run(agen, runner) -> None:
    """ADK-native stop: aclose() the run generator (cancels the in-flight agent +
    all its sub-agents) and close the runner. Both best-effort."""
    try:
        await agen.aclose()
    except Exception:  # noqa: BLE001
        pass
    try:
        await runner.close()
    except Exception:  # noqa: BLE001
        pass


def _emit_steer_acks(session_id, chat_interject, q) -> None:
    """Surface a "📌 Got your message" ack for any queued steer (Gap A): the
    Doer/Refiner's before_model callback already folded it into its next model
    call — this just mirrors the ack the simple loop shows, polled once per
    event since the callback has no direct handle to this queue."""
    if session_id is None:
        return
    from aiforge_core.runtime import chat_steer
    for applied in chat_interject.pop_applied(session_id):
        q.put(chat_steer.applied_event(applied))
        # The user's own message, as in the simple loop: shown on the right
        # and stored with the turn.
        steer = chat_steer.steer_event(applied)
        q.put(steer)
        try:        # a team turn stores its notes, not this queue (see _close_turn)
            from aiforge_core.runtime import chat_runs
            chat_runs.note(session_id, steer, publish=False)
        except Exception:  # noqa: BLE001
            pass
        reply = chat_steer.reply_event(applied, chat_steer.TEAM_REPLY)
        q.put(reply)
        try:        # kept for the stored turn (see _close_turn)
            from aiforge_core.runtime import chat_runs
            chat_runs.note(session_id, reply, publish=False)
        except Exception:  # noqa: BLE001
            pass


def _turn_epoch():
    """The request meter's turn epoch bound in THIS context (the producer's), or
    None. The driver runs on a bare thread that inherits no context."""
    try:
        from aiforge_core.llm import call_meter
        return call_meter._TURN_EPOCH.get()
    except Exception:  # noqa: BLE001 — metering never breaks a turn
        return None


def _bind_turn_epoch(epoch) -> None:
    """Stamp the driver thread with its turn's epoch, so its LLM calls — the
    Learner's too, which outlive the turn after a hand-off — bill to this turn
    and never to the session's next one."""
    if epoch is None:
        return
    try:
        from aiforge_core.llm import call_meter
        call_meter.bind_turn((None, epoch))
    except Exception:  # noqa: BLE001
        pass


def _run_async_in_thread(coro_factory: Callable) -> None:
    import asyncio
    loop = asyncio.new_event_loop()

    def _quiet_handler(loop, context):  # noqa: ANN001
        # Swallow litellm LoggingWorker noise (CancelledError / TimeoutError
        # / "task was destroyed") that asyncio would otherwise print to
        # stderr when we tear the loop down. Surface anything else.
        msg = str(context.get("message", "")) + str(context.get("exception", ""))
        if "LoggingWorker" in msg or "logging_worker" in repr(context.get("future", "")):
            return
        exc = context.get("exception")
        if isinstance(exc, (asyncio.CancelledError, TimeoutError)):
            return
        loop.default_exception_handler(context)

    try:
        asyncio.set_event_loop(loop)
        loop.set_exception_handler(_quiet_handler)
        loop.run_until_complete(coro_factory())
    finally:
        # Drain leftover background tasks (litellm's LoggingWorker etc.)
        # BEFORE closing — otherwise abruptly closing the loop cancels them
        # mid-flight and spams "Task exception was never retrieved" /
        # "task_done() called too many times".
        try:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:  # noqa: BLE001
            pass
        try:
            loop.close()
        except Exception:  # noqa: BLE001
            pass


def _team_plugins() -> list:
    """The ticket driver's plugins: its context filter (keeps a long team run
    inside the model's window — team chat replayed every event on every call)
    plus the perf observer and the phantom-tool guard. Falls back to those
    two alone."""
    try:
        from .adk_runner._pipeline import _build_context_plugins
        plugins = _build_context_plugins()
        if plugins:
            return plugins
    except Exception:  # noqa: BLE001 — resilience is best-effort
        pass
    try:
        from .adk_runner._pipeline import _phantom_tool_guard
        return _phantom_tool_guard()
    except Exception:  # noqa: BLE001
        return []


def _team_deadline_s() -> float:
    """The wall clock for one team turn: ``AIFORGE_CHAT_TEAM_DEADLINE_S``,
    default the ticket pipeline's own deadline — which is OFF (0) by default:
    a healthy team run is not killed for being long. Faults are caught by the
    detectors that fire on a real problem (LLM stream stall, loop guards, the
    LLM-call cap, the shell's output-idle kill). 0 disables."""
    raw = os.environ.get("AIFORGE_CHAT_TEAM_DEADLINE_S", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    try:
        from .adk_runner._verdict import _pipeline_deadline_s
        return float(_pipeline_deadline_s())
    except Exception:  # noqa: BLE001
        return 0.0


_NO_EVENT = object()     # the run ended
_TIMED_OUT = object()    # the Learner ran past its budget after the answer


def _learner_budget_s() -> float:
    """How long the Learner may keep running after the answer went out. It
    still holds the team lock and nobody can Stop it any more (the turn is
    over), so a hung model call would block every team run until the team
    deadline. Default 180 s."""
    try:
        return max(1.0, float(os.environ.get("AIFORGE_LEARNER_AFTER_ANSWER_S", "180")))
    except (TypeError, ValueError):
        return 180.0


async def _next_event(it, deadline):
    """The run's next event, ``_NO_EVENT`` when it has ended, or
    ``_TIMED_OUT`` when it ran past ``deadline`` (a ``time.monotonic()``
    value; None waits as long as it takes)."""
    import asyncio
    try:
        if deadline is None:
            return await it.__anext__()
        return await asyncio.wait_for(it.__anext__(),
                                      max(0.0, deadline - time.monotonic()))
    except StopAsyncIteration:
        return _NO_EVENT
    except TimeoutError:
        log.warning("team learner still running %.0f s after the answer — "
                    "closing it so the team lock is released", _learner_budget_s())
        return _TIMED_OUT


def _repo_net_halted(session_id) -> bool:
    """A command changed the user's checkout and team_repo_net paused the
    run: the driver stops the agents at its next event check."""
    try:
        from aiforge_core.runtime import team_repo_net
        return team_repo_net.halted_session(session_id)
    except Exception:  # noqa: BLE001
        return False
