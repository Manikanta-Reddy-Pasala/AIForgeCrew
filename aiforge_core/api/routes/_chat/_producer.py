"""The per-turn producer: builds the event stream and runs it in the
background, with its turn-setup helpers (logger, request meter,
stale-notes notice)."""
from __future__ import annotations

import re

import json
import os

from . import _capture_bg, _overlap, _team_route
from ._core import (
    _PRODUCE_SEM,
    _af_log,
)
from ._prep import (
    _auto_checkpoint,
    _with_resume,
)
from ._routing import (
    _decide_chat_route,
    _plan_mode_route,
    _recipe_pass,
    _rule_capture_pass,
    _should_skip_enhance,
)
from ._stages import (
    _commit_simple_baseline,
    _dispatch_agent_route,
    _early_route_events,
    _enhance_prompt,
    _fold_enriched_history,
    _post_run_events,
    _prelude_notices,
    _single_agent_events,
)
from ._turn_events import (
    _drive_produce_stream,
    _finalize_produce_turn,
    _TurnResetContext,
)


def _setup_chat_logger():
    """The shared "chat" observability logger + its emit fn, so the Logs "chat"
    tab tails one file. Returns ``(clog, emit)`` — ``(None, None)`` if the
    observability module is unavailable. (Don't stash a per-session ticket on the
    process-wide singleton — concurrent sessions would clobber it; the caller
    stamps ``session`` per emit.)"""
    try:
        from aiforge_core.observability.logging import emit, get_logger
        return get_logger("chat"), emit
    except Exception:  # noqa: BLE001
        return None, None


def _bind_turn_meter(session_id):
    """Bind THE per-turn request-meter boundary here (not inside the ReAct loop):
    the enhancer / team-downgrade classifier / capture probes below are requests
    THIS message caused, and team mode never enters run_chat_agent at all — a
    reset in the loop left its per-turn number cumulative for the session.
    Returns ``(meter, meter_token)``; metering must never break a turn."""
    try:
        from aiforge_core.llm import call_meter as _meter
        return _meter, _meter.bind_turn(_meter.turn_reset(session_id))
    except Exception:  # noqa: BLE001
        return None, None


def _note_staleness_notice(cwd, session_id=None):
    """Staleness auto-curation: a session bound to a jira/confluence context
    folder re-verifies that note when it crosses AIFORGE_NOTE_STALE_HOURS. The
    pre-check is cheap + network-free; the curation re-fetches the source so it
    is HARD time-boxed — a dead Jira must never stall the turn. Yields a curator
    thought ONLY when something actually drifted. FAILS OPEN."""
    try:
        from aiforge_core.runtime import note_curator as _nc
        _stale_note = _nc.stale_note_path(cwd)
        if _stale_note:
            import concurrent.futures as _ncf
            _cres = None
            _nex = _ncf.ThreadPoolExecutor(max_workers=1)
            try:
                from aiforge_core.runtime.run_interrupt import STOPPED, wait_future
                _nbudget = float(os.environ.get(
                    "AIFORGE_NOTE_CURATE_BUDGET_S", "10"))
                import contextvars as _cv

                from aiforge_core.llm import model_wait
                _cres = wait_future(
                    _nex.submit(_cv.copy_context().run,
                                model_wait.side_call(_nc.curate_note),
                                _stale_note), _nbudget, session_id)
                if _cres is STOPPED:
                    _cres = None
            except Exception as _nexc:  # noqa: BLE001 — timeout/any → skip
                _af_log.debug("note curation timed out/failed: %s", _nexc)
            finally:
                _nex.shutdown(wait=False)
            # Visible only when something actually drifted — a silent
            # freshness bump shouldn't add chat noise.
            if _cres and _cres.get("ok") and _cres.get("changes"):
                yield {"type": "thought", "role": "curator",
                       "text": ("Auto-curated stale note "
                                f"{os.path.basename(_stale_note)}: "
                                + "; ".join(_cres["changes"]))}
    except Exception as _nexc2:  # noqa: BLE001 — must never break a turn
        _af_log.debug("note staleness pass skipped: %s", _nexc2)


def _without_resume_blocks(text: str) -> str:
    """``text`` without the handoff / resume blocks the route appended."""
    for mark in ("\n\n---\n[HANDOFF", "\n\n---\n[RESUME"):
        i = text.find(mark)
        if i >= 0:
            text = text[:i]
    return text


