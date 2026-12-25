"""Handling the model's non-tool replies: finals (verify-on-final, false-claim
guard, final nudges, turn summary, next-step suggestion) and narration
without an action."""
from __future__ import annotations

import contextlib
import contextvars
import os
import re
import subprocess
import threading
import time

from .._context import (
    _fire_stop,
    _repo_name,
    _text_of,
)
from .._guards import (
    EchoGuard,
    ExternalClaimGuard,
    FileEditClaimGuard,
    UnchangedFileClaimGuard,
    UnpassedCheckGuard,
    ZeroEditGuard,
    run_guards,
)
from .._guards.rules import RuleBreakGuard
from .._guards.targets import TargetReaskGuard
from .._prompt import _strip_reasoning_prefix
from .._registry import (
    _BUILDER_FINALIZE_TOOL,
)
from ._escalate import pause_on_stuck
from ._stuck.detect import detect
from ._stuck.ladder import change_approach
from ._outcomes import _verify_on_final
from ._shared import (
    _THE_FINALIZE_TOOL,
    _log,
)
from ._tasks import board_nudge_allowed, open_for_final, open_items, unfinished_reminder


def _final_nudges(st, step, builder, strict_finish, _asks):
    """Pre-accept FINAL nudges: builder-not-finalized reminder, implicit-final
    doer nudge (strict_finish), and the one-time multi-ask completeness gate.
    Returns continue to loop again, or None to proceed."""
    # A reply that is only the system's `[did: …]` action log is not an answer
    # (strip it, make the model do the work); "I created the Confluence page"
    # with no successful Confluence/Jira call this turn is not true (make it
    # call the tool, or say so).
    _sig = yield from run_guards(st, step, [EchoGuard(),
                                            ExternalClaimGuard(builder)])
    if _sig == "continue":
        return "continue"
    # In a builder session, a "final" BEFORE the finalize tool succeeded
    # means the model narrated/stalled ("let me test what's happening…")
    # instead of building the artifact — don't end the interview with
    # nothing created. Nudge it to call the finalize tool and continue the
    # loop (bounded so a model that truly can't finalize still exits).
    if builder and not st.builder_finalized and st.builder_final_tries < 2:
        st.builder_final_tries += 1
        _fin = _BUILDER_FINALIZE_TOOL.get(builder, _THE_FINALIZE_TOOL)
        if step.get("text"):
            yield {"type": "thought", "text": step["text"]}
        st.convo.append({"role": "user", "content":
            f"[system reminder] You stopped without creating the {builder}. "
            f"Call `{_fin}` NOW with the collected values to finish — do "
            f"not just narrate or 'test'. If ONE required value is genuinely "
            f"missing, ask only for that, then finalize."})
        return "continue"
    # Doer guard: an IMPLICIT final (bare prose, no explicit `FINAL:`
    # marker) from a work-producing run (strict_finish — the text-doer /
    # subtask path) is almost always premature narration ("let me test…"),
    # not a real answer. Nudge to act/finish instead of ending with no work.
    # Bounded by continue_nudges so a model that truly can't finish still
    # exits. Interactive chat / generic callers (strict_finish=False) keep
    # bare prose as the legitimate answer — unchanged.
    if step.get("implicit") and strict_finish and not builder:
        st.continue_nudges += 1
        if st.continue_nudges <= 2:
            if step.get("text"):
                yield {"type": "thought", "text": step["text"]}
            st.convo.append({"role": "user", "content":
                "You narrated but did NOT emit an ACTION or an explicit "
                "`FINAL:` line. Continue: take the next ACTION (tool call) "
                "to make progress, or output `FINAL: <answer>` ONLY when "
                "the work is actually done. Do not just narrate or 'test'."})
            return "continue"
    # A command this turn handed back is still running: an answer now would
    # report its output so far as the result (live: "batch 29/40" given as
    # the end of a 40-batch job). One nudge; the model may still answer —
    # the jobs are then promoted to background jobs (_handle_final), so
    # "still running" stays true after the turn ends.
    if not getattr(st, "running_job_nudged", False):
        try:
            from aiforge_core.runtime import cmd_jobs
            live = cmd_jobs.turn_running()
        except Exception:  # noqa: BLE001 — never block an answer on this
            live = []
        if live:
            st.running_job_nudged = True
            ids = ", ".join(str(j.key) for j in live)
            if step.get("text"):
                yield {"type": "thought", "text": step["text"]}
            st.convo.append({"role": "user", "content":
                f"[harness — not the user] Command(s) {ids} you started are "
                "STILL RUNNING, so their output so far is not the result. "
                "command_wait for them before answering, or command_kill "
                "them — or, if the answer does not depend on them, answer "
                "now: they will keep running as background jobs (Stop ends "
                "them) and their result is posted to this chat when they "
                "finish. Say plainly that they are still running."})
            return "continue"
    _sig = yield from _not_a_harness_line(st, step)
    if _sig:
        return _sig
    _sig = yield from _wait_for_own_jobs(st, step)
    if _sig:
        return _sig
    _sig = yield from _not_from_a_toolless_reply(st, step, builder)
    if _sig:
        return _sig
    _sig = yield from _do_what_you_said(st, step, builder, strict_finish)
    if _sig:
        return _sig
    # An answer that asks the user to choose what they already chose this turn.
    from . import _ask_wait
    _sig = yield from _ask_wait.answered_gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    # What the request spells out (names, signatures, files) must be in the
    # code: checked with ast, before the model is asked.
    from . import _contract_gate
    _sig = yield from _contract_gate.gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    # The request's own example values must be in the turn's tests.
    from . import _example_gate
    _sig = yield from _example_gate.gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    # Existing tests must still check what they checked before the request.
    from . import _test_guard
    _sig = yield from _test_guard.gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    _sig = yield from _test_guard.missing_tests_gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    _sig = yield from _test_guard.unrun_tests_gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    # ... and they must hold when RUN: the request's call examples, and an
    # import of each changed module, in the turn's own test environment.
    from . import _spec_run
    _sig = yield from _spec_run.gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    # The wording rules above are free and catch the plain cases; what they
    # miss is asked of the model once: is the request done?
    from . import _done_check
    _sig = yield from _done_check.gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    # A big request answered with more than half the time left: one pass of
    # every requirement against the tests first.
    from . import _done_watch
    _sig = yield from _done_watch.review_gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    # A big request: one fresh read of the request against the change (the
    # turn's own tests only check its own reading of the spec).
    from . import _spec_audit
    _sig = yield from _spec_audit.gate(st, step, builder, strict_finish)
    if _sig:
        return _sig
    # Task board gate: the model planned items and some are still open. A
    # long run must not stop to report half the work; bounded so a model
    # that cannot finish still exits.
    _left = open_for_final(st)
    from ._done_check import judged_done
    if judged_done(st):
        # the done check judged this very reply done: the request's parts are
        # its call (the close-out flips them); only the model's own items hold
        from ._tasks import open_planned
        _left = open_planned(st.board)
    if ((st.board_used or getattr(st, "board_touched", False)) and _left
            and not builder and not st.readonly_mode and board_nudge_allowed(st)):
        if step.get("text"):
            yield {"type": "thought", "text": step["text"]}
        yield {"type": "thought", "role": "system",
               "text": f"☐ {len(_left)} task(s) still open — continuing"}
        st.convo.append({"role": "user",
                         "content": unfinished_reminder(st.board, _left)})
        return "continue"
    # A finished answer is the answer. The task board above is the check,
    # and it does not ask the model to resend the same text as FINAL.
    return None


