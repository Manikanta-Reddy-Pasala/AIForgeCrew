"""The chat ReAct loop's driver: one step at a time until the turn ends.

Each job it drives lives in ``chat_agent/_turn/``; this module re-exports every
name it used to define (not the names it only imported), so ``_loop.<name>``
keeps working. Patch a helper in the ``_turn`` module that calls it.
"""
from __future__ import annotations

import json
import os
import time  # noqa: F401  # tests patch time.sleep through this module
from collections.abc import Callable, Iterator

from ._native import ORDERED_FILE_CALLS as _ORDERED_FILE_CALLS
from ._prompt import _parse
from ._registry import TOOLS  # noqa: F401  # re-exported
from ._shell import _READ_OBS_TOOLS
# Everything the single module defined stays importable from here.
from ._turn._action import (  # noqa: F401
    _action_stall_guard,
    _ask_write_grant,
    _git_target_gate,
    _post_tool,
    _pre_dispatch_gates,
    _pre_tool_checks,
    _record_edit,
    _record_read,
    _workspace_jail,
)
from ._turn._approval import (  # noqa: F401
    _SHELL_TOOLS,
    _approval_gate,
    _autonomous_decision,
    _command_gate_flags,
    _commit_auto_approved,
    _compute_gate_decision,
    _delete_pre_confirmed,
    _handle_rejection,
    _is_destructive_delete,
    _run_approval,
)
from ._turn import _batch as _batch_mod
from ._turn._batch import (  # noqa: F401
    _NOT_BATCHABLE,
    _batch_stop_reason,
    _call_sig,
    _cancel_early_reads,
    _drop_batch,
    _pop_queued_step,
    _queue_batched_reads,
    _rebase_batch,
    _take_early_read,
    _unread_batch_msgs,
)
from ._turn._blocks import (  # noqa: F401
    _append_context_blocks,
    _append_learning_recall,
    _append_recall_blocks,
    _append_session_blocks,
    _prepend_priority_blocks,
)
from ._turn._completion import (  # noqa: F401
    _RETRY_STOP,
    _STEERED,
    _emit_completion_failure,
    _max_gen_per_step,
    _retry_completion,
    _retry_plan,
    _run_completion,
)
from ._turn._convo import (  # noqa: F401
    _append_directive,
    _build_convo,
    _codegraph_directive,
    _history_to_convo,
    _sandbox_directive,
    _seed_prompt,
)
from ._turn._finish import (  # noqa: F401
    _emit_suggestion,
    _final_nudges,
    _handle_continue_step,
    _handle_final,
    _is_clean_tree,
    _last_user_message,
    _predict_next_step,
    _turn_summary,
    _verify_on_final,
)
from ._turn._items import at_step_start as at_item_step_start
from ._turn._limits import (  # noqa: F401
    _builder_nudge,
    _cap_stop_reason,
    _condense_and_report,
    _deadline_guard,
    _drain_steering,
    _idle_reply_guard,
    _may_extend,
    _step_cap_guard,
    _stuck_output_guard,
)

from ._turn._stuck.state import reset as reset_stuck
from ._turn._shared import (  # noqa: F401
    _ACTION_SIG_MAX,
    _THE_FINALIZE_TOOL,
    _log,
)
from ._turn._state import (  # noqa: F401
    _build_loop_state,
    _compute_caps,
    _resolve_complete_fn,
    _writable_roots,
)
from ._turn._tool_dispatch import (  # noqa: F401
    _REMOVED_SEARCH_TOOLS,
    _SECRET_ARGS,
    _dispatch_tool,
    _invoke_tool,
    running_task,
    _shown_args,
    _unknown_tool_result,
)


def _emit_loop_prelude(st):
    """Emit the one-time turn prelude events: a dropped-playbook warning, the
    multi-ask subtasks dock, and the native-tool-calling banner."""
    if st.dropped_playbooks:
        yield {"type": "thought", "role": "system",
               "text": "⚠ context window too small — dropped the "
                       + " + ".join(st.dropped_playbooks) + " block(s): matched "
                       "workflows/skills may NOT be followed this turn. Load "
                       "the model at a larger context window to fix this."}
    if st.asks:
        yield {"type": "subtasks", "items": [
            # `goal` is the field name every other producer uses and the one
            # the UI's Tasks panel reads. This path emitted `title` alone, so
            # expanding that panel on a split-asks turn threw "Cannot read
            # properties of undefined (reading 'length')" and the view died.
            # Both keys go out: `title` is kept for anything already reading it.
            {"slug": f"part-{i + 1}", "goal": a, "title": a, "status": "pending"}
            for i, a in enumerate(st.asks)]}
    # The tool-count banner is not emitted here: steering is drained and the
    # history condensed before the first model call, and both change the user
    # text the tool filter sees. _native_banner counts it on that convo.