def _settle_early_exit(pc, answer: str) -> None:
    """The goal pass answered the turn itself: no agent ran, so what a run
    would leave behind is put right here — the working transcript carries
    this exchange, and a handoff record seeded as "running" goes back to
    what it was."""
    try:
        from aiforge_core.runtime import chat_transcript
        chat_transcript.add_exchange(pc.session_id, pc.history, answer)
    except Exception:  # noqa: BLE001
        pass
    try:
        from aiforge_core.runtime import handoff_store
        h = handoff_store.load(pc.session_id)
        if h and h.get("status") == "running":
            handoff_store.save(pc.session_id, {**h, "status": h.get("was") or "interrupted"})
    except Exception:  # noqa: BLE001
        pass


#: A bare no to "continue the earlier work?": "no problem, go ahead" or "no,
#: but fix the tests" is not one (it goes to the agent as a message).
_SAYS_NO = re.compile(
    r"^\W*(?:no|nope|nah|no thanks|no thank you|not now|drop it|drop that|leave it|skip it|"
    r"cancel|cancel it|forget it|never ?mind|stop|stop it|don['\u2019]?t continue|do not continue|"
    r"no,?\s*(?:drop|leave|skip|cancel|forget|stop)\s+(?:it|that))"
    r"(?:[\s,.!]+(?:thanks|thank you|please))?\W*$", re.I)


def _resume_answer(pc, rows) -> "str | None":
    """The reply to the harness's "continue the earlier work?" (handoff
    .resume_ask) under the last answer: "no" drops that work — every open
    goal and the saved handoff — and the harness says so; no agent runs.
    "yes" goes on as a normal "continue" (the handoff resumes)."""
    from aiforge_core.runtime import handoff
    last = next((r for r in reversed(rows[:-1]) if r.get("role") == "assistant"), None)
    if not last or handoff.RESUME_ASK_MARK not in str(last.get("content") or "")[-800:]:
        return None
    if not _SAYS_NO.match((pc.prompt or "").strip()):
        return None
    from aiforge_core.runtime import chat_goals, handoff_store
    h = handoff_store.load(pc.session_id) or {}
    try:
        gone = chat_goals.drop_open(pc.session_id, like=h.get("goal") or "")
    except Exception as exc:  # noqa: BLE001 — the handoff still goes
        _af_log.debug("drop goals skipped: %s", exc)
        gone = []
    handoff_store.clear(pc.session_id)
    pc._resume_brief = ""
    what = (h.get("goal") or (gone[0] if gone else "") or "").strip()
    what = (what[:200] + "…") if len(what) > 200 else what
    return ("Okay — I will not continue it" + (f": {what}" if what else "") +
            ". It is dropped; tell me what to do next.")


def _goal_pass(pc, gctx):
    """Bring the chat's goals in line with this turn's message; a question
    for the user ends the turn waiting on the answer."""
    try:
        from aiforge_core.runtime import chat_store
        reply = _resume_answer(pc, chat_store.get_messages(pc.session_id))
    except Exception as exc:  # noqa: BLE001
        _af_log.debug("resume answer skipped: %s", exc)
        reply = None
    if reply:
        _settle_early_exit(pc, reply)
        yield {"type": "message", "text": reply}
        yield {"type": "done"}
        gctx["done"] = True
        return
    try:
        from aiforge_core.runtime import chat_goals, chat_runs, chat_store
        from aiforge_core.runtime.chat_agent._native_prompt import is_plan_execution
        if not chat_goals.enabled() or is_plan_execution(pc.prompt):
            return
        rows = chat_store.get_messages(pc.session_id)
        said = ""
        for r in reversed(rows[:-1]):
            if r.get("role") == "assistant" and str(r.get("content") or "").strip():
                said = str(r["content"])
                break
        if chat_goals.goals(pc.session_id)["goals"]:
            chat_runs.set_phase(pc.session_id, "working out the goal")
        out = chat_goals.on_message(
            pc.session_id, pc.prompt, role=pc.role, said=said,
            turn=sum(1 for r in rows if r.get("role") == "user"))
    except Exception as exc:  # noqa: BLE001 — the turn goes on without goals
        _af_log.debug("goal pass skipped: %s", exc)
        return
    if out.get("question"):
        _settle_early_exit(pc, out["question"])
        yield {"type": "message", "text": out["question"], "awaiting_input": True}
        yield {"type": "done"}
        gctx["done"] = True
        return
    if out.get("dropped_stopped"):
        # The user dropped the stopped work: its handoff ("carry on from
        # NEXT") must not lead this turn, or a later "continue", back into it.
        pc._resume_brief = ""
        try:
            from aiforge_core.runtime import handoff_store
            handoff_store.clear(pc.session_id)
        except Exception:  # noqa: BLE001
            pass
        if pc.history and isinstance(pc.history[-1].get("content"), str):
            pc.history[-1] = {**pc.history[-1], "content":
                              _without_resume_blocks(pc.history[-1]["content"])}
    if out.get("changes"):
        from aiforge_core.runtime import chat_decisions, chat_goals
        chat_decisions.record(pc.session_id, chat_decisions.goal_lines(out["changes"]),
                              by="you", kind="goal",
                              why=chat_goals._users_words(pc.prompt))
    if out.get("called") and out.get("changes"):
        yield {"type": "thought", "role": "goals",
               "text": "Goals: " + "; ".join(out["changes"])}
        reply = chat_goals.drop_reply(pc.session_id, out)
        if reply:
            # Only goals dropped, nothing to do: the harness says so.
            _settle_early_exit(pc, reply)
            yield {"type": "message", "text": reply}
            yield {"type": "done"}
            gctx["done"] = True
            return
    note = chat_goals.turn_note(out)
    if note and pc.history and pc.history[-1].get("role") == "user" \
            and isinstance(pc.history[-1].get("content"), str):
        pc.history[-1] = {**pc.history[-1], "content": pc.history[-1]["content"] + note}
    # The goal pass redirected the work: a restatement of the message would
    # bring the old request back.
    pc._goals_redirected = bool(out.get("dropped_stopped") or any(
        c.startswith("dropped") for c in out.get("changes") or []))


