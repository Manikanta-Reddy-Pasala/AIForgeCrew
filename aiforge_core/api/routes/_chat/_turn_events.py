"""Consuming a turn's event stream: cleaning, routing, persisting,
and usage reporting."""
from __future__ import annotations

import logging
from dataclasses import dataclass

from aiforge_core.runtime.chat_event_slim import slim_event

_af_log = logging.getLogger("aiforge.chat")

from ._core import (
    _PRODUCE_SEM,
)
from ._history import (
    _chat_learn_writeback,
    _chat_summarize_session,
)

_TERMINAL_SUBTASK = {"done", "failed", "skipped", "won", "planned"}


def _drive_produce_stream(_events, st: dict, steps: list, run, session_id,
                          turn_t0, turn_mode, clog, emit) -> None:
    """Consume the producer's event stream: clean + route + publish each event,
    honour a mid-stream Stop (coercing in-flight subtasks to a terminal state so
    nothing reloads stuck — "planned" is a settled never-run plan state, left
    alone), then emit the settled usage line, persist the subtask panel, and
    guarantee exactly one terminal ``done``. Own try/except so a stream error
    still surfaces error+done and the caller's finally persists what accumulated.
    """
    from aiforge_core.runtime import chat_cancel
    st["emitted_done"] = False
    try:
        _consume_produce_events(_events, st, steps, run, session_id, turn_t0,
                                turn_mode, clog, emit, chat_cancel)
        _publish_final_usage(run, session_id, steps)
        if not st.get("awaiting"):       # waiting for the user: still going on
            _settle_task_list(st, run, session_id)
        _close_goals(st, session_id, chat_cancel, steps, turn_mode)
        if st["subtasks"]:
            steps.insert(0, {"type": "subtasks", "items": st["subtasks"]})
        # The UI unblocks on a terminal `done`; a cancelled parallel/best-of-N run
        # breaks before its synthesized one, so guarantee exactly one here when
        # none was forwarded (non-cancel paths emit their own — don't double).
        if not st["emitted_done"]:
            run.publish({"type": "done"})
            st["emitted_done"] = True
    except Exception as exc:  # noqa: BLE001
        run.publish({"type": "error", "text": str(exc)})
        try:        # the stream broke: the goals stay open
            from aiforge_core.runtime import chat_goals
            chat_goals.finish_turn(session_id, completed=False)
        except Exception:  # noqa: BLE001
            pass
        try:        # the stream broke: the list still must not look busy
            _settle_task_list(st, run, session_id)
            if st["subtasks"] and not any(
                    isinstance(s, dict) and s.get("type") == "subtasks"
                    for s in steps):
                steps.insert(0, {"type": "subtasks", "items": st["subtasks"]})
        except Exception:  # noqa: BLE001
            pass
        run.publish({"type": "done"})


#: A task that is neither finished nor going on: the turn ended first.
LEFT = "left"


def _close_goals(st: dict, session_id, chat_cancel, steps=(),
                 turn_mode: str = "") -> None:
    """A turn that ended with an answer, all its tasks closed, closes the
    goals it worked on; a stopped, waiting or half-done one leaves them open
    for the next message (runtime/chat_goals). A plan turn only planned."""
    try:
        from aiforge_core.runtime import chat_goals
        left = any(r.get("status") in (LEFT, "failed")
                   for r in st.get("subtasks") or [])
        left = left or turn_mode == "plan" or any(
            isinstance(s, dict) and s.get("type") == "stopped" for s in steps or ())
        final = str(st.get("final_text") or "").strip()
        # "(stopped: hit the time budget…)", "⚠ …": the turn gave up, the
        # goal is not reached — nor when the answer itself says so at its end.
        from ._side_tasks import _gave_up
        completed = (not st.get("awaiting") and not left and bool(final)
                     and not _gave_up(final)
                     and not chat_cancel.is_cancelled(session_id))
        chat_goals.finish_turn(session_id, completed=completed)
    except Exception:  # noqa: BLE001 — never break a turn's end over goals
        pass