def _native_banner(st):
    """One line, once, with the tool count the first native call will send.
    Opt out: AIFORGE_CHAT_NATIVE_BANNER=0."""
    if getattr(st, "native_banner_sent", False) or not getattr(st, "native_on", False):
        return
    if os.environ.get("AIFORGE_CHAT_NATIVE_BANNER", "1") in ("0", "false"):
        return
    st.native_banner_sent = True
    try:
        from ._native import select_native_tools
        _mode = ("plan" if st.plan_mode else
                 "analyze" if st.analyze_mode else "act")
        _ntools = len(select_native_tools(
            getattr(st, "convo", None), mode=_mode,
            builder=getattr(st, "builder", "") or "",
            session_id=getattr(st, "session_id", None)))
    except Exception:  # noqa: BLE001
        _ntools = 0
    yield {"type": "thought", "role": "system",
           "text": f"🔌 native tool-calling active ({_ntools} tools)"}


def _compact_on_request(st, role, complete_fn, session_id):
    """The user pressed Compact while this turn runs: condense the history
    now, say so, and go on with the same task."""
    try:
        from aiforge_core.runtime import chat_compact
        if not chat_compact.take(session_id):
            return
        got = chat_compact.compact_running(st, role, complete_fn, session_id)
    except Exception as exc:  # noqa: BLE001 — a compaction never ends the turn
        yield {"type": "thought", "role": "system",
               "text": f"⚙ compaction on request did not run: {str(exc)[:160]}"}
        return
    if not got:
        yield {"type": "thought", "role": "system",
               "text": "⚙ compact: the context is already short — nothing to drop"}
        return
    yield {"type": "thought", "role": "system",
           "text": (f"⚙ compacted the context on request: ~{got['before'] // 4000}k → "
                    f"~{got['after'] // 4000}k tokens ({got['messages_before']} → "
                    f"{got['messages_after']} messages) — continuing the task")}