#: Opens that line (so a copy of it in a later answer can be taken out).
_OPEN_ITEMS_HEAD = "Not done from the task list:"
#: ... when the model never marked any of them: some may well be done.
_UNCONFIRMED_HEAD = "Not confirmed as done:"
#: Opens the line naming what the request spells out and the code lacks.
_CONTRACT_HEAD = "Missing from what the request names:"


def _strip_own_notes(text: str) -> str:
    """``text`` without a copy of the harness's own closing lines (the model
    sees them in the history and may write them again)."""
    from ._done_check import UNFINISHED_HEAD
    heads = "|".join(re.escape(h) for h in (_OPEN_ITEMS_HEAD, _UNCONFIRMED_HEAD, _CONTRACT_HEAD,
                                              UNFINISHED_HEAD))
    return re.sub(rf"\n*^_(?:{heads})[^\n]*_[ \t]*$", "", text or "", flags=re.M).rstrip()


def _open_items_note(st, builder, text: str = "") -> str:
    """The task-board items an answer leaves open, named in the answer: the
    board gate reminds a bounded number of times, and after that the turn
    ended with them open and nothing said."""
    try:
        if (builder or getattr(st, "readonly_mode", False) or getattr(st, "plan_mode", False)
                or str(text or "").rstrip().endswith("?")):
            return ""               # a plan presents them; a question waits on the user
        out = ""
        left = open_for_final(st)
        worked = st.board_used or getattr(st, "board_touched", False)
        head = _OPEN_ITEMS_HEAD
        from ._done_check import parts_may_close
        if not parts_may_close(st):
            # The request's parts were not closed out: they are named too,
            # also on a turn that never touched the board.
            left, worked = open_items(st.board), True
            if not getattr(st, "board_touched", False):
                head = _UNCONFIRMED_HEAD
        if left and worked:
            names = "; ".join(str(st.board[s].get("title") or s) for s in left[:6])
            more = f" and {len(left) - 6} more" if len(left) > 6 else ""
            out = f"\n\n_{head} {names}{more}._"
        # The spec check's send-backs ran out with names still missing: the
        # answer says so, never "done" over them.
        gaps = getattr(st, "contract_gaps", None) or []
        if gaps:
            more = f" and {len(gaps) - 6} more" if len(gaps) > 6 else ""
            from ._contract_gate import _bare
            out += f"\n\n_{_CONTRACT_HEAD} {'; '.join(_bare(g) for g in gaps[:6])}{more}._"
        return out
    except Exception:  # noqa: BLE001 — the line never blocks an answer
        return ""


def _is_clean_tree(cwd) -> bool:
    """True only when ``cwd`` IS a git repo AND has nothing uncommitted.

    Deliberately NOT ``_worktree_fingerprint(cwd) == ""``: that helper returns
    "" for a clean tree *and* for "not a git repo / git unavailable", and its
    own docstring warns that "" means "no signal", never "clean". Reusing it
    here would let a tier-2 prediction act automatically in a directory with no
    undo at all — precisely the case the clean-tree rule exists to exclude.

    Anything unclear answers False, which costs an offer instead of an action.
    """
    if not cwd:
        return False
    try:
        # --no-optional-locks: this runs on a side thread while the next turn
        # may already be writing; a status must never take index.lock.
        out = subprocess.run(["git", "--no-optional-locks", "status",
                              "--porcelain"], cwd=str(cwd),
                             capture_output=True, text=True, timeout=5)
    except Exception:  # noqa: BLE001 — a git hiccup must never break the turn
        return False
    return out.returncode == 0 and not out.stdout.strip()


def _turn_summary(st) -> str:
    """One line naming what this turn actually did, for the prediction prompt.

    Read off ``action_counts``, which the loop already maintains — the
    alternative is a second tally that drifts from the first.
    """
    try:
        counts = getattr(st, "action_counts", None) or {}
        names = list(dict.fromkeys(str(k).split("|", 1)[0]
                                   for k, v in counts.items() if v))
    except Exception:  # noqa: BLE001
        return ""
    return ", ".join(names[:8])