def _settle_task_list(st: dict, run, session_id=None) -> None:
    """The turn is over: no task is "pending" or "running" any more. One the
    run did not close is shown as not done — a list that still looked busy
    after the answer read as work going on. ("planned" is a settled state.)"""
    left = []
    for row in st.get("subtasks") or []:
        if row.get("status") in ("pending", "running"):
            row["status"] = LEFT
            left.append(f"{row.get('slug')}: {row.get('title') or row.get('goal') or ''}")
            run.publish({"type": "subtask_update", "slug": row.get("slug"),
                         "status": LEFT})
    if left:
        from aiforge_core.runtime import chat_decisions
        chat_decisions.record(session_id, "Turn ended with tasks not done — "
                              + "; ".join(left), by="harness", kind="left")


def _consume_produce_events(_events, st, steps, run, session_id, turn_t0,
                            turn_mode, clog, emit, chat_cancel) -> None:
    """Clean + route + publish each producer event, breaking on a mid-stream Stop
    (coercing in-flight subtasks to a terminal state so nothing reloads stuck).
    "planned" is a settled, never-run plan-mode state — NOT in-flight, left."""
    from aiforge_core.runtime.chat_turn_save import TurnSaver
    from aiforge_core.runtime import chat_private
    saver = TurnSaver(None if chat_private.is_temporary(session_id) else session_id,
                      turn_mode)
    for ev in _events():
        ev = _clean_and_log_produce_event(ev, session_id, turn_t0, turn_mode,
                                          clog, emit)
        if ev is None:
            continue
        if ev.get("type") == "done":
            ask = _resume_ask_event(st, session_id)
            if ask is not None:
                _route_produce_event(ask, st, steps)
                run.publish(ask)
        _route_produce_event(ev, st, steps)
        run.publish(ev)
        saver.maybe_save(steps, st["subtasks"])
        if chat_cancel.is_cancelled(session_id):
            for row in st["subtasks"]:
                if row.get("status") not in _TERMINAL_SUBTASK:
                    row["status"] = "failed"
            break


def _mirror_event_to_log(ev, session_id, clog, emit):
    from aiforge_core.runtime import chat_private
    if chat_private.is_temporary(session_id):
        return              # a temporary chat's words go to no log
    _mirror_event_to_log_(ev, session_id, clog, emit)


def _mirror_event_to_log_(ev, session_id, clog, emit):
    """Mirror a substantive producer event (thought/tool/message/error) into the observability NDJSON. Best-effort."""
    if clog is not None and emit is not None and \
            ev.get("type") in ("thought", "tool", "message", "error"):
        try:
            emit(clog, ev["type"], session=session_id, name=ev.get("name"),
                 text=(ev.get("text") or "")[:200],
                 tool_ok=(ev.get("result") or {}).get("ok")
                 if isinstance(ev.get("result"), dict) else None)
        except Exception:  # noqa: BLE001
            pass


def _clean_and_log_produce_event(ev, session_id, turn_t0, turn_mode, clog, emit):
    """Sanitise + timestamp + log-mirror one producer event. Returns the event
    (possibly rewritten) or None to DROP it.

    Never surface leaked protocol scaffolding: a local model in native-FC mode
    sometimes emits a fumbled tool call as plain content ("ARGS_JSON: {}", a bare
    "ACTION:"). Strip marker-only noise from a non-ASK message; if nothing real
    remains, drop it so it neither streams nor persists as the answer. Stamp the
    terminal event's server-authoritative wall-clock and mirror substantive
    events into the observability NDJSON."""
    import time as _time
    if ev.get("type") == "message" and not ev.get("awaiting_input"):
        from aiforge_core.runtime.chat_agent._prompt import _strip_protocol_noise
        clean = _strip_protocol_noise(ev.get("text") or "")
        if not clean:
            return None
        if clean != ev.get("text"):
            ev = {**ev, "text": clean}
    if ev.get("type") == "done" and "elapsed_s" not in ev:
        ev = {**ev, "elapsed_s": round(_time.time() - turn_t0, 2),
              "mode": turn_mode}
    _mirror_event_to_log(ev, session_id, clog, emit)
    return ev