def _step_prologue(st, n, _cwd, role, complete_fn, session_id, builder):
    """Per-step prologue up to a parsed reply: cap/deadline/cancel guards, builder
    nudge, steering drain, condense+usage, the model completion, and the stuck-
    output guard. Returns ``(out, signal)`` with signal 'return'/'continue'/None."""
    from aiforge_core.runtime import chat_cancel
    _sig = yield from _step_cap_guard(st, n)
    if _sig == "return":
        return None, "return"
    # The cancel token covers Stop on a live turn. A scheduled agent also
    # binds a stop event so a later "drop that" can halt it without
    # replacing a token a different turn already owns.
    try:
        from aiforge_core.runtime.run_interrupt import reason as _interrupt_reason
        _job_stopped = _interrupt_reason(session_id) == "stop"
    except Exception:  # noqa: BLE001
        _job_stopped = False
    if _job_stopped or (
            session_id is not None and chat_cancel.is_cancelled(session_id)):
        yield {"type": "error", "text": "stopped by user"}
        yield {"type": "done"}
        return None, "return"
    _builder_nudge(st, builder, n)
    # notes held by a step that ended without writing its result the usual way
    try:
        from ._turn._notes import flush
        flush(st)
    except Exception:  # noqa: BLE001
        pass
    # an error the post-edit check named, still in the file steps later
    try:
        from ._turn._post_edit import stale_errors
        yield from stale_errors(st, getattr(st, "cwd", None) or ".", n)
    except Exception:  # noqa: BLE001 — a reminder never stops the step
        pass
    # an edit's error check that ran past its time budget and is done now
    try:
        from ._turn._post_edit import deferred_errors
        yield from deferred_errors(st, getattr(st, "cwd", None) or ".")
    except Exception:  # noqa: BLE001
        pass
    _sig = yield from _deadline_guard(st, n)
    if _sig == "return":
        return None, "return"
    yield from at_item_step_start(st)
    yield from _drain_steering(st, session_id)
    from ._turn._done_watch import watch as _done_watch
    _sig = yield from _done_watch(st, n)
    if _sig == "return":
        return None, "return"
    if getattr(st, "goal_question", None):
        # A message that could not be placed against the chat's goals: the
        # harness asks and waits; unanswered, the model takes the likeliest
        # reading and goes on (owner 11-16) — unless it is about deleting.
        from ._turn import _ask_wait
        if _ask_wait.may_decide(st, st.goal_question):
            _q, st.goal_question = st.goal_question, None
            _sig = yield from _ask_wait.ask_and_wait(st, session_id, _q)
            if _sig == "cancelled":
                yield {"type": "done"}
                return None, "return"
            return None, "continue"
        from ._turn import _steer_reply
        _steer_reply.on_ask(st)
        try:
            from ._pause import save as _save_pause
            _save_pause(session_id, st.convo, asked=False, act_ask=True)
        except Exception:  # noqa: BLE001
            pass
        yield {"type": "message", "text": st.goal_question, "awaiting_input": True}
        yield {"type": "done"}
        return None, "return"
    try:
        from ._context.reducer import AgeOld
        AgeOld(protect_from=st.batch_mark if st.batch_unread else None,
               forget=getattr(st, "read_sigs_seen", None)).reduce(st.convo)
    except Exception:  # noqa: BLE001 — ageing never blocks a step
        pass
    st.step_n = n
    yield from _compact_on_request(st, role, complete_fn, session_id)
    yield from _condense_and_report(st, role, complete_fn, session_id, st.meter)
    # Counted after the drain and the condense, on the convo about to go out:
    # the prelude missed a steer naming Jira and counted turns the condense dropped.
    yield from _native_banner(st)
    if getattr(st, "ctx_stop", False) and not getattr(st, "ctx_restarted", False):
        # Once, before stopping: start over from a fresh context holding the
        # handoff (goal, task board, what was done, what failed).
        st.ctx_restarted = True
        from ._turn._escalate import restart_with_handoff
        if restart_with_handoff(st):
            st.ctx_stop = False
            st.shrinks = []
            yield {"type": "thought", "role": "system",
                   "text": "↺ the context kept filling up — carrying on from a "
                           "fresh one with a summary of the work so far"}
    if getattr(st, "ctx_stop", False):
        from aiforge_core.runtime import chat_keep_going
        if chat_keep_going.may_restart(st):
            # "Keep going": another fresh context with the handoff, and a
            # smaller-steps approach, instead of stopping.
            yield from chat_keep_going.fresh_start(
                st, "kept filling the context (work in smaller steps: read only the "
                    "lines you need, run narrower commands)")
            st.ctx_stop = False
            st.shrinks = []
    if getattr(st, "ctx_stop", False):
        # Shrunk again and again within a few steps: the work does not fit
        # the model's context the way it is going. Stop clearly rather than
        # loop; what is on disk stays, and "continue" picks it up.
        yield {"type": "message", "text": (
            "(stopped: the context kept filling up — the history had to be "
            "condensed 5 times within 10 steps, so I was losing track faster "
            "than I made progress. What I changed is on disk. Say \"continue\" "
            "and I pick up from the files as they are now, with a fresh "
            "context, or split the request into smaller messages.)")}
        yield {"type": "stopped", "reason": "context_thrash"}
        yield {"type": "done"}
        return None, "return"
    out = yield from _run_completion(st, role, complete_fn, session_id, st.meter)
    st.batch_unread = False        # the model has now read the last batch
    if out is _RETRY_STOP:
        return None, "return"
    if out is _STEERED:
        # A message arrived during a retry/outage wait. Drain it next step
        # and let the model decide; do not spend this step on the old call.
        return None, "continue"
    _sig = yield from _stuck_output_guard(st, out)
    if _sig == "return":
        return None, "return"
    if _sig == "continue":
        return None, "continue"
    return out, None