def _last_user_message(st) -> str:
    try:
        for m in reversed(list(getattr(st, "convo", []) or [])):
            if isinstance(m, dict) and m.get("role") == "user":
                # _text_of takes the whole MESSAGE, not its content: it handles
                # the multimodal list form a vision turn rewrites content into.
                # (without the prompt-block note the harness added after them)
                from ._convo import strip_turn_note
                return strip_turn_note(_text_of(m)).strip()[:2000]
    except Exception:  # noqa: BLE001 — a malformed convo predicts nothing
        return ""
    return ""


def _predict_next_step(message: str, did: str, cwd):
    """The prediction, or None. Split out so a test can replace exactly this.

    The kill switch is honoured BEFORE the context is gathered. ``_is_clean_tree``
    shells out to the VCS on every turn end, so building the argument first meant
    a disabled feature still paid for a subprocess per turn — "off" has to mean
    it costs nothing, not merely that it emits nothing.

    Not recorded here (``store=False``): ``_collect_suggestion`` records only
    the prediction it actually emits.
    """
    from aiforge_core.runtime import next_step
    from aiforge_core.runtime.next_step import _predict as _np

    if _np._disabled():
        return None
    return next_step.predict({"message": message, "did": did,
                              "repo": _repo_name(str(cwd or "")),
                              "clean_tree": _is_clean_tree(cwd)}, store=False)


def _suggest_grace_s() -> float:
    """How long the end of a turn waits, AFTER ``done``, for the prediction
    before dropping it (see ``_suggest_wait``: default 3 s). The prediction
    started beside the answer, so it has had the whole answer's time too."""
    from ._suggest_wait import after_done_grace_s
    return after_done_grace_s()


def _start_suggestion(message: str, did: str, cwd):
    """Start the prediction (LLM call + clean-tree probe) on a side thread, so
    it overlaps the answer being streamed instead of holding ``done`` back.
    Returns a handle for ``_collect_suggestion``, or None when disabled.

    The call is bound to its own cancel token, set when the prediction is
    dropped, so an abandoned request does not keep a single-slot local model
    busy into the next turn."""
    from aiforge_core.runtime.next_step import _predict as _np

    if _np._disabled():
        return None
    ready, cancel, box = threading.Event(), threading.Event(), {}

    def _run():
        try:
            with contextlib.suppress(Exception):  # uncancellable is still correct
                from aiforge_core.llm import client as _client
                _client.set_cancel_event(cancel)
            box["p"] = _predict_next_step(message, did, cwd)
        except Exception as exc:  # noqa: BLE001 — a prediction never breaks a turn
            _log.debug("next_step: prediction skipped: %s", exc)
        finally:
            ready.set()

    # copy_context: the LLM call is metered/attributed via contextvars.
    threading.Thread(target=contextvars.copy_context().run, args=(_run,),
                     name="aiforge-next-step", daemon=True).start()
    return ready, cancel, box, message, cwd, time.monotonic()


def _cancel_suggestion(handle) -> None:
    """Abort the prediction's in-flight call (a no-op once it has finished)."""
    if handle is not None:
        handle[1].set()


def _collect_suggestion(handle, session_id=None):
    """Yield at most one ``suggestion`` event: the prediction if it is ready
    within the grace, else nothing. Never raises. A late prediction is
    cancelled and dropped unrecorded — the user never saw it, so it must not
    suppress a repeat. Stop or a new message ends the wait at once."""
    if handle is None:
        return
    try:
        yield from _ready_suggestion(handle, session_id)
    finally:
        _cancel_suggestion(handle)


def _ready_suggestion(handle, session_id=None):
    from ._suggest_wait import await_ready
    ready, _cancel, box, message, cwd, t0 = handle
    grace = _suggest_grace_s()
    if not await_ready(ready, session_id, grace):
        # info, not debug: a grace the model never meets is a dead feature,
        # and it should be visible as one.
        _log.info("next_step: suggestion dropped — not ready %.1fs after the "
                  "answer (grace %.1fs)", time.monotonic() - t0, grace)
        return
    p = box.get("p")
    if p is None:
        return
    try:
        from aiforge_core.runtime import chat_private, next_step
        if not chat_private.current():
            next_step.remember(p, {"message": message,
                                   "repo": _repo_name(str(cwd or ""))})
        ev = p.as_event()
    except Exception as exc:  # noqa: BLE001 — a prediction never breaks a turn
        _log.debug("next_step: suggestion skipped: %s", exc)
        return
    yield ev


def _endpoint_one_slot() -> bool:
    """The prediction would queue behind chat on a one-slot server (see
    ``llm/slots.py``; unknown is one slot). The extra call is then skipped."""
    try:
        from aiforge_core.llm import slots
        role = os.environ.get("AIFORGE_PREDICT_ROLE", "enhancer")
        return not slots.parallel_ok(role, slots.CHAT_ROLE)
    except Exception:  # noqa: BLE001
        return True


def _emit_suggestion(message: str, did: str, cwd):
    """Yield at most one ``suggestion`` event. Never raises.

    Emitted AFTER ``done``. A prediction that is slow, wrong or broken costs
    the user nothing: it is waited for at most ``AIFORGE_PREDICT_AFTER_DONE_S``
    (default 3 s), then dropped.
    """
    yield from _collect_suggestion(_start_suggestion(message, did, cwd))