def _events(pc):
    wctx = {"done": False}
    yield from _worktree_gate_events(pc, wctx)
    if wctx["done"]:
        return
    pctx0 = {"done": False}
    yield from _early_route_events(pc._cmd_help_text, pc.body, pc.history, pc.cwd, pc.role,
                                   pc.session_id, pctx0)
    if pctx0["done"]:
        return
    yield from _prelude_notices(pc._resume_brief, pc._cmd_expanded)
    # The repo map is built in the background from here, overlapping the
    # capture pass, the classifier and the enhancer; the agent's first prompt
    # waits for it only briefly (see _repomap._aider_digest_bounded).
    from aiforge_core.runtime import chat_private as _cpriv
    _temp = _cpriv.is_temporary(pc.session_id)
    if not pc.team and not _temp:      # a temporary chat builds no index
        _warm_repo_map(pc.cwd)
    _overlap.warm_slots()
    # Staleness auto-curation: a session bound to a jira/confluence
    # context folder (cwd = work/<kind>/<key>) re-verifies that context's
    # note when its updated_at crossed AIFORGE_NOTE_STALE_HOURS. The
    # pre-check is cheap and network-free; the actual curation re-fetches
    # the source, so it's HARD time-boxed (like the rule_capture pass
    # below) — a dead Jira must never stall the chat turn. FAILS OPEN.
    if not _temp:                       # re-curating rewrites the note
        yield from _note_staleness_notice(pc.cwd, pc.session_id)
    if _turn_was_stopped(pc.session_id):
        yield from _stopped_turn()
        return
    # Rule / Memory / Feedback capture (deterministic, always-on) — runs
    # BEFORE any agent, independent of the agent's model, so a directive /
    # fact / correction stated in passing is captured + applied. FAILS OPEN:
    # any error here is swallowed and the normal run proceeds.
    # A long message carries its own task, so it is never a pure capture: its
    # classify runs in the background and never holds up routing.
    from aiforge_core.runtime import chat_private as _cp
    _harness_or_temp = getattr(pc, "_wake", False) or _cp.is_temporary(pc.session_id)
    # Recipes (runtime/recipes), model-free: a recipe sentence is saved and
    # acknowledged, a bare verb phrase runs the recipe and answers with its
    # output — both end the turn here. A failing recipe becomes the request
    # the agent gets (the prompt and the last user row of the history).
    pctx_r = {"done": False}
    _recipe_failed = False
    # Plan mode runs nothing: "build" there is a request to plan, not to run.
    # A folder the user marked read-only is not built or run here either: a
    # build writes artifacts, and the model's road asks first.
    if (not _harness_or_temp and getattr(pc, "agent_mode", None) != "plan"
            and not _read_only_folder(pc.cwd, pc.session_id)):
        yield from _recipe_pass(pc.prompt, pc.cwd, pc.session_id, pctx_r)
        if pctx_r["done"]:
            return
        if pctx_r.get("prompt"):
            _recipe_failed = True
            pc.prompt = pctx_r["prompt"]
            if pc.history and pc.history[-1].get("role") == "user":
                pc.history[-1] = {**pc.history[-1], "content": pc.prompt}
        elif pctx_r.get("note"):
            _af_log.debug("recipe route skipped: %s", pctx_r["note"])
    pctx = {"done": False}
    if _harness_or_temp or _recipe_failed:
        # A harness note (no rule of the user's), a temporary chat, or a
        # failed recipe's log standing in as the request: nothing to classify.
        pass
    elif _capture_bg.inline_needed(pc.prompt):
        yield from _rule_capture_pass(pc.prompt, pc.cwd, pc.session_id, pctx)
    else:
        _capture_bg.begin(pc)
    if pctx["done"]:
        return
    if _turn_was_stopped(pc.session_id):
        yield from _stopped_turn()
        return
    # The chat's goals follow the message: an earlier goal is kept and changed
    # by it, not replaced (runtime/chat_goals). A message that cannot be
    # placed is answered with one question before any work.
    gctx = {"done": False}
    if not getattr(pc, "_wake", False) and not _recipe_failed:
        yield from _goal_pass(pc, gctx)
    if gctx["done"]:
        return
    # Team mode → full ADK agent flow (planner→…→learner) for complex
    # builds. Simple mode → single conversational agent for quick work.
    # Parallel team mode (AIFORGE_PARALLEL_SUBTASKS=1) → decompose then run
    # subtasks CONCURRENTLY in isolated worktrees with live status.
    from aiforge_core.runtime import parallel_subtasks as _pp
    # AUTO-ESCALATE: simple/plan modes on a multi-file BUILD request route
    # through the parallel pipeline — a single ReAct agent stalls on large
    # builds (one huge-context call, no decomposition). Gated + heuristic so
    # chit-chat / small edits still use the fast single-agent path.
    # ── TASK-TYPE ROUTING — see aiforge_core.runtime.chat_router ──────────
    # The heavy decision (which path handles this request) is a PURE function
    # there; here we only gather its side-effecting inputs and dispatch:
    #   • _psub_on   parallel capability (raw — escalation can fire off-team);
    #   • _greenfield  is this a fresh/empty tree?;
    #   • _fresh     NOT a follow-up (only fresh turns pay the LLM classify);
    #   • _cat       the LLM class (chat|tracker|doc_analysis|code_build|
    #                code_edit) or None → chat_router falls back to regex;
    #   • _team_approvals  Pipeline-approvals ON → force the gated sequential
    #                pipeline (the parallel path can't gate — J).
    # On a server with a spare slot the enhancer starts now, beside the
    # classifier (see _overlap); on one slot this is a no-op.
    _overlap.start(pc, _pp)
    _rd = _decide_chat_route(_pp, pc.prompt, pc.agent_mode, pc.team,
                             pc._parallel_team, pc.cwd, pc.history,
                             quick=bool(getattr(pc.body, "quick", False)),
                             session_id=pc.session_id,
                             single_agent=bool(getattr(
                                 pc.body, "single_agent", False)),
                             first_team_turn=bool(getattr(
                                 pc, "_first_team_turn", False)),
                             context=getattr(pc.body, "context", None))
    if _turn_was_stopped(pc.session_id):
        yield from _stopped_turn()
        return
    _doc_task = _rd.doc_task
    _is_build_task = _rd.is_build_task
    _build_escalate = _rd.build_escalate
    _route_pipeline = _rd.route_pipeline
    if _route_pipeline:
        _overlap.discard(pc)     # the pipeline writes its own spec
    rctx = {"done": False}
    yield from _dispatch_agent_route(
        _rd, _pp, pc.prompt, pc.cwd, pc.session_id, pc.history, lambda t: _with_resume(pc, t), pc._path,
        pc._turn_t0, pc.team, pc._resume_brief, rctx)
    if rctx["done"]:
        _overlap.discard(pc)     # another route answered: free its slot now
        return
    # A build that was retargeted to the user's repo and then found ONE task
    # runs the single agent in the same place — the run's own worktree — so
    # every route of the turn uses one cwd (never the repo for SPEC.md and the
    # session workspace for the agent), with the repo's paths rewritten to it.
    cwd = rctx.get("cwd") or pc.cwd
    orig = (pc.prompt, pc.history)
    pc.prompt, pc.history = _team_route.localize(rctx, pc.prompt, pc.history)
    try:
        yield from _team_route.watch(rctx, _single_agent_route(
            pc, _rd, _pp, rctx, cwd, _doc_task, _is_build_task,
            _route_pipeline))
    except BaseException:
        _team_route.abort_run(rctx)
        raise
    finally:
        pc.prompt, pc.history = orig
    yield from _team_route.finish_run(rctx, pc.session_id)