def _run_action_path(st, step, n, cwd, session_id):
    """The action path for a tool step: stall guard, plan/approval/hook/scope
    gates, tool dispatch and post-tool bookkeeping. Returns return/continue/None."""
    # action
    name = step["tool"]
    # Coerce to a dict: a model can emit `ARGS_JSON: null` (or a JSON scalar)
    # which parses to None/non-dict; every tool does `args.get(...)` and would
    # crash. An empty dict lets the tool return its own instructive error.
    args = step["args"] if isinstance(step["args"], dict) else {}
    # Another agent's tool name (read_file, write, edit, bash...) runs the
    # tool it means, so every gate below judges the real call.
    from ._tools._aliases import resolve as _resolve_alias
    name, args = _resolve_alias(name, args, TOOLS)
    # A raw family command becomes the project's recipe BEFORE the signature
    # and every gate (stall, approval, risk) so they all judge what runs.
    _apply_recipe(name, args, cwd)
    sig = _call_sig(name, args)
    # A wait/peek on a running command is keyed on the job's progress too:
    # waiting on a job that keeps working is not a repeat, one on a job that
    # did nothing since is.
    from ._cmd_tools import progress_sig
    sig += progress_sig(name, args)
    _sig = yield from _gated_action(st, step, name, args, sig, n, cwd, session_id)
    if _sig in ("repeat", "handled"):
        return "continue"
    if _sig == "continue":
        # A gate refused or redirected this call: the rest of the batch waits
        # for the model to read why.
        _drop_batch(st, "an earlier call was blocked")
    return _sig


def _apply_recipe(name: str, args: dict, cwd: str) -> None:
    """Before any gate: a raw family command (pytest, mvn test…) becomes the
    project's recipe for that verb. Marks the args so the observation says so.
    The ``_recipe*`` marks are read by ``_turn/_action._post_tool`` (copied
    onto the result) and shown by ``_obs_text.render_command``; ``_call_sig``
    ignores them. The recipe is looked up under the project but runs in the
    checkout ``cwd`` is in, from its own folder (``recipes.recipe_command``)."""
    from aiforge_core.runtime import recipes, repo_ident, shell_writes
    if name not in shell_writes.SHELL_TOOLS or not isinstance(args, dict):
        return
    cmd = str(args.get("cmd") or args.get("command") or "")
    if not cmd:
        return
    root = repo_ident.git_toplevel(cwd) or cwd
    run_root = recipes.exec_root(cwd) if recipes.split_cd(cmd)[0] is not None else None
    # The folder the shell really starts in (run_command ignores a cwd
    # argument; a workspace jail runs at its root): a relative cd starts there.
    from aiforge_core.runtime import git_target
    here = git_target.command_base(cwd) if run_root is not None else None
    hit = recipes.rewrite(root, cmd, run_root, here)
    if hit:
        verb, _new = hit
        rec = recipes.get(root, verb) or {"cmd": _new}
        key = "cmd" if args.get("cmd") else "command"
        args["_recipe_was"] = cmd
        args[key] = recipes.recipe_command(rec, recipes.exec_root(cwd))
        args["_recipe"] = verb
        return
    warn = recipes.warn(root, cmd)
    if warn:
        args["_recipe_warn"] = warn