def _handle_final(st, step, builder, strict_finish, plan_mode, readonly_mode,
                  cwd, _asks, _wt_fp0):
    """Handle a FINAL step: builder-not-finalized nudge, implicit-final doer
    nudge, task-board gate, claim-vs-reality guard, and the
    progress-gated verify→fix loop — then accept (fire stop + emit the answer).
    Returns "continue"/"return"."""
    from . import _plan_first
    _sig = yield from _plan_first.on_text(st, step)
    if _sig == "continue":
        return "continue"
    if getattr(st, "deadline_final", None) is None:
        _sig = yield from _finish_checks(st, step, builder, strict_finish, plan_mode,
                                         readonly_mode, cwd, _asks, _wt_fp0)
        if _sig == "continue":
            return "continue"
    # (the turn's time is up: the forced answer is the answer; a send-back
    # here would only be cut off by the deadline one step later)
    return (yield from _accept_final(st, step, builder, strict_finish, plan_mode,
                                     readonly_mode, cwd, _asks, _wt_fp0))


def _finish_checks(st, step, builder, strict_finish, plan_mode, readonly_mode,
                   cwd, _asks, _wt_fp0):
    """The checks a FINAL must pass; "continue" when one sends it back. The
    first send-back keeps the answer's code (``_checkpoint``) so the extra
    round can be undone when it makes the tests worse."""
    _sig = yield from _finish_checks_inner(st, step, builder, strict_finish, plan_mode,
                                           readonly_mode, cwd, _asks, _wt_fp0)
    if _sig == "continue" and not (builder or plan_mode or readonly_mode):
        try:
            from . import _checkpoint
            _checkpoint.save(st, cwd, "the harness asked for more work on a finished answer")
        except Exception:  # noqa: BLE001 — a checkpoint never blocks a turn
            pass
    return _sig


def _finish_checks_inner(st, step, builder, strict_finish, plan_mode, readonly_mode,
                         cwd, _asks, _wt_fp0):
    """The checks themselves (see ``_finish_checks``)."""
    _sig = yield from _final_nudges(st, step, builder, strict_finish, _asks)
    if _sig == "continue":
        return "continue"
    _sig = yield from run_guards(st, step, [
        FileEditClaimGuard(cwd, readonly_mode, builder, _wt_fp0),
        ZeroEditGuard(cwd, readonly_mode, builder, plan_mode, _asks, _wt_fp0,
                      strict=strict_finish),
        # A turn that DID change files: the answer against the disk (a file
        # named as changed that no write touched) and against the turn's own
        # commands (a check that failed after the last change).
        UnchangedFileClaimGuard(cwd, readonly_mode, builder, plan_mode),
        UnpassedCheckGuard(readonly_mode, builder, plan_mode),
        # The answer asks the user for a target that is already on disk. Free
        # (regex + one index read), so it runs before the rule check's LLM
        # call, which is wasted when the answer is sent back anyway.
        TargetReaskGuard(),
        # A command that did what one of the user's rules forbids.
        RuleBreakGuard(cwd, readonly_mode, builder, plan_mode)])
    if _sig == "continue":
        return "continue"
    _sig = yield from _verify_on_final(st, step, cwd, plan_mode, builder)
    if _sig == "continue":
        return "continue"
    return None