def _single_agent_route(pc, _rd, _pp, rctx, cwd, _doc_task, _is_build_task,
                        _route_pipeline):
    """SIMPLE / PLAN modes (and a single-task build) after routing."""
    # SIMPLE and PLAN modes. A short non-build message skips the enhancer:
    # it is a model call that restates the prompt, and on a 27B that is the
    # pause before the agent speaks. A long message or a build still
    # enhances. The session memory recall normally starts during that LLM
    # call; when we skip, start it here so it overlaps the baseline commit.
    _skip_enhance = _should_skip_enhance(pc._auto_downgraded, _route_pipeline,
                                         _is_build_task, pc.history, pc.prompt,
                                         cat=getattr(_rd, "cat", None))
    # Approve & Execute sends the plan, not a fresh request. Enhancing it
    # again would restate the original ask and drop the plan.
    from aiforge_core.runtime.chat_agent._native_prompt import is_plan_execution
    if is_plan_execution(pc.prompt):
        _skip_enhance = True
    # A wake turn starts from a harness note that quotes the request: there
    # is nothing of the user's to restate.
    if getattr(pc, "_wake", False):
        _skip_enhance = True
    # The goal pass redirected the work (dropped it, or no goal work): the
    # restatement would bring the old request back.
    if getattr(pc, "_goals_redirected", False):
        _skip_enhance = True
    from aiforge_core.runtime.chat_agent import lean as _lean
    if _lean.on():
        _skip_enhance = True          # lean Simple chat: the user's words go through
    if rctx.get("spec") is not None:
        # The build route already enhanced this exact prompt (same history,
        # cwd and repo scope) before it found a single task: reuse that spec.
        _enriched = rctx["spec"]
    else:
        if not _skip_enhance:
            yield {"type": "thought", "role": "enhancer",
                   "text": "Enhancing request + gathering context…"}
        if _skip_enhance:
            _overlap.discard(pc)  # started beside the classifier, not needed
        _early = None if _skip_enhance else _overlap.claim(pc)
        _enriched = (_overlap.take(_early, pc.session_id) if _early is not None
                     else _enhance_prompt(_pp, pc.prompt, pc.history, cwd,
                                          _skip_enhance, pc.session_id))
        if _turn_was_stopped(pc.session_id):
            yield from _stopped_turn()
            return
    _enriched_history = _fold_enriched_history(
        pc.history, _enriched, pc._resume_brief, pc.prompt, _doc_task)
    # After the fold: a doc turn and a resume append text the bundle will
    # query on. Starting from the raw history made that prefetch miss, so
    # the reranker ran twice.
    if _skip_enhance and rctx.get("spec") is None:
        try:
            from aiforge_core.runtime.chat_agent._context import _recall_prefetch
            _recall_prefetch.start(_enriched_history, cwd, pc.session_id)
        except Exception:  # noqa: BLE001 — recall still runs in the bundle
            pass
    if pc.agent_mode == "plan" and not _is_side_task(pc.session_id):
        if getattr(pc.body, "mode", "plan") != "plan":
            from aiforge_core.runtime import plan_request
            yield {"type": "thought", "role": "system",
                   "text": plan_request.NOTICE}
        yield from _plan_mode_route(_pp, _enriched, _enriched_history, cwd,
                                    pc.role, pc.session_id, pc.body.quick)
        return
    # Baseline commit so we can show a Changes diff after the single-agent run
    # (simple mode edits the working tree; the pipeline shows its own Changes).
    # A fresh chat workspace is NOT a git repo — the old rev-parse/empty-tree
    # dance then left _simple_sha unusable (git diff needs a real repo), so the
    # Changes view silently vanished. _ensure_git_workspace git-inits + makes a
    # committed baseline (no-op when cwd is already a repo, e.g. a pinned user
    # project), so HEAD is ALWAYS a valid baseline to diff the run against.
    # CRITICAL: commit the CURRENT working-tree state into the baseline so
    # this turn's Changes diff + the "did it write source?" gate reflect ONLY
    # what THIS turn does. A reused chat/ticket workspace (e.g. session-1)
    # carries a previous task's uncommitted files; without this snapshot,
    # `git status` reports THEM, so a no-code Jira/Q&A turn wrongly triggers
    # the build/integration pipeline on stale files and the Changes view
    # shows the previous ticket's edits.
    from aiforge_core.runtime import chat_private
    if chat_private.is_temporary(pc.session_id):
        _simple_sha, _skip_worktree = None, True      # no git init, no commit
    else:
        _simple_sha, _skip_worktree = _commit_simple_baseline(cwd)
    _single_mode = "analyze" if _doc_task and pc.agent_mode != "plan" else pc.agent_mode
    if pc.agent_mode == "plan":
        # A read-only side task: it reads and answers. Not the plan route —
        # no plan to approve, and not its 8-step cap (a research side task
        # stopped there with "used up Quick mode's 8-step budget").
        _single_mode = "analyze"
    from aiforge_core.runtime import chat_private
    if chat_private.is_temporary(pc.session_id) and pc.agent_mode != "plan":
        # A temporary chat only reads: nothing it can call writes.
        _single_mode = "analyze"
    awaiting_ctx = {"awaiting": False}
    for _ev in _single_agent_events(_enriched_history, cwd, pc.role,
                                    pc.session_id, _single_mode, pc.body.quick,
                                    awaiting_ctx,
                                    context=getattr(pc.body, "context", None)):
        if _ev.get("type") == "done":
            _capture_bg.kick(pc)   # beside the end-of-turn suggestion
        yield _ev
    # A turn that ended AWAITING user input (a REJECT/ASK) must NOT fall into
    # the post-run integration build: on a turn with an earlier APPLIED edit,
    # _turn_wrote_source() is True and the build fires AFTER the reject, holds
    # the is_running slot and 409-blocks the user's next (resume) message.
    _since = (getattr(pc, "_checkpoint_sha", "") or _simple_sha) if _simple_sha else ""
    if awaiting_ctx["awaiting"]:
        # No build, but still the Changes card: the next turn's checkpoint
        # already holds these edits, so they would never show anywhere.
        yield from _post_run_events(pc.prompt, cwd, "plan", _since, changes_only=True)
        yield from _capture_bg.events(pc)
        return
    yield from _post_run_events(pc.prompt, cwd, pc.agent_mode, _since)
    yield from _capture_bg.events(pc)