def _gated_action(st, step, name, args, sig, n, cwd, session_id):
    """Stall guard, gates, dispatch and bookkeeping for one tool call. Returns
    return/continue/None, "repeat" when a read already done was skipped, or
    "handled" when the loop did the call's bookkeeping itself."""
    from ._turn._action import _covered, _log_read
    repeat = bool(st.long_chain_help and name in _READ_OBS_TOOLS
                  and (sig in st.read_sigs_seen or _covered(st, name, args))
                  and not _log_read(st, name, args))
    _sig = yield from _action_stall_guard(st, name, args, sig, st.long_chain_help)
    if _sig == "return":
        return "return"
    if _sig == "continue":
        return "repeat" if repeat else "continue"
    from ._turn import _plan_first, _steer_reply
    _sig = yield from _steer_reply.gate(st, step, name, args)
    if _sig == "continue":
        return "continue"
    _sig = yield from _plan_first.gate(st, step, name, args)
    if _sig == "continue":
        return "continue"
    if step.get("thought"):
        yield {"type": "thought", "text": step["thought"]}
    # An agent-as-code run's tool allowlist (agent_defs.policy), at call time.
    from ._turn import _tool_allow
    _sig = yield from _tool_allow.gate(st, name, args)
    if _sig == "continue":
        return "continue"
    _sig = yield from _pre_dispatch_gates(st, name, args, st.readonly_mode,
                                          st.analyze_mode)
    if _sig in ("continue", "handled"):
        return _sig
    _sig = yield from _git_target_gate(st, name, args, cwd)
    if _sig == "continue":
        return "continue"
    from ._turn._action import _discard_gate, _rewrite_gate
    _sig = yield from _discard_gate(st, name, args, cwd)
    if _sig == "continue":
        return "continue"
    _sig = yield from _rewrite_gate(st, name, args, cwd)
    if _sig == "continue":
        return "continue"
    _sig = yield from _approval_gate(name, args, cwd, session_id, st.convo)
    if _sig == "return":
        return "return"
    if _sig == "continue":
        return "continue"
    _hb = yield from _pre_tool_checks(st, name, args, cwd, st.scope_globs)
    if _hb in ("continue", "return"):
        return _hb
    # A team run's shell command is bracketed by a snapshot of the user's
    # real checkout: a change there is reported and the run paused — nothing
    # is reverted (team_repo_net). A run already paused runs nothing more.
    from aiforge_core.runtime import team_repo_net as _net
    from aiforge_core.runtime import repo_roles as _roles
    _rh = _roles.net_begin(session_id, name, cwd)
    _h = _net.begin(cwd, name, session_id)
    _halt = _net.halt_result(_h)
    if _halt is not None:
        result, _note = _halt, ""
    else:
        from ._turn import _structure_guard
        _structure_guard.snapshot(st, name, args, cwd)
        from ._turn import _project_delete_guard, _throwaway_guard
        _refused = (_project_delete_guard.refusal(st, name, args, cwd)
                    or _throwaway_guard.refusal(st, name, args, cwd))
        if _refused is not None:
            result = _refused
        else:
            try:     # the files' errors before a write: only new ones are said after
                from ._turn._post_edit import snapshot_before
                snapshot_before(st, name, args, cwd)
            except Exception:  # noqa: BLE001 — a check never blocks a write
                pass
            result = yield from _dispatch_tool(name, args, cwd, n, _hb,
                                               _take_early_read(st, sig),
                                               task=running_task(st))
        result, _note = _net.end(_h, result) if _h is not None else (
            result, _net.poll(cwd))
        result, _rnote = _roles.net_end(_rh, result)
        _note = "\n".join(n for n in (_note, _rnote) if n)
    if _note:
        yield {"type": "message", "role": "system", "supplementary": True,
               "text": _note}
    # batch_tools: keep a batch call's result for $N references; a checked
    # batch queues its calls, each to come through every gate above.
    try:
        from ._turn._tool_batch import after_call as _batch_after
        _batch_after(st, name, args, result)
    except Exception:  # noqa: BLE001 — bookkeeping never loses a result
        pass
    if (st.pending_steps and name in _ORDERED_FILE_CALLS
            and isinstance(result, dict)
            and (result.get("ok") is False or result.get("error"))):
        # A batched write failed: the model must see why before the rest run.
        _drop_batch(st, "an earlier write failed")
    if isinstance(result, dict) and result.get("error") in (
            "changed_users_checkout", "changed_read_only"):
        # The run pauses for the user (the team route asks); this agent
        # stops here instead of carrying on.
        st.convo.append({"role": "user",
                         "content": f"OBSERVATION: {json.dumps(result)}"})
        yield {"type": "tool", "name": name, "args": args, "result": result}
        return "return"
    return (yield from _post_tool(st, name, args, result, cwd, sig, n,
                                  st.long_chain_help, st.bundle))