def _accept_final(st, step, builder, strict_finish, plan_mode, readonly_mode,
                  cwd, _asks, _wt_fp0):
    """FINAL accepted: close out the tracker, fire Stop, emit the answer."""
    # FINAL accepted on a multi-part turn: close out the tracker so
    # the dock never ends with stale pending items the model forgot
    # to flip.
    from . import _done_check
    _unfinished = _done_check.unfinished_note(st)
    try:
        # (Not over a "done": that check saw the red run and judged it to be
        # beside the request.)
        if not (_done_check.judged_done(st) and _done_check.parts_may_close(st)):
            from ._items import reopen_red
            yield from reopen_red(st)
    except Exception:  # noqa: BLE001 — the board never blocks an answer
        pass
    # Not when the done check ran and gave no "done" (unfinished, timeout,
    # failure): the parts stay open and the answer says which are not done,
    # rather than a dock and board that claim they are.
    if _asks and not _unfinished and _done_check.parts_may_close(st):
        _closing = []
        for _i in range(len(_asks)):
            _slug = f"part-{_i + 1}"
            if st.board.get(_slug, {}).get("status") in ("failed", "skipped"):
                continue            # the model said so; don't overwrite it
            if st.board.get(_slug, {}).get("redo") \
                    and st.board[_slug].get("status") != "done":
                continue            # the user asked for it again; not redone
            _closing.append(_slug)
        _evs = {}
        try:
            from ._evidence import for_parts
            _evs = dict(for_parts(st, _closing))
        except Exception:  # noqa: BLE001 — evidence never blocks an answer
            pass
        for _slug in _closing:
            if _slug in st.board:
                # the board says so too: the closing note and the next turn
                # read the board, not the dock
                st.board[_slug]["status"] = "done"
            yield {"type": "subtask_update", "slug": _slug, "status": "done",
                   **({"evidence": _evs[_slug]} if _slug in _evs else {})}
    _fire_stop("final", cwd)
    if plan_mode:
        try:
            from .._pause import save as _save_pause
            _save_pause(getattr(st, "session_id", None), st.convo,
                        asked=bool(getattr(st, "plan_asked", False)))
        except Exception:  # noqa: BLE001
            pass
    # done goes out before any next-step prediction; a one-slot server skips it.
    _sugg = None if _endpoint_one_slot() else _start_suggestion(
        _last_user_message(st), _turn_summary(st), cwd)
    # Still-running handed-off jobs outlive this answer as background jobs
    # (end_turn would otherwise kill what the answer calls "still running").
    from aiforge_core.runtime import cmd_jobs_promote as _promote
    _promoted = _promote.promote_turn_jobs()
    step["text"] = _strip_own_notes(step.get("text") or "")
    # The extra round after a send-back made the tests worse: its code goes,
    # the answer's code comes back (before the facts below are measured).
    if not (builder or plan_mode or readonly_mode):
        try:
            from . import _checkpoint
            _back = _checkpoint.restore_if_worse(st, cwd)
            if _back:
                step["text"] = _back + (step.get("text") or "")
        except Exception:  # noqa: BLE001 — never blocks the answer
            pass
    _bg_note = (_unfinished + _open_items_note(st, builder, step["text"])
                + _promote.answer_suffix(_promoted))
    # One factual line about what this turn leaves behind (commands still
    # running, uncommitted files, temp paths): from the cleanup inventory,
    # never from the model. Empty when nothing is left.
    try:
        from aiforge_core.runtime import action_log as _alog
        _bg_note += _alog.final_suffix(
            getattr(st, "session_id", None), cwd,
            skip_jobs=[getattr(j, "key", "") for j in _promoted[:4]])
    except Exception:  # noqa: BLE001 — the line never blocks an answer
        pass
    # What the harness measured in this turn (files, commits, commands), so
    # "done" / "already done" / "nothing changed" can be read against it.
    from .._guards import scope_net as _sn
    _sn_paths: list = []
    if not (strict_finish or builder or plan_mode):
        from aiforge_core.runtime import turn_facts_line as _facts
        # The block is the harness's: one the model copied from an earlier
        # answer is taken out before the measured one goes in.
        step["text"] = _facts.strip_copied(step.get("text") or "")
        _bg_note = _facts.suffix(getattr(st, "session_id", None), cwd,
                                 getattr(st, "head0", None), _wt_fp0 or "") + _bg_note
        # Files changed under work the model added itself (scope net): named
        # at the end of the answer, with a revert offer in the UI.
        try:
            if _sn.enabled() and not readonly_mode:
                _changed = _facts.changed_paths(cwd, getattr(st, "head0", None),
                                                getattr(st, "session_id", None),
                                                _wt_fp0 or "") or set()
                _sn_prefix = _sn.prefix_of(cwd)
                _sn_paths = _sn.without_prior_work(
                    _sn.unrequested(st, _changed, _sn_prefix), _sn_prefix, _wt_fp0 or "")
                _bg_note = _bg_note + _sn.block(_sn_paths)
        except Exception:  # noqa: BLE001 — the net never blocks an answer
            _sn_paths = []
    # A change refused in a read-only folder this turn: the user is asked
    # by the harness, in words they can answer, whatever the model wrote.
    try:
        from aiforge_core.runtime import repo_roles as _roles
        _bg_note += _roles.final_note(getattr(st, "roles_refused", None),
                                      getattr(st, "session_id", None),
                                      step.get("text") or "")
    except Exception:  # noqa: BLE001 — the note never blocks an answer
        pass
    if not (builder or plan_mode):
        # What this answer is based on, from the harness's own record — shown
        # under it so "done" never has to be taken on the model's word.
        try:
            from ._evidence import for_answer
            _tev = for_answer(st)
            if _tev:
                yield {"type": "turn_evidence", "evidence": _tev}
        except Exception:  # noqa: BLE001
            pass
    try:
        yield {"type": "message",
               "text": _strip_reasoning_prefix(step["text"]) + _bg_note}
        yield {"type": "done"}
        # Offer to save this turn's green build/test commands as recipes —
        # after done so the card never delays the answer.
        if not (strict_finish or builder or plan_mode or readonly_mode):
            yield from _recipe_offer_events(st, cwd)
        if _sn_paths:
            yield _sn.event(st, _sn_paths)
        # The run stays open after done until the producer finishes, and the
        # UI applies a suggestion that arrives then. Wait out the rest of the
        # grace here: the answer is already on screen.
        yield from _collect_suggestion(_sugg, getattr(st, "session_id", None))
    finally:
        _cancel_suggestion(_sugg)
    return "return"


def _recipe_offer_events(st, cwd: str):
    """Cards offering to save this turn's green build/test commands as recipes."""
    try:
        from aiforge_core.runtime import action_log, recipes, repo_ident
        if not recipes.enabled():
            return
        root = repo_ident.git_toplevel(cwd) or cwd
        # The cwd is made relative to the checkout the commands ran in: the
        # chat worktree, not the main repo the store is looked up under.
        offers = recipes.offers(root, action_log.live_steps(getattr(st, "session_id", None)),
                                run_root=recipes.exec_root(cwd))
    except Exception:  # noqa: BLE001 — an offer never breaks an accepted answer
        return
    for offer in offers:
        yield {"type": "recipe_offer", **offer}


#: An answer that defers the work to a command still running.
_WAITING_RE = re.compile(
    r"\b(?:I(?:'ll| will) )?(?:report back|let you know|keep you posted|get back to you)"
    r"|\bI(?:'ll| will) (?:report|update you|follow up|poll|continue|proceed|run)\b[^.]{0,60}"
    r"\b(?:once|when|after|as soon as)\b"
    r"|\b(?:as soon as|once|when) (?:it|this|that|the \w+) (?:finishes|completes|is done|is ready)"
    r"[^.]{0,40}\bI(?:'ll| will)\b"
    r"|\bI(?:'m| am) (?:polling|waiting for)", re.I)
#: How often one turn is sent back to wait instead of answering.
_BG_WAIT_NUDGES = 3


def _job_note_holds(st) -> bool:
    from ._done_check import job_note_holds
    return job_note_holds(st)