def _warm_repo_map(cwd) -> None:
    try:
        from aiforge_core.runtime.chat_agent._context._repomap import warm_repo_map
        warm_repo_map(cwd)
    except Exception:  # noqa: BLE001 — a warm-up never breaks a turn
        pass


def _turn_was_stopped(session_id) -> bool:
    from aiforge_core.runtime import chat_cancel
    return session_id is not None and chat_cancel.is_cancelled(session_id)


def _stopped_turn():
    """The user pressed Stop during a pre-agent wait (enhancer, classifier).
    End the turn here — falling through used to start the agent anyway."""
    yield {"type": "error", "text": "stopped by user"}
    yield {"type": "done"}


def _wait_for_slot(pc) -> bool:
    """Take a producer slot, telling the user when other runs hold them all.
    Stop works while waiting. False when the user stopped the run."""
    from aiforge_core.runtime import chat_approve, chat_cancel, chat_interject
    if _PRODUCE_SEM.acquire(blocking=False):
        return True
    pc.run.publish({"type": "thought", "role": "system",
                    "text": "⏳ waiting for a free slot — other chats are still "
                            "running (AIFORGE_MAX_CHAT_RUNS)"})
    while not _PRODUCE_SEM.acquire(timeout=2):
        if chat_cancel.is_cancelled(pc.session_id):
            pc.run.publish({"type": "error", "text": "stopped by user"})
            pc.run.publish({"type": "done"})
            from aiforge_core.runtime import chat_runs
            if chat_runs.get(pc.session_id) in (None, pc.run):
                chat_cancel.finish(pc.session_id)
                chat_interject.clear(pc.session_id)
                chat_approve.finish(pc.session_id)
            else:       # a kill-all, then a new turn: its gates are not ours
                chat_cancel.finish_if_owner(pc.session_id,
                                            getattr(pc.run, "cancel_token", None))
            pc.run.finish()
            return False
    return True