def _dispatch_step(st, out, n, cwd, role, _complete_fn, session_id, builder,
                   strict_finish):
    """Process one parsed reply: FINAL / ask / continue handling, then the action
    path (stall guard, plan/approval/hook/scope gates, tool dispatch, post-tool
    bookkeeping). Returns 'return'/'continue'/None."""
    st.convo.append({"role": "assistant", "content": out})
    # A direction arrived while this reply was being written. Do not start
    # the tool, end the turn, or schedule the task from a reply that has
    # not seen it. The next step folds the message in and the model decides.
    if session_id is not None:
        from aiforge_core.runtime import chat_interject
        if chat_interject.pending(session_id) or chat_interject.pending_goals(session_id):
            return "continue"
    step = _parse(out)
    # What the model said this call does, for the user: the step's events
    # carry it (see run_chat_agent).
    st.step_said = (step.get("tool"), step.get("description")) \
        if step.get("kind") == "action" else None
    from ._turn import _steer_reply
    if step["kind"] == "final":
        # A message the user sent mid-run was asked a reply: this text is it,
        # and the work goes on.
        _sig = yield from _steer_reply.on_text(st, step)
        if _sig == "continue":
            return "continue"
        _sig = yield from _handle_final(
            st, step, builder, strict_finish, st.plan_mode, st.readonly_mode,
            cwd, st.asks, st.wt_fp0)
        if _sig == "return":
            return "return"
        if _sig == "continue":
            return (yield from _idle_reply_guard(st))
    if step["kind"] == "ask":
        if not getattr(st, "plan_mode", False):
            # A question that only asks leave to do what was asked for
            # ("want me to fix the rest?") is not a reason to stop. Before
            # anything records the question as asked: it may not be.
            from ._turn import _done_check
            _sig = yield from _done_check.gate(st, step, builder, strict_finish)
            if _sig == "continue":
                return (yield from _idle_reply_guard(st))
        # An unanswered question does not stop the work (owner 11-16): wait
        # for a reply, else the model decides — never for a destructive one.
        from ._turn import _ask_wait
        if _ask_wait.bounce_if_answered(st, step.get("text") or ""):
            yield {"type": "thought", "role": "system",
                   "text": "↺ you already answered that while it worked — continuing with your answer"}
            return (yield from _idle_reply_guard(st))
        if _ask_wait.may_decide(st, step.get("text") or ""):
            _sig = yield from _ask_wait.ask_and_wait(st, session_id, step.get("text") or "")
            if _sig == "cancelled":
                yield {"type": "done"}
                return "return"
            return (yield from _idle_reply_guard(st))
        _steer_reply.on_ask(st)
        # Plan mode gets one question. A second one is an assumption, then
        # the plan. The reads already made are kept for the answer.
        if getattr(st, "plan_mode", False) and getattr(st, "plan_asked", False):
            st.convo.append({"role": "user", "content":
                "[plan] You already asked once. State the assumption and "
                "write the numbered plan as FINAL. Do not ask again."})
            return (yield from _idle_reply_guard(st))
        try:
            from ._pause import save as _save_pause
            _plan = bool(getattr(st, "plan_mode", False))
            _save_pause(session_id, st.convo, asked=_plan, act_ask=not _plan)
        except Exception:  # noqa: BLE001
            pass
        if getattr(st, "plan_mode", False):
            st.plan_asked = True
        yield {"type": "message", "awaiting_input": True, "text": step["text"]}
        yield {"type": "done"}
        return "return"
    if step["kind"] == "continue":
        yield from _steer_reply.on_narration(st, step)
        _sig = yield from _handle_continue_step(st, step, builder, cwd)
        if _sig == "return":
            return "return"
        if _sig == "continue":
            return (yield from _idle_reply_guard(st))
    reset_stuck(st, "action")   # a tool ran: not narration, idling or a monologue
    return (yield from _run_action_path(st, step, n, cwd, session_id))