def _resume_ask_event(st: dict, session_id) -> "dict | None":
    """At the turn's end (its ``done``): a question answered while earlier
    work is unfinished ends by asking whether to continue that work, and the
    chat waits for the reply — the run does not drift back into it on its own.

    Decided by the turn's own handoff recorder, still live at ``done``: the
    turn was seeded as a question (``ask_resume``) and leaves the record
    unfinished (no edit, still offered) — the same test its ``finish`` runs
    a moment later. The answer is sent again, last, with the ask under it."""
    if session_id is None or st.get("awaiting") or not st.get("final_text"):
        return None
    try:
        from aiforge_core.runtime import handoff, handoff_store
        with handoff_store._LIVE_LOCK:
            rec = handoff_store._LIVE.get(session_id)
        if rec is None or not rec.prior.get("ask_resume") or not rec._left_untouched():
            return None
        return {"type": "message", "text": st["final_text"] + handoff.resume_ask(rec.prior.get("goal")),
                "awaiting_input": True}
    except Exception:  # noqa: BLE001 — the answer stands as it is
        return None


def _route_produce_event(ev, st: dict, steps: list) -> None:
    """Route one cleaned producer event into the turn accumulators. A plain
    message becomes the persisted ``final_text``; a supplementary message /
    thought / tool / error / changes / stopped marker / plan_ready / captured pill
    is persisted as a step; subtasks/subtask_update maintain the live panel.
    ("stopped" is a MARKER not a rendered step — it tells Retry there is work on
    disk to resume; dropped, the resume silently never happens.)"""
    etype = ev.get("type")
    if etype == "message" and not ev.get("supplementary"):
        st["final_text"] = ev.get("text", "")
        st["awaiting"] = bool(ev.get("awaiting_input"))
    elif (etype == "message" and ev.get("supplementary")
          or etype in ("thought", "tool", "error", "changes", "stopped",
                       "plan_ready", "captured", "recipe_offer", "scope_net",
                       "turn_evidence")):
        steps.append(slim_event(ev))
    elif etype == "subtasks":
        # A whole-list event carries no evidence: keep what each item had.
        had = {r.get("slug"): r.get("evidence") for r in st["subtasks"]
               if r.get("evidence")}
        st["subtasks"] = [dict(r) for r in (ev.get("items") or [])]
        for row in st["subtasks"]:
            if row.get("slug") in had and row.get("status") in ("done", "failed"):
                row.setdefault("evidence", had[row["slug"]])
    elif etype == "subtask_update":
        for row in st["subtasks"]:
            if row.get("slug") == ev.get("slug"):
                row["status"] = ev.get("status")
                if ev.get("evidence"):
                    row["evidence"] = ev["evidence"]
                elif ev.get("status") not in ("done", "failed"):
                    row.pop("evidence", None)     # opened again
    if etype == "done":
        st["emitted_done"] = True


@dataclass(frozen=True)
class _TurnResetContext:
    """The per-turn meter boundary + session/repo-root contextvar tokens, bound
    at turn start and reset together at turn end. Bundled so the producer's
    finally forwards ONE handle instead of five loose tokens that always travel
    as a unit."""
    meter: object
    meter_token: object
    reqctx: object
    sess_token: object
    repo_token: object


def _reset_turn_context(ctx: _TurnResetContext) -> None:
    """Reset the per-turn meter boundary + the session/repo-root contextvars.
    Each soft-fails independently."""
    try:
        if ctx.meter is not None:
            ctx.meter.reset_turn(ctx.meter_token)
    except Exception:  # noqa: BLE001
        pass
    try:
        ctx.reqctx.reset_session_id(ctx.sess_token)
    except Exception:  # noqa: BLE001
        pass
    try:
        ctx.reqctx.reset_repo_root(ctx.repo_token)
    except Exception:  # noqa: BLE001
        pass