def _read_only_folder(cwd, session_id) -> bool:
    """The chat's folder is one the user marked read-only (repo_roles)."""
    try:
        from aiforge_core.runtime import repo_roles
        hit = repo_roles.role_of(cwd, session_id) if cwd else None
        return bool(hit) and hit[0] == repo_roles.READ
    except Exception:  # noqa: BLE001 — unknown roles leave the route as it was
        return False


def _ensure_chat_worktree(pc) -> None:
    """Give this chat its own git worktree the first time it speaks in a git
    project, and run the turn in it; ask once per project where worktrees go,
    and list the project's old worktrees (see ``_worktree_gate``). On any
    failure the turn simply runs in the project folder, as it always did."""
    from . import _worktree_gate
    _worktree_gate.run(pc)


def _worktree_gate_events(pc, gctx):
    """What the turn-start worktree pass left: a message that ends the turn
    (the "where?" question, a cleanup summary), or notices before the work."""
    for note in getattr(pc, "_wt_notices", None) or ():
        yield {"type": "thought", "role": "system", "text": note}
    gate = getattr(pc, "_wt_gate", None)
    if not gate:
        return
    _settle_early_exit(pc, gate["text"])
    ev = {"type": "message", "text": gate["text"]}
    if gate.get("awaiting"):
        ev["awaiting_input"] = True
    yield ev
    yield {"type": "done"}
    gctx["done"] = True