def run_chat_agent(
    messages: list[dict], *,
    cwd: str,
    role: str = "doer",
    max_steps: int | None = None,   # kept for callers/tests; None = no cap
    complete_fn: Callable[..., str] | None = None,
    session_id: int | None = None,
    mode: str = "act",              # "act" = full tools; "plan" = read-only
    scope_globs: list[str] | None = None,  # autonomous Doer scope allowlist
    builder: str | None = None,     # job|skill|workflow|rule — task charter
    strict_finish: bool = False,    # work-producing run (doer): an IMPLICIT
    #                                 bare-prose final is premature narration →
    #                                 nudge to act, don't quit with no work done
    context: str | None = None,     # chat_context_mode: 'one' | 'split'
    carry: bool = False,            # the chat route's own turn: keep the
    #                                 working transcript across messages
) -> Iterator[dict]:
    """Drive the ReAct loop until the agent finishes or a stuck loop is
    detected (NOT a step count). Yields SSE-ready event dicts:

    ``{"type": "thought", "text"}`` · ``{"type": "tool", "name", "args",
    "result"}`` · ``{"type": "message", "text"}`` (final) ·
    ``{"type": "approval", ...}`` (ask-policy gate) ·
    ``{"type": "error", "text"}`` · ``{"type": "done"}``.
    """
    from aiforge_core.runtime.context_seen import reset_seen_bodies
    reset_seen_bodies()
    # The session action log collects this turn's tool steps from here on.
    action_log = _action_log()
    _alog_run = None
    try:
        _alog_run = action_log.begin_run(session_id)
    except Exception:  # noqa: BLE001 — the log never breaks a turn
        pass
    # The chat's working transcript from its last message, when it is kept
    # (runtime/chat_transcript): the earlier turns arrive with what they read
    # and ran, not only with what they said.
    # Only the chat route's own turn carries (``carry``): a pipeline Doer, a
    # scheduled job or a subtask passes the same session id and must not
    # overwrite the chat's transcript. ``context`` only decides whether a
    # build is split into subtasks; a turn that runs here keeps its context.
    from aiforge_core.llm import ctx_ratio
    from aiforge_core.runtime import chat_transcript
    _ratio_tok = ctx_ratio.bind(session_id)
    _carry_on = carry and mode == "act" and not builder and not strict_finish
    _asked = messages
    if _carry_on:
        messages = chat_transcript.carried(session_id, messages) or messages
        if messages is not _asked:
            ctx_ratio.seed(role, chat_transcript.saved_ratio(session_id))
    st = _build_loop_state(
        messages, cwd, role, max_steps, complete_fn, session_id, mode,
        scope_globs, builder, strict_finish,
        asked=_asked if messages is not _asked else None,
        stable_system=_carry_on and chat_transcript.enabled())
    # _build_loop_state RESOLVES the completion fn (injects native tool-calling
    # when the caller passed none, as chat does) into st.complete_fn. The loop
    # below still threads a `complete_fn` local into _step_prologue/_run_completion
    # — rebind it to the resolved one, or native chat calls None(role, convo)
    # ("'NoneType' object is not callable" → the "model didn't respond" retry
    # loop on a model that answered fine). Regression from the run_chat_agent
    # decomposition: the resolve moved into the helper but the local kept the
    # caller's original None.
    complete_fn = st.complete_fn
    # This message's prompt blocks, kept so a condense can pin them back.
    # (it sits at the end of the newest message)
    from ._turn._convo import turn_note_of
    st.turn_note_text = turn_note_of(getattr(st, "convo", None))
    # The handoff record rides the turn: refreshed at natural points, saved
    # with the chat when the turn ends however it ends (runtime/handoff_store).
    from aiforge_core.runtime import handoff_store
    rec = handoff_store.Recorder(st)
    try:      # the turn's own tests are told from the files already there
        from ._turn._example_gate import note_untracked
        note_untracked(st, cwd)
    except Exception:  # noqa: BLE001
        pass
    inner = _drive(st, cwd, role, complete_fn, session_id, builder, strict_finish)
    _answer = None
    _unfinished = False
    _tidied = False
    try:
        _started: dict = {}
        for ev in inner:
            # How long a tool ran: from its tool_start to its result.
            if isinstance(ev, dict) and ev.get("call_id") is not None:
                _key = (ev["call_id"], ev.get("name"))
                if ev.get("type") == "tool_start":
                    _started[_key] = time.monotonic()
                elif ev.get("type") == "tool" and _key in _started:
                    ev.setdefault("secs", round(time.monotonic() - _started.pop(_key), 1))
            # The model's own words for a shell call ride on its events.
            _said = getattr(st, "step_said", None)
            if (_said and _said[1] and isinstance(ev, dict)
                    and ev.get("type") in ("tool", "tool_start")
                    and ev.get("name") == _said[0] and not ev.get("description")):
                ev["description"] = _said[1]
            if isinstance(ev, dict) and ev.get("type") == "done" and not _tidied:
                _tidied = True       # the turn's own throwaway files leave the repo first
                try:
                    from ._turn._scratch_tidy import tidy
                    _t = tidy(st, cwd)
                    if _t:
                        action_log.observe(_alog_run, _t)
                        yield _t
                except Exception:  # noqa: BLE001 — tidying never breaks a turn
                    pass
            action_log.observe(_alog_run, ev)
            rec.observe(ev)
            if isinstance(ev, dict):
                if ev.get("type") == "message" and not ev.get("supplementary"):
                    _answer = ev.get("text")
                    # A question back to the user, a stop, a give-up or a
                    # failed model call is not an answer to carry on from;
                    # the turn's LAST message decides.
                    _unfinished = bool(ev.get("awaiting_input")) or str(
                        _answer or "").lstrip().startswith(("(stopped", "⚠"))
                elif ev.get("type") == "stopped":
                    _unfinished = True
            yield ev
    finally:
        inner.close()
        rec.finish()
        action_log.end_run(_alog_run)
        try:
            from aiforge_core.runtime import chat_compact
            chat_compact.clear(session_id)
        except Exception:  # noqa: BLE001
            pass
        if _carry_on:
            try:
                # An unfinished turn (a question back, a stop, a failure) is
                # carried too: the next message is usually the answer or the
                # correction, and it must see what was tried. Dropping it left
                # only the final texts, so the same mistake was made again.
                chat_transcript.save(session_id, _asked, st.convo,
                                     answer=(_unfinished_answer(_answer)
                                             if _unfinished else _answer),
                                     role=role)
            except Exception:  # noqa: BLE001 — keeping it never breaks a turn
                pass
        ctx_ratio.unbind(_ratio_tok)