def _wait_for_own_jobs(st, step):
    """An answer that defers the work to a command of this chat that is
    still running. Returns "continue" (sent back to wait), else None."""
    # "I will report when it finishes" while the job is still running: once
    # the turn ends nothing wakes the agent when it finishes (its result is
    # only posted to the chat), so the work stops there. Make it wait.
    text = str(step.get("text") or "")
    if (getattr(st, "bg_wait_nudges", 0) < _BG_WAIT_NUDGES
            and not getattr(st, "plan_mode", False) and not getattr(st, "readonly_mode", False)
            # The running-job nudge already told it it may answer now (for
            # as long as that command runs).
            and not _job_note_holds(st)
            and _WAITING_RE.search(text)):
        try:
            from aiforge_core.runtime import cmd_jobs
            turn = cmd_jobs._TURN.get()
            # Background commands only (never a `serve` service, which is
            # meant to keep running): one this turn started, or one the
            # answer names.
            live = [j for j in cmd_jobs.running()
                    if str(j.key).startswith("bg-")
                    and (getattr(j, "turn", None) is turn and turn is not None
                         or re.search(rf"\b{re.escape(str(j.key))}\b", text))]
        except Exception:  # noqa: BLE001 — never block an answer on this
            live = []
        if live:
            st.bg_wait_nudges = getattr(st, "bg_wait_nudges", 0) + 1
            ids = ", ".join(str(j.key) for j in live[:4])
            first = str(live[0].key)
            if step.get("text"):
                yield {"type": "thought", "text": step["text"]}
            yield {"type": "thought", "role": "system",
                   "text": f"⏳ waiting for {ids} instead of ending the turn"}
            st.convo.append({"role": "user", "content":
                f"[harness — not the user] Your answer says you will carry on "
                f"after {ids} finishes, but if you end the turn now nothing "
                f"wakes you when it does — the work stops here. Wait for it "
                f'now: command_wait {{"id": "{first}", "max_s": 600}} (call it '
                f"again if it is still running), then continue the task. End "
                f"the turn only when the task is done or you need the user."})
            return "continue"
    return None


#: An answer that only announces work still to do ("I need to fix X, rebuild
#: it and run the tests") ...
_WORK = (r"(?:fix|rebuild|build|run|rerun|re-run|test|check|update|apply|implement|add|"
         r"write|patch|edit|deploy|commit|push|verify|investigate|debug|create|change|"
         r"refactor|start|restart|retry|try|install|set up|setup|migrate|clean|remove|"
         r"delete|move|rename|wire|hook|finish|complete|continue|proceed|work)")
_INTENT_RE = re.compile(
    r"^\W{0,3}(?:I(?:'m| am) (?:working through|working on|going to|about to|now going)|"
    r"I (?:need|still need|have) to\b|"
    r"(?:I(?:'ll| will)|Next,? I(?:'ll| will)?|Now,? I(?:'ll| will)|Let me) (?:now |next |then |first )?"
    + _WORK + r"\b)", re.I)
#: ... and says nothing was finished.
_DONE_RE = re.compile(
    r"\b(?:done|completed|finished|fixed|passed|passing|succeeded|works now|"
    r"all \d+ tests|here(?:'s| is| are) (?:the|a|what|how)|the (?:cause|problem|issue) "
    r"(?:is|was)|summary|blocked|cannot|can't|need (?:you|your)|"
    r"which (?:one|option)|should I|do you want)\b|\?", re.I)
#: How often in a row one turn is sent back to do it.
_INTENT_NUDGES = 2
#: The LAST sentence says it is about to act ("Let me fix it.", "I'll fix that
#: now."): the answer explains, then stops where the work should start.
_TRAILING_INTENT_RE = re.compile(
    r"^(?:so |now |ok(?:ay)?,? )?(?:"
    r"(?:let me|i(?:'ll| will)|i(?:'m| am) going to|next,? i(?:'ll| will)?|now i(?:'ll| will)) "
    r"(?!know\b|keep\b|leave\b|wait\b|stop\b|let you\b|explain\b|describe\b|"
    r"summari[sz]e\b|clarify\b|note\b|answer\b|use\b|be\b|recap\b|remind\b|mention\b|look forward\b|"
    r"not\b|skip\b|report\b|share\b|post\b[^.]*\bnext message|follow up\b|"
    r"have to (?:stop|leave|skip|ask|wait)\b|need (?!to\b))\w+"
    r")\b[^!?]*?[.!]?$", re.I)
#: "Both fixes will happen." — the sentence ends there.
_WILL_HAPPEN_RE = re.compile(
    r"^(?:both |all |the |these |those )?(?:\w+ ){0,3}(?:fix(?:es)?|changes?|steps?|parts?) "
    r"will (?:happen|be done|follow)\s*[.!]?$", re.I)
#: An aside in brackets: "blocked" in "Let me kill this poll (the remote
#: command is just blocked on the sleep) and check" is not the agent blocked.
_ASIDE_RE = re.compile(r"\([^()]*\)")
#: ... unless it is an offer or waits on someone ("I'll push it if you want").
_CONDITIONAL_RE = re.compile(
    r"\b(?:if|once|when|after|unless|later|tomorrow|approve|approval|confirm|you)\b", re.I)


def _last_sentence(text: str) -> str:
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text.strip()) if p.strip()]
    return parts[-1] if parts else ""


#: One kind of send-back, at most this often in a turn.
_SEND_BACKS_PER_TURN = 20


def _acted_mark(st):
    """Changes whenever the turn runs another action."""
    counts = getattr(st, "action_counts", None) or {}
    try:
        return (sum(counts.values()), next(reversed(counts), None))
    except Exception:  # noqa: BLE001
        return None