def _bind_wait_status(pc) -> None:
    """Show "waiting for the model" lines for every model call this turn makes
    on this thread — the request classifier, the enhancer and the recall
    summary run BEFORE the agent, and an outage there used to reach only the
    server log while the chat showed a timer over nothing."""
    try:
        from aiforge_core.llm import model_wait

        def _sink(st):
            if isinstance(st, dict) and st.get("text") and not st.get("_shown"):
                st["_shown"] = True      # the agent's own drain skips it
                pc.run.publish({"type": "thought", "role": "system",
                                "text": st["text"]})
        model_wait.bind_status_sink(_sink)
    except Exception:  # noqa: BLE001 — a status line never blocks a turn
        pass


def _produce(pc):
    import threading as _threading

    from aiforge_core.runtime import chat_approve as _chat_approve
    from aiforge_core.runtime import chat_runs as _chat_runs
    from aiforge_core.runtime import parallel_subtasks as _psub
    # The watchdog reads this: a run whose worker is gone is not running.
    pc.run.worker = _threading.current_thread()
    # Every Stop check of this run (here and in the agent loop on this
    # thread) reads THIS run's token: after a kill-all and a new turn of the
    # chat, the token held by session id is the new run's, never cancelled.
    from aiforge_core.runtime import chat_cancel as _chat_cancel
    _chat_cancel.bind(pc.session_id, getattr(pc.run, "cancel_token", None))
    pc.run.phase = "waiting for a free slot"
    try:
        got_slot = _wait_for_slot(pc)
    except Exception as exc:  # noqa: BLE001 — never leave a run nobody ends
        pc.run.publish({"type": "error", "text": str(exc)})
        pc.run.publish({"type": "done"})
        pc.run.finish()
        return
    if not got_slot:
        return
    _bind_wait_status(pc)
    # Bind this producer thread to the session so LLM tracing (Langfuse
    # sessions/scores) tags every generation with the run it belongs to.
    # Covers ALL modes here (simple/plan run inline in this thread; team's
    # _drive re-sets the env in its own thread). Env for cross-thread /
    # subprocess reach; contextvar for concurrency-correct in-thread reads.
    os.environ["AIFORGE_CURRENT_SESSION"] = str(pc.session_id)
    # Hold the machine awake for the WHOLE turn, every mode. Team runs and
    # jobs already do it for themselves; doing it here as well means the
    # answer to "will my work survive me locking the screen" is yes for
    # anything the user can start, not just the two slowest paths. The
    # refcount makes the overlap free — nested holders share one child.
    from aiforge_core.runtime import request_context as _reqctx
    from aiforge_core.runtime.keep_awake import acquire as _awake_acquire
    from aiforge_core.runtime.keep_awake import release as _awake_release
    steps: list[dict] = []
    # Live subtask panel state, persisted so it survives a navigate-away.
    st = {"final_text": "", "awaiting": False, "subtasks": []}
    _meter = _meter_token = _sess_token = _repo_token = None
    _turn_tok = None
    held = []                 # release only a keep-awake hold this turn took
    try:
        _ensure_chat_worktree(pc)
        _awake_acquire()
        held.append(True)
        _capture_bg.start_turn(pc)   # a late capture waits for this turn
        _sess_token = _reqctx.set_session_id(pc.session_id)
        # One stall budget for the whole turn (llm/request_health): every
        # request, re-send and fallback of this turn draws on it.
        from aiforge_core.llm import request_health as _rh
        _turn_tok = _rh.bind_turn()
        # THE turn boundary for the request meter. Here, not inside the ReAct
        # loop: the enhancer / team-downgrade classifier / capture probes
        # below are requests this message caused, and resetting after them
        # erased them from the count. Team mode never enters run_chat_agent,
        # so a reset in the loop left its per-turn number cumulative for the
        # whole session — a lifetime total presented as one message's cost.
        _meter, _meter_token = _bind_turn_meter(pc.session_id)
        # Bind the repo root to the turn's cwd so the codegraph gate (which
        # some Doer-side call sites resolve via request_context.get_repo_root()
        # with NO cwd) sees the SAME repo the tools run against.
        _repo_token = _reqctx.set_repo_root(pc.cwd)
        _chat_runs.set_phase(pc.session_id, "working out how to handle the request")
        _prepare_turn(pc, _chat_approve, _psub)
        # Mirror chat activity into the observability NDJSON so the Logs page
        # shows live runs (the page tails orchestrator-<role>.ndjson).
        _clog, emit = _setup_chat_logger()
        _chat_runs.set_phase(pc.session_id, "saving a checkpoint of the workspace")
        if not getattr(pc, "_wt_gate", None):   # a turn that only asks edits nothing
            _auto_checkpoint(pc)   # snapshot first (off the response-open path)
        _chat_runs.set_phase(pc.session_id,
                             "preparing context (memory, rules, repo map)")
        _drive_produce_stream(lambda: _events(pc), st, steps, pc.run, pc.session_id,
                              pc._turn_t0, pc._turn_mode, _clog, emit)
    except Exception as exc:  # noqa: BLE001 — setup failed before the stream
        st["final_text"] = f"⚠️ {exc}"
        pc.run.publish({"type": "error", "text": str(exc)})
        pc.run.publish({"type": "done"})
    finally:
        if _turn_tok is not None:
            # What runs after the turn (its summary, the next-step guess)
            # does not inherit the turn's spent stall budget.
            from aiforge_core.llm import request_health as _rh
            _rh.end_turn(_turn_tok)
        for _cleanup in (_overlap.discard,    # an early enhance the turn never used
                         _capture_bg.flush):  # a background capture still in flight
            try:
                _cleanup(pc)
            except Exception:  # noqa: BLE001 — cleanup must not skip the finalize
                pass
        _finalize_produce_turn(
            pc.session_id, pc.cwd, pc.prompt, st["final_text"], steps, st["awaiting"],
            pc.team, pc._path, pc._turn_mode, pc._turn_t0,
            _TurnResetContext(_meter, _meter_token, _reqctx, _sess_token, _repo_token),
            pc.run, _awake_release if held else (lambda: None))