def _keep_side_replies(session_id, steps: list, cancelled, run=None) -> None:
    """What was said beside the run goes into the turn's stored steps: the
    answers given while it worked, and a line for a message that arrived too
    late for any step to read.

    The run stops taking messages and takes the unread ones in ONE step
    (``chat_late_steers.close_run``): a message accepted between a drain and
    a later clear used to be dropped unseen. Unread messages of a finished run
    start the next turn, the way this run was started; a stopped run keeps
    their change to the chat's goals ("continue" must not forget them)."""
    try:
        from aiforge_core.runtime import chat_late_steers, chat_runs
        chat_runs.place_notes(session_id, steps)
        ev = chat_late_steers.close_run(session_id, bool(cancelled),
                                        chat_late_steers.run_opts(run))
        if ev is not None:
            steps.append(ev)
            chat_runs.publish(session_id, ev)     # a no-op once the run is done
    except Exception as exc:  # noqa: BLE001 — never blocks saving the turn
        _af_log.warning("side replies not kept (session %s): %s", session_id, exc)


def _owns_session(session_id, run) -> bool:
    """``run`` is still the session's current run. After a kill-all a new turn
    of the chat may have started: the old producer, winding down, must not
    finish or clear that turn's cancel/approve/steer state."""
    if run is None:
        return True
    from aiforge_core.runtime import chat_runs
    current = chat_runs.get(session_id)
    return current is None or current is run


def _persist_produce_turn(session_id, cwd, prompt, final_text, steps, awaiting,
                          team, path, turn_mode, turn_t0, cancelled,
                          run=None) -> None:
    """Finish the session's cancel/approve/steer gates, persist the turn, and
    kick the simple/plan memory writebacks (skipping cancelled turns and the
    parallel-team path, whose own runners cover it)."""
    import time as _time

    from aiforge_core.runtime import chat_approve, chat_cancel, chat_interject, chat_persist
    if _owns_session(session_id, run):
        chat_cancel.finish(session_id)
        _keep_side_replies(session_id, steps, cancelled, run)
        chat_interject.clear(session_id)   # no stale steers next turn
        chat_approve.finish(session_id)
    else:
        chat_cancel.finish_if_owner(session_id, getattr(run, "cancel_token", None))
    chat_persist.persist_turn(
        session_id=session_id, cwd=cwd, prompt=prompt, final_text=final_text,
        steps=steps, team=(team or path["parallel"]), cancelled=cancelled,
        awaiting=awaiting, mode=turn_mode, duration_s=_time.time() - turn_t0)
    # A chat that works in its own worktree: its edits become a commit on its
    # branch, so they are there to merge (and never lost with the folder).
    try:
        from aiforge_core.runtime import chat_worktree
        chat_worktree.seal_for_session(session_id, prompt, steps=steps,
                                       final_text=final_text or "")
    except Exception as exc:  # noqa: BLE001
        _af_log.warning("chat worktree seal failed (session %s): %s", session_id, exc)
    # (A wake turn starts from a harness note with command output in it:
    # nothing of the user's to learn from.)
    from aiforge_core.runtime import chat_wake as _chat_wake
    if not cancelled and not team and not path["parallel"] and not _chat_wake.is_wake(prompt):
        from functools import partial as _partial

        from aiforge_core.runtime import background as _bg
        # Single-chat (simple/plan) memory writeback on daemon threads — the team
        # pipeline runs a Learner node itself; the inline path never did, so chat
        # work never reached long-term memory. The boundary-gated per-session
        # summary refreshes cross-session recall's graph copy every N turns.
        # Bound to the chat: it runs on the chat's own model (config/chat_models).
        from aiforge_core.runtime.request_context import bound_to
        _bg.spawn(bound_to(session_id, _partial(
            _chat_learn_writeback, cwd, prompt, final_text, steps, session_id)),
            name="chat-learn")
        _bg.spawn(bound_to(session_id, _partial(_chat_summarize_session, cwd,
                                                session_id)),
                  name="chat-summarize")