#: Content gates (did the work get done?) share one budget per finish
#: attempt: each gate had its own cap and they added up — a model sent back
#: by the spec gate, then the done check, then the board, then the verify
#: loop spent rounds no other harness asks for (OpenCode, Codex, OpenHands
#: end on the first text reply; SWE-agent reviews a submit once). Safety
#: gates (rule breaks, false claims, running jobs, builder, a reply that only
#: announces its next step) keep their own.
_SHARED_GATES = frozenset({"contract_nudges", "done_check_nudges"})
# Not shared: the verify fix loop (measured, its own rounds), the board gate
# (its reminders come back as items close — a long workflow turn that edits
# no file still needs them) and "do what you said" (a reply that only
# announces the next step is not an answer at all).
#: Edits that make a later finish a new attempt (the budget refills).
_REFILL_EDITS = 3
#: ... or this many tool calls (work over ssh, a deploy: it edits no file here).
_REFILL_ACTIONS = 8


def _finish_cap() -> int:
    try:
        return max(0, int(os.environ.get("AIFORGE_CHAT_FINISH_SENDBACKS", "2")))
    except ValueError:
        return 2


def finish_budget_left(st, take: bool = True) -> bool:
    """One of the turn's shared content send-backs (``_finish_cap()``), or
    False when spent. Real work since the last one (``_REFILL_EDITS`` edits or
    ``_REFILL_ACTIONS`` tool calls) refills it: a long multi-part turn is
    checked at each finish it makes."""
    edits = getattr(st, "edits_made", 0)
    acts = (_acted_mark(st) or (0, None))[0]
    if (edits - getattr(st, "finish_sb_edits", edits) >= _REFILL_EDITS
            or acts - getattr(st, "finish_sb_acts", acts) >= _REFILL_ACTIONS):
        st.finish_sb = 0
    used = getattr(st, "finish_sb", 0)
    if used >= _finish_cap():
        return False
    if take:
        st.finish_sb = used + 1
        st.finish_sb_edits = edits
        st.finish_sb_acts = acts
    return True


def _budget_left(st, name: str, limit: int, take: bool = True,
                 per_turn: int = _SEND_BACKS_PER_TURN) -> bool:
    """Take one of ``limit`` send-backs counted in ``st.<name>`` (``take=False``
    only says whether one is left). The count is
    for send-backs in a row: once the model has run an action since the last
    one it starts again, so two early in a long turn do not leave the same
    slip, thirty steps later, accepted as the answer."""
    mark = _acted_mark(st)
    used = getattr(st, name, 0)
    total = getattr(st, name + "_total", 0)
    if used and mark != getattr(st, name + "_at", mark):
        used = 0
    # (the total bounds a model that alternates the slip with a trivial action)
    if used >= limit or total >= per_turn:
        return False
    if name in _SHARED_GATES and not finish_budget_left(st, take=take):
        return False
    if not take:
        return True
    setattr(st, name, used + 1)
    setattr(st, name + "_total", total + 1)
    setattr(st, name + "_at", mark)
    return True


#: Lines the harness writes in the assistant's place after one of its notes.
_HARNESS_LINES = ("Understood — I will apply that to your next message.",
                  "Understood. Continuing from the note above.")
_HARNESS_LINE_NUDGES = 2


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(text or "").lower()).split())


def _not_a_harness_line(st, step):
    """The answer is, word for word, a line the harness put in the
    conversation after one of its own notes: the model repeated it instead
    of answering (live: "why are you giving up" → "Understood — I will apply
    that to your next message."). Sent back to answer the user (bounded)."""
    said = _plain(_strip_reasoning_prefix(str(step.get("text") or "")))
    if not said or said not in {_plain(t) for t in _HARNESS_LINES}:
        return None
    if getattr(st, "harness_line_nudges", 0) >= _HARNESS_LINE_NUDGES:
        return None
    st.harness_line_nudges = getattr(st, "harness_line_nudges", 0) + 1
    yield {"type": "thought", "role": "system",
           "text": "⟳ the reply only repeated a harness note line — asking again"}
    st.convo.append({"role": "user", "content":
        "[harness — not the user] That reply is a line from a harness note, "
        "not an answer: the user would see it and learn nothing. Go back to "
        "the user's last message and do what it asks now (take the next "
        "action), or answer it in your own words."})
    return "continue"


#: How often in a row one turn retries after a reply that came without tools.
_TOOLLESS_RETRIES = 3


def _not_from_a_toolless_reply(st, step, builder=None):
    """The tool-enabled call was refused and this reply came from a plain-
    text fallback: the model had no tools, so whatever it wrote ("Let me do
    that now.") is not the answer. Retry the step with tools instead of ending
    the turn (bounded). Not in plan / read-only mode."""
    fn = getattr(st, "complete_fn", None)
    try:
        was = bool(fn is not None and getattr(fn, "last_degraded", None) and fn.last_degraded())
    except Exception:  # noqa: BLE001
        was = False
    # A reply that says FINAL: is an answer even from the fallback; only prose
    # without the marker (``implicit``) is the model talking without tools.
    if (not was or not step.get("implicit") or builder or getattr(st, "plan_mode", False)
            or getattr(st, "readonly_mode", False)
            or not _budget_left(st, "toolless_retries", _TOOLLESS_RETRIES)):
        return None
    yield {"type": "thought", "role": "system",
           "text": "⟳ the model's reply came without tool access (the call was "
                   "refused) — trying the step again with tools"}
    st.convo.append({"role": "user", "content":
        "[harness — not the user] Your last reply was made without tool access "
        "(the request with tools failed), so it did not do anything. Continue "
        "the task now with a tool call. Answer only when the work is done or "
        "you need the user."})
    return "continue"