def _unfinished_answer(answer) -> str:
    """The closing line a carried unfinished turn ends on: its own text (the
    question, the stop note) marked as unfinished."""
    from aiforge_core.runtime.chat_transcript import UNFINISHED_MARK
    text = str(answer or "").strip()
    head = UNFINISHED_MARK
    return f"{text}\n\n{head}" if text else head


class _NoActionLog:
    """Stands in when the action log cannot even be imported: a turn runs
    without it rather than not at all."""

    @staticmethod
    def begin_run(_session_id):
        return None

    @staticmethod
    def observe(_run, _ev) -> None:
        return None

    @staticmethod
    def end_run(_run) -> None:
        return None

    @staticmethod
    def ensure_pinned(_st) -> bool:
        return False


def _action_log():
    try:
        from aiforge_core.runtime import action_log
        return action_log
    except Exception:  # noqa: BLE001 — the log never breaks a turn
        return _NoActionLog


def _drive(st, cwd, role, complete_fn, session_id, builder, strict_finish):
    """The loop proper: steps until the turn ends (see ``run_chat_agent``)."""
    n = 0
    from aiforge_core.runtime import cmd_jobs
    action_log = _action_log()
    _jobs_turn = None
    try:
        # Inside the try: a prelude that raises (or a closed stream) still
        # ends the turn's jobs and restores the turn token.
        _jobs_turn = cmd_jobs.begin_turn()
        yield from _emit_loop_prelude(st)
        while True:
            n += 1
            # A condense or a restart rebuilt the context: the action log goes
            # back into the context note (one cheap look per step otherwise).
            action_log.ensure_pinned(st)
            # A batch of reads from the last reply runs without asking the model
            # again; each still passes every gate in _dispatch_step. When the
            # first call was batchable, those reads already started beside it.
            # When it was a write, an edit, or a command, they start now that
            # it has finished, so they still overlap one another.
            if (st.pending_steps
                    and _batch_mod._batch_stop_reason(st, n, session_id) is None):
                try:
                    _batch_mod._start_parallel_reads(st)
                except Exception:  # noqa: BLE001
                    _batch_mod._cancel_early_reads(st)
            out = _pop_queued_step(st, n, session_id)
            if out is None:
                out, _sig = yield from _step_prologue(
                    st, n, cwd, role, complete_fn, session_id, builder)
                if _sig == "return":
                    return
                if _sig == "continue":
                    continue
                _queue_batched_reads(st, n, out)
            _sig = yield from _dispatch_step(
                st, out, n, cwd, role, complete_fn, session_id, builder, strict_finish)
            if _sig == "return":
                return
            if _sig == "continue":
                continue
    finally:
        # However the turn ends (answer, a pause for the user, a closed
        # stream), batched reads still waiting for a worker never run.
        _cancel_early_reads(st)
        # No loop reads goal edits now (a team run goes on after its doer).
        if session_id is not None:
            from aiforge_core.runtime import chat_interject as _ci
            _ci.set_goal_reader(session_id, False)
        # Commands this turn handed back to the model (still running at a
        # check-in) end with it; an explicit background command does not.
        try:
            if _jobs_turn is not None:
                cmd_jobs.end_turn(_jobs_turn)
        except Exception:  # noqa: BLE001
            pass
        # The approaches this turn found not to work outlive it: the next
        # turn (and every condense of it) is told not to repeat them.
        try:
            from aiforge_core.runtime import chat_lessons
            chat_lessons.note_failed(getattr(st, "session_id", None),
                                     getattr(st, "failed_approaches", None))
        except Exception:  # noqa: BLE001
            pass
        # Nor does its condense summary / test-gaming baseline.
        try:
            from ._context._compaction import release_run
            _kept = release_run(getattr(st, "compact_key", None),
                                getattr(st, "convo", None))
            if _kept is not None:
                st.convo = _kept
        except Exception:  # noqa: BLE001
            pass
        try:
            from aiforge_core.runtime.gaming_changes import release
            release(getattr(st, "gaming_base", None))
        except Exception:  # noqa: BLE001
            pass