def _finalize_produce_turn(session_id, cwd, prompt, final_text, steps, awaiting,
                           team, path, _turn_mode, _turn_t0, _reset_ctx, run,
                           _awake_release) -> None:
    """The producer's finally: emit the turn-outcome Langfuse score, reset the
    meter/session/repo-root state, and (for every mode EXCEPT the team driver,
    which self-persists on its own thread) finish the cancel/approve/steer gates,
    persist the turn and kick the simple/plan memory writebacks. Then wake
    subscribers and release the keep-awake + producer-slot holds. Every side
    channel soft-fails — the finally must never break a turn."""
    from aiforge_core.runtime import chat_cancel
    # Capture cancellation BEFORE finishing the token (finish pops
    # it, after which is_cancelled always reads False).
    cancelled = chat_cancel.is_cancelled(session_id)
    # Emit one turn-outcome score per run so the Langfuse Scores view
    # populates (0.0 stopped, 1.0 completed), tagged to this session.
    # Side-channel: soft-fails, never affects the turn. Runs for every
    # mode (this finally is hit inline for simple/plan/parallel and for
    # a team run whether or not the ADK driver launched).
    try:
        from aiforge_core.integrations import langfuse_adapter as _lf
        from aiforge_core.runtime import chat_private as _cpv
        if _lf.enabled() and not _cpv.is_temporary(session_id):
            _lf.record_score(
                name="turn_completed",
                value=0.0 if cancelled else 1.0,
                session_id=session_id,
                comment="cancelled" if cancelled else "completed",
                metadata={"mode": _turn_mode})
    except Exception:  # noqa: BLE001 — tracing must never break a turn
        pass
    _reset_turn_context(_reset_ctx)
    # TEAM mode: the background driver owns the run's lifetime AND its
    # persistence (chat_pipeline._drive) — it survives a client
    # disconnect and holds the real final answer, so we must NOT
    # persist a partial here (and finishing the token here would
    # orphan a still-running ADK run on Stop). SIMPLE mode runs inline
    # in this producer thread, so finish + persist here.
    # Parallel team mode is a self-contained generator (not the
    # background ADK driver), so persist it inline like simple mode.
    # The sequential fallback uses the team driver, which self-persists.
    # Gate on whether that driver actually LAUNCHED — a team run that
    # crashes in the pre-stream orchestrator (enhance/architect/
    # decompose) never starts the driver, so it must clean up here too.
    # TEAM mode: the background driver owns the run lifetime AND persistence
    # (chat_pipeline._drive) — it survives a client disconnect and holds the real
    # answer, so we must NOT persist a partial here (finishing the token would
    # also orphan a still-running ADK run on Stop). SIMPLE/plan run inline here;
    # parallel-team is a self-contained generator, so both persist inline. Gate
    # on whether the driver actually LAUNCHED — a team run that crashes in the
    # pre-stream orchestrator never starts it and must clean up here too.
    if path["driver"]:
        # The driver thread carries the run from here; this producer thread
        # ending is expected and must not read as a dead run.
        run.worker = None
    else:
        try:
            _persist_produce_turn(session_id, cwd, prompt, final_text, steps,
                                  awaiting, team, path, _turn_mode, _turn_t0,
                                  cancelled, run)
        except Exception as exc:  # noqa: BLE001
            # A failed save used to skip run.finish() below: the run stayed
            # "running" forever, the chat stayed busy and every new message
            # got a 409. Say what happened and still close the run.
            _af_log.warning("chat turn persist failed (session %s): %s",
                            session_id, exc)
            try:
                run.publish({"type": "error",
                             "text": f"The answer could not be saved: {exc}"})
            except Exception:  # noqa: BLE001
                pass
    # The turn ended here (or its driver owns persistence): the crash copy
    # must not come back as a second, "interrupted" answer.
    try:
        from aiforge_core.runtime.chat_turn_save import TurnSaver
        TurnSaver(session_id).discard()
    except Exception:  # noqa: BLE001
        pass
    # Wake every subscriber (this stream + any /attach) and close THIS
    # run object (not by session id — a newer turn for the same session
    # may have already replaced it in the registry). Done LAST so a
    # re-attach during persistence still tails live.
    #
    # …except when the team driver owns the run: it is still working on a
    # background thread here, and finishing its run made the box look IDLE for
    # the rest of the turn — the idle compactor then folded memory mid-run
    # (LLM calls and rate-limit budget) while the team was still calling tools.
    # chat_pipeline._drive_teardown finishes it, in the driver's own finally,
    # so a crash still wakes every subscriber.
    # The turn is over: a command a later run of another kind leaves running
    # in this chat (a scheduled agent) is not this turn's (runtime/chat_wake;
    # what this turn left running already carries its own copy).
    try:
        from aiforge_core.runtime import chat_wake
        chat_wake.unbind_turn(session_id)
    except Exception:  # noqa: BLE001
        pass
    if not path["driver"]:
        run.finish()
    elif path.get("handed_off") or path.get("pipeline_returned"):
        # (pipeline_returned: the driver finished the run already in its own
        # teardown — or never ran one, and nothing else would end it.)
        # The driver persisted the turn and handed it back once the answer was
        # out; only its Learner still runs (under the team run lock), so end
        # the run now that the answer and `done` are published.
        run.finish()
    try:
        _awake_release()
    except Exception:  # noqa: BLE001 — power policy never fails a turn
        pass
    try:
        _PRODUCE_SEM.release()
    except (ValueError, RuntimeError):   # never over-release
        pass