def _do_what_you_said(st, step, builder=None, strict_finish=False):
    """The answer only says what is still to be done — the turn would end
    with the work announced and not done. Sends the model back to do it
    (bounded). Not in plan / read-only mode, and not for an answer that
    reports a result, a cause, a blocker or a question."""
    text = str(step.get("text") or "").strip()
    if (not text or len(text) > 900 or builder or strict_finish
            or getattr(st, "plan_mode", False) or getattr(st, "readonly_mode", False)
            or "?" in text):
        return None
    announced = _INTENT_RE.search(text) and not _DONE_RE.search(text)
    # "The build script has a bug — it copies to /tmp/x without creating it.
    # Let me fix it." explains the cause, then ends where the fix should start.
    last = _last_sentence(text)
    if _CONDITIONAL_RE.search(last):
        return None                  # an offer, or waiting on someone
    about_to_act = (bool(_TRAILING_INTENT_RE.match(last) or _WILL_HAPPEN_RE.match(last))
                    and not _DONE_RE.search(_ASIDE_RE.sub(" ", last)))
    if not (announced or about_to_act):
        return None
    # (Also after the running-job nudge: that one allows an ANSWER while a
    # command runs, and "Let me kill this poll and check" is not one.)
    if not _budget_left(st, "intent_nudges", _INTENT_NUDGES):
        return None
    yield {"type": "thought", "text": text}
    yield {"type": "thought", "role": "system",
           "text": "▶ the answer only said what is left to do — continuing"}
    st.convo.append({"role": "user", "content":
        "[harness — not the user] Your answer only describes work you still "
        "have to do; ending the turn now leaves it undone. Do it now: take the "
        "next action. End the turn when the work is done (say what you did "
        "and what the result was), or when you are blocked and need the user "
        "(say exactly what you need)."})
    return "continue"


def _handle_continue_step(st, step, builder, cwd):
    """Handle a continue step (narrated-no-action, or empty_final signalled
    completion with no answer): nudge appropriately (bounded), else stop cleanly.
    Returns continue/return."""
    # Two shapes land here. (a) The model narrated a next step
    # (THOUGHT) but emitted no ACTION — truncated turn or dropped
    # protocol line. (b) reason="empty_final": it SIGNALLED completion
    # and wrote no answer, which used to publish the marker itself as
    # the reply ("ACTION: FINAL" in the chat). Both are nudged; the
    # wording differs because the missing thing differs.
    _empty_final = step.get("reason") == "empty_final"
    if step.get("thought"):
        yield {"type": "thought", "text": step["thought"]}
    signal = detect("narration", st)
    if signal and not pause_on_stuck():
        # It keeps not delivering: change approach and carry on (the guard
        # ends the turn with a summary only after many tries).
        _r = yield from change_approach(
            st, "You keep saying what you will do without doing it.")
        if _r == "continue":
            st.continue_nudges = 0
        return _r
    if signal:
        # It keeps not delivering — stop cleanly rather than loop to
        # the safety cap.
        _fire_stop("no_action", cwd)
        if _empty_final:
            # Deliberately NOT "I finished the work": zero tools may
            # have run, and text_doer / analysis_pipeline treat a
            # message that does NOT start with "(stopped:" as a clean
            # outcome — so claiming completion here would poison the
            # pipeline's own quality record. Deliberately no
            # _progress_recap either: that is model-facing text, and it
            # tallies the FINAL markers themselves.
            yield {"type": "message", "text":
                   "(stopped: I signalled I was done but never wrote "
                   "the reply. Ask me to summarise what happened and "
                   "I'll write it up.)"}
        else:
            yield {"type": "message",
                   "text": (step.get("thought") or "").strip()
                   or "I described a next step but couldn't complete the "
                      "action. Could you rephrase or narrow the request?"}
        yield {"type": "done"}
        return "return"
    if _empty_final and builder:
        # A builder session's "answer" is an ARTIFACT: it must call its
        # finalize tool. Telling it "reply with FINAL, do not emit
        # ACTION" is the exact opposite instruction, and the turn would
        # end claiming success with nothing created.
        _fin = _BUILDER_FINALIZE_TOOL.get(builder, _THE_FINALIZE_TOOL)
        st.convo.append({"role": "user", "content":
                      f"You signalled you were finished but never called "
                      f"`{_fin}`, so nothing was created. Call `{_fin}` NOW "
                      f"with the values you have collected."})
    elif step.get("reason") == "broken_call":
        _tool = step.get("tool") or "the tool"
        st.convo.append({"role": "user", "content":
                      f"[harness — not the user] Your last reply wrote a "
                      f"`{_tool}` call as text, and it was cut off or is not "
                      f"valid JSON, so it did NOT run. Make the call with the "
                      f"tool itself, not as text. For a large edit, use "
                      f"several smaller calls (a few lines of old_text / "
                      f"new_text each), or file_write for a whole new file."})
    elif _empty_final:
        # The work is done; what is missing is the reply. "Emit an
        # ACTION" is the wrong instruction for that.
        st.convo.append({"role": "user", "content":
                      "You signalled you were finished but wrote no "
                      "answer — the user saw nothing. Reply now with "
                      "`FINAL: <answer>` where <answer> tells them what "
                      "you did and what it means for their request, in "
                      "plain prose. Do not emit ACTION, THOUGHT or any "
                      "other marker."})
    else:
        st.convo.append({"role": "user",
                      "content": "You described your next step but did NOT "
                      "emit an ACTION. Continue now — output the next ACTION "
                      "(tool call) to make progress, or `FINAL: <answer>` if "
                      "you are genuinely done. Do not just narrate."})
    # NOT `n += 1`: the loop head already counted this iteration, and
    # the sibling implicit-final nudge does not double-charge either.
    # On a 6-step Quick turn the double charge turned one nudge into a
    # "used up Quick mode's step budget" stop.
    return "continue"