def _prepare_turn(pc, _chat_approve, _psub) -> None:
    """Set the turn's mode (team or simple) and its approval gates."""
    # Team is the user's pick for this message: it is not downgraded to the
    # single agent on a helper model's judgement of how small the message is.
    pc._parallel_team = pc.team and _psub.enabled()
    # Review-edits gate: OFF by default — file writes/patches auto-apply,
    # no per-edit Approve/Reject prompt (the operator asked for no file-
    # permission prompts). Re-enable per-request via body.review_edits, or
    # globally with AIFORGE_CHAT_REVIEW_EDITS=1. Team/parallel mode never
    # holds edits regardless (the full pipeline runs unattended).
    _review_env = os.environ.get(
        "AIFORGE_CHAT_REVIEW_EDITS", "0") in ("1", "true", "yes", "on")
    _chat_approve.set_review_edits(
        pc.session_id, (bool(pc.body.review_edits) or _review_env) and not pc.team)
    # Record the EFFECTIVE run mode (after any team→simple downgrade) so the
    # tool gate can honor the per-mode approval Settings toggle.
    if pc.team:
        _eff_mode = "team"
    elif pc.agent_mode == "plan":
        _eff_mode = "plan"
    else:
        _eff_mode = "simple"
    _chat_approve.set_mode(pc.session_id, _eff_mode)


def _is_side_task(session_id) -> bool:
    """The session is a side task started from another chat."""
    try:
        from aiforge_core.runtime import chat_store
        return bool((chat_store.get_session(session_id) or {}).get("parent_id"))
    except Exception:  # noqa: BLE001
        return False


def _stream(pc):
    from aiforge_core.runtime import chat_runs
    # Tail the live run as SSE. A client disconnect only closes this
    # subscriber — the producer thread keeps running.
    q = pc.run.subscribe()
    for ev in chat_runs.iter_subscription(pc.run, q):
        yield f"data: {json.dumps(ev)}\n\n"