def _usage_step_text(calls: dict) -> str:
    """The persisted ``⚡ N LLM requests`` line. Failed attempts are NAMED in the
    same line (12 requests of which 7 failed is a retry storm; a bare "12" reads
    thorough), and tokens-written sits next to the count (40 one-line steps and
    one 6000-token essay are both "41 requests")."""
    failed = int(calls.get("turn_failed") or 0)
    out_tok = int(calls.get("turn_tokens_out") or 0)
    if out_tok >= 1000:
        tok_txt = f", {out_tok / 1000:.1f}k tokens written"
    elif out_tok:
        tok_txt = f", {out_tok} tokens written"
    else:
        tok_txt = ""
    noun = "request" if calls["turn"] == 1 else "requests"
    return (f"⚡ {calls['turn']} LLM {noun} for this message "
            f"({calls['session']} in this chat"
            + (f", {failed} failed" if failed else "") + tok_txt + ")")


def _publish_final_usage(run, session_id, steps: list) -> None:
    """Publish + persist the SETTLED per-turn LLM request/token count. The in-loop
    ``usage`` events fire BEFORE each model call, so the last one under-reports by
    the answer's own call (plus retries); this emits the true numbers once the run
    is over. Also persisted as a step — the live badge dies with liveTurn a few
    hundred ms later and usage events aren't persisted, so without this the number
    the user is left looking at is gone from any reload. Failed attempts are named
    in the same line (a retry storm reads like a thorough turn otherwise) and
    tokens-written sits next to the count (40 one-line steps and one 6000-token
    essay are both "41 requests"). Metering must never break a turn."""
    # FINAL request count. The in-loop `usage` events fire BEFORE each
    # model call, so the last one always under-reports by at least the
    # answer's own call (plus any retry it needed). Emit the settled
    # numbers once the run is over, so the count the user is left
    # looking at is the true one.
    try:
        from aiforge_core.llm import call_meter as _cm
        _calls = _cm.snapshot(session_id)
        run.publish({"type": "usage", "llm_turn": _calls["turn"],
                     "llm_session": _calls["session"],
                     "llm_per_min": _calls["per_minute"],
                     "llm_turn_failed": _calls.get("turn_failed", 0),
                     "llm_failed_per_min":
                         _calls.get("failed_per_minute", 0),
                     "llm_turn_tokens_out":
                         _calls.get("turn_tokens_out", 0),
                     "final": True})
        # …and PERSIST it as a step. The live badge dies with liveTurn
        # a few hundred ms later (loadSession + setLiveTurn(null)), and
        # usage events are not persisted — so without this the settled
        # number the user is meant to be left looking at is gone from
        # the transcript and from any later reload.
        if _calls["turn"]:
            steps.append({"type": "thought", "role": "system",
                          "text": _usage_step_text(_calls)})
    except Exception:  # noqa: BLE001 — metering must never break a turn
        pass
