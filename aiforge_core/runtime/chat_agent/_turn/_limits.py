"""Per-step guards and mid-run input: step cap and deadline extensions, the
builder nudge, steering, condensing, and the stuck-output guard."""
from __future__ import annotations

import os

import re
import time

from .._context import (
    _compact_convo,
    _ctx_budget_chars,
    _fire_stop,
    _progress_recap,
    _text_of,
    _worktree_fingerprint,
)
from .._registry import (
    _BUILDER_FINALIZE_TOOL,
    _BUILDER_NUDGE_AFTER,
)
from ._batch import (
    _rebase_batch,
    _unread_batch_msgs,
)
from ._convo import (
    _append_directive,
)
from ._progress import may_recover
from ._stuck.detect import IDLE_REPLIES, detect
from ._stuck.signal import MONOLOGUE
from ._stuck.ladder import Pause, change_approach, finish_stuck, nudge
from ._shared import (
    _THE_FINALIZE_TOOL,
)
from ._tasks import pin_board, turn_pin


#: Stuck-guard interventions since the last grant that mark a turn as
#: spinning rather than working (AIFORGE_CHAT_EXTEND_MAX_SPIN).
_MAX_SPIN = 5


def note_spin(st) -> None:
    """Count one intervention of a stuck guard (a skipped duplicate read, a
    refused discard, a nudge, a change of approach)."""
    try:
        st.spin_events = int(getattr(st, "spin_events", 0) or 0) + 1
    except Exception:  # noqa: BLE001
        pass


def _spinning(st) -> bool:
    """Edits keep landing but the guards keep stepping in: a real
    Java service turn patched the same files back and forth, re-ran reads
    it already had (45 skipped), tried to reset its own edits (12 refused) and
    changed approach 3 times — and each landed edit counted as progress, so
    the 40-minute turn was extended and ran 62+ minutes in a loop."""
    try:
        cap = int(os.environ.get("AIFORGE_CHAT_EXTEND_MAX_SPIN", str(_MAX_SPIN)))
    except ValueError:
        cap = _MAX_SPIN
    if cap <= 0:
        return False
    since = int(getattr(st, "spin_events", 0) or 0) - int(getattr(st, "spin_at_grant", 0) or 0)
    return since >= cap


#: Runs of one test command with no new best, while it is still red, before
#: the turn's tests count as stuck (AIFORGE_CHAT_STALL_RUNS; 0 = off).
_STALL_RUNS = 6


def note_test_fails(st, fails, cmd: str = "") -> None:
    """Record a test run's failure count (0 = green); the turn's best so far
    is what an extension compares against. Each test command also keeps its
    own best and how many runs ago it last improved: a single passing test
    method (0/1) must not hide that the class it belongs to is stuck red."""
    try:
        fails = int(fails)
    except (TypeError, ValueError):
        return
    best = getattr(st, "best_fails", None)
    st.best_fails = fails if best is None else min(best, fails)
    if not cmd:
        return
    per = st.__dict__.setdefault("test_runs_by_cmd", {}) if hasattr(st, "__dict__") else {}
    rec = per.get(cmd)
    # Progress = a test command doing better than before. A NEW command that
    # passes is not: a real Java service run kept its class at 2/17 failing and
    # ran single passing methods (0/1) in between — each read as progress, and
    # the turn was extended at its 7th graded run (81 minutes, no test gained).
    better = rec is not None and fails < rec[0]
    if rec is None or fails < rec[0]:
        per[cmd] = [fails, 0]                     # [best, runs since it improved]
    else:
        rec[1] += 1
    if hasattr(st, "__dict__"):
        st.test_runs_since_better = 0 if better else int(
            getattr(st, "test_runs_since_better", 0) or 0) + 1


def _stuck_red(st) -> bool:
    """The last _STALL_RUNS graded test runs brought no new best on any test
    command, and some test is still red. A real Java service turn
    went from 3 failing to 1 in its first runs, then ran the same class ~60
    more times at 1/17 and was still given its first extension (81 minutes;
    OpenCode stopped at 13)."""
    try:
        n = int(os.environ.get("AIFORGE_CHAT_STALL_RUNS", str(_STALL_RUNS)))
    except ValueError:
        n = _STALL_RUNS
    per = getattr(st, "test_runs_by_cmd", None) or {}
    if n <= 0 or not per:
        return False
    red = [r for r in per.values() if r[0] > 0]
    # The last n graded test runs, over every test command, brought no new
    # best anywhere. (Requiring EACH red command to reach n runs let a red
    # test method run only three times keep a stuck turn "moving".)
    return bool(red) and int(getattr(st, "test_runs_since_better", 0) or 0) >= n


def _tests_stalled(st) -> bool:
    """A further extension needs the tests to have got better since the last
    one: a real Java service turn used both extensions (93+ minutes, 650
    calls) editing steadily while its failing tests never dropped. Edits that
    do not move the tests are not progress. The first extension, and a turn
    that ran no tests, are judged as before."""
    if int(getattr(st, "extensions_used", 0) or 0) < 1:
        return False
    at = getattr(st, "best_fails_at_grant", None)
    best = getattr(st, "best_fails", None)
    if at is None or best is None:
        return False
    return best >= at


def _may_extend(st, n):
    """True when this turn EARNED another budget: extensions remain and it
    produced NEW work (a landed edit, or a read of something not read before)
    since the last one. Both counters are monotonic, so a spinning agent leaves
    the mark unchanged and is stopped. Consumes one extension when True."""
    if st.granted_at_step == n:
        return True
    if st.extensions_used >= st.ext_budget:
        return False
    _fp = _worktree_fingerprint(st.cwd) if st.wt_fp0 else ""
    mark = (st.reads_new, st.edits_made, _fp)
    if mark == st.progress_mark:
        return False
    if _spinning(st):
        return False
    if _tests_stalled(st) or _stuck_red(st):
        return False
    st.extensions_used += 1
    st.progress_mark = mark
    st.spin_at_grant = int(getattr(st, "spin_events", 0) or 0)
    st.best_fails_at_grant = getattr(st, "best_fails", None)
    st.granted_at_step = n
    return True


def _cap_stop_reason(st):
    """The user-facing reason string when the step cap stops a run, naming the
    knob that actually applied (Quick max_steps / unattended cap / safety cap)."""
    if st.caller_cap is not None:
        _why = (f"(stopped: used up Quick mode's {st.safety}-step "
                "budget — send it again with Quick off, or raise "
                "AIFORGE_CHAT_QUICK_STEPS)")
    elif st.unattended:
        # The operator may have set the step cap to 0; saying
        # "raise the step cap" would send them to a knob that is
        # already off and had no say in this stop.
        _why = (f"(stopped: hit the {st.safety}-step cap for runs with "
                "nobody watching — raise the background step cap in "
                "Settings → Agent limits, or "
                "AIFORGE_CHAT_UNATTENDED_CAP)")
    else:
        _why = ("(stopped: hit the runaway safety cap — raise the "
                "step cap in Settings → Agent limits, or "
                "AIFORGE_CHAT_SAFETY_CAP; 0 = no limit — if this "
                "was real work)")
    return _why


def _step_cap_guard(st, n):
    """Runaway step-cap check: a turn still producing new work extends its step
    budget (after a forced condense); otherwise stop, naming the knob that
    actually applied (Quick / unattended / safety cap). Returns "return" to end
    the turn, or None to continue."""
    if st.capped and n > st.safety:
        # Runaway step cap. Before giving up, offer an extension to a turn
        # that is still producing new work — condense the history first so
        # the extra steps run in a clean window rather than a bloated one.
        if _may_extend(st, n):
            st.safety += st.cap_base
            _before_ext = len(st.convo)
            _unread = _unread_batch_msgs(st)
            st.convo = _compact_convo(st.convo, keep_recent=8, role=st.role,
                                   complete_fn=st.complete_fn,
                                   session_id=st.session_id, force=True,
                                   keep_min=_unread, pin=turn_pin(st),
                                   run_key=getattr(st, "compact_key", None),
                                   handoff_st=st)
            _after_condense(st, _unread, _before_ext)
            if len(st.convo) < _before_ext:
                st.read_sigs_seen.clear()   # results dropped → re-reads are valid
            _did = ("condensed the history and " if len(st.convo) < _before_ext
                    else "")
            yield {"type": "thought", "role": "system",
                   "text": f"⏳ still making progress — {_did}extended the "
                           f"step budget to {st.safety} "
                           f"({st.extensions_used}/{st.ext_budget})"}
        elif st.caller_cap is not None and getattr(st, "cap_final", None) is None:
            # A caller's step budget (Quick mode, an explore or spawn_task
            # helper) ends with an answer, as the time budget does: one more
            # step with no tools. A helper cut off here returned the stop
            # notice as its answer, and the agent that asked got nothing.
            st.cap_final = n
            _ride(st, "[harness — not the user] This run's step budget is used up. "
                      "Reply FINAL now with what you found or did, what is not "
                      "done, and anything you are unsure of. No more tool calls.")
            from .._native import force_final_next
            force_final_next(getattr(st, "session_id", None))
            yield {"type": "thought", "role": "system",
                   "text": "⏳ step budget used — asking for the final answer"}
            return None
        else:
            from aiforge_core.runtime import chat_keep_going
            if chat_keep_going.may_restart(st):  # "Keep going": start over, do not stop
                st.safety += st.cap_base
                yield from chat_keep_going.fresh_start(st, "used its step budget without new progress")
                return None
            from ._best_state import restore_if_worse
            yield from restore_if_worse(st)
            _fire_stop("cap", st.cwd)
            # Name the knob that ACTUALLY stopped this run. A Quick-mode
            # turn is bounded by its caller's max_steps, so pointing the
            # user at the Settings cap sends them to a number that had no
            # say — and with the cap set to 0 that number is already off.
            _why = _cap_stop_reason(st)
            yield {"type": "message", "text": _why}
            yield {"type": "done"}
            return "return"
    return None


#: Share of the turn's time budget left when the model is told to wrap up
#: (at least _WRAP_MIN_S), once no extension can follow.
_WRAP_SHARE, _WRAP_MIN_S = 0.15, 120


def _ride(st, note: str) -> None:
    """Put a harness note on the last user turn (two user turns in a row break
    some providers), else append it."""
    last = st.convo[-1] if st.convo else None
    if isinstance(last, dict) and last.get("role") == "user" \
            and isinstance(last.get("content"), str):
        st.convo[-1] = {**last, "content": last["content"] + "\n\n" + note}
    else:
        st.convo.append({"role": "user", "content": note})


#: Share of the last slice left at the halfway spec check.
_HALF_SHARE = 0.5


def _spec_gaps(st) -> list:
    if getattr(st, "goals_cut", False):
        return []                # the user dropped part of the request mid-turn
    try:
        from ._contract_gate import open_gaps
        return open_gaps(st)
    except Exception:  # noqa: BLE001 — advisory only
        return []


def _gap_list(gaps: list, shown: int) -> str:
    more = f"; … and {len(gaps) - shown} more" if len(gaps) > shown else ""
    return "; ".join(g.rstrip(".") for g in gaps[:shown]) + more


def _half_check(st, examples_only: bool = False) -> None:
    """Halfway through the last slice: what the request names that the code
    still lacks. The finish gate never runs on a turn the clock ends (click
    t4: 24 minutes debugging completion order, ``click.core._fast_exit`` that
    20 of 37 hidden tests need never added, and the check that knew it was
    skipped by the forced final). Said even when a condense-time progress
    note already listed the same gaps: unchanged gaps a slice later are the
    point."""
    st.half_checked = True
    try:
        from ._example_gate import untested
        untried = untested(st, unwritten=True)
    except Exception:  # noqa: BLE001 — advisory only
        untried = []
    gaps = [] if examples_only else _spec_gaps(st)    # the wrap note says those
    if gaps:
        from ._contract_gate import _bare
        st.contract_progress_said = tuple(_bare(g) for g in gaps)
        _ride(st, "[automated spec check — not the user] Most of this turn's time is "
                  "used. The request names these and the code does not have them yet: "
                  + _gap_list(gaps, 25) + ". Add them now, exactly where and as the "
                  "request writes them, before more debugging or polish: a part that "
                  "is not there fails every test that uses it.")
    if untried:
        _ride(st, "[automated example check — not the user] "
                  + ("Then: n" if gaps else "Most of this turn's time is used. N")
                  + "o test yet holds these examples the request gives: "
                  + "; ".join(f"`{v[:160]}`" for v in untried[:16])
                  + (f" (and {len(untried) - 16} more)" if len(untried) > 16 else "")
                  + ". Write one test per example now, with exactly that input and result "
                  "(`a` -> `b`: call with `a`, assert `b`), through the entry point the "
                  "request shows; run them and fix the code where they fail.")


def _time_wrap(st, now: float):
    """Last time slice: tell the model once to land what it is on and answer,
    so a turn that runs out of time ends with intact code and a summary
    instead of being cut mid-edit. Halfway through it, a spec check."""
    if st.turn_deadline is None or getattr(st, "time_warned", False) \
            or st.extensions_used < st.ext_budget:
        return
    from aiforge_core.runtime import chat_keep_going
    if chat_keep_going.may_restart(st):
        return                     # "Keep going": the time budget is renewed, no wrap-up
    left = st.turn_deadline - now
    wrap_at = max(_WRAP_MIN_S, _WRAP_SHARE * st.turn_budget_s)
    if wrap_at < left <= _HALF_SHARE * st.turn_budget_s \
            and not getattr(st, "half_checked", False):
        _half_check(st)          # inside the wrap window the wrap note says it
    if not 0 < left <= wrap_at:
        return
    if not getattr(st, "half_checked", False):
        _half_check(st, examples_only=True)   # a long step jumped the halfway window
    st.time_warned = True
    gaps = _spec_gaps(st)
    if gaps:
        from ._contract_gate import _bare
        st.contract_progress_said = tuple(_bare(g) for g in gaps)
    todo = (" (no new parts)." if not gaps else
            "; then add what the request names that the code still lacks, "
            "where each is a small change (a name, a wrapper, a rename), and "
            "nothing else new: " + _gap_list(gaps, 10) + ".")
    _ride(st, f"[harness — not the user] About {int(left // 60) or 1} min of this "
              "turn's time budget is left. Finish the change you are on" + todo
              + " Run the tests once, then reply FINAL: what is done, what is "
              "not, and what still fails.")
    yield {"type": "thought", "role": "system",
           "text": "⏳ time budget nearly used — asking the agent to wrap up"}


def _deadline_guard(st, n):
    """Wall-clock turn-deadline check: a turn still landing new work buys another
    time slice (after a forced condense); otherwise the model gets one forced
    final answer (no tools), then the turn stops. Returns "return" to end the
    turn, or None to continue."""
    if st.turn_deadline is None:
        return None
    now = time.monotonic()          # read once: one clock per check
    yield from _time_wrap(st, now)
    if now > st.turn_deadline and st.extensions_used >= st.ext_budget:
        from aiforge_core.runtime import chat_keep_going
        if chat_keep_going.may_restart(st):  # "Keep going": a new time slice, fresh start
            st.turn_deadline = time.monotonic() + st.turn_budget_s
            yield from chat_keep_going.fresh_start(st, "used its time budget")
            return None
    if getattr(st, "deadline_final", None) is None \
            and st.extensions_used >= st.ext_budget and now > st.turn_deadline:
        # Out of time and no slice to buy (warned or not: one long step can
        # jump the whole wrap-up window):
        # one more step, a final answer with no tools, so the turn ends with
        # a summary instead of being cut mid-edit. The next check stops it.
        st.deadline_final = n
        _ride(st, "[harness — not the user] The turn's time budget is used up. "
                  "Reply FINAL now: what is done, what is not, and what still fails.")
        from .._native import force_final_next
        force_final_next(getattr(st, "session_id", None))
        yield {"type": "thought", "role": "system",
               "text": "⏳ time budget used — asking for the final answer"}
        return None
    if now > st.turn_deadline:
        # Same deal as the step cap: a turn still landing new work buys
        # another slice of wall clock instead of losing everything.
        if _may_extend(st, n):
            st.turn_deadline = time.monotonic() + st.turn_budget_s
            _before_ext = len(st.convo)
            _unread = _unread_batch_msgs(st)
            st.convo = _compact_convo(st.convo, keep_recent=8, role=st.role,
                                   complete_fn=st.complete_fn,
                                   session_id=st.session_id, force=True,
                                   keep_min=_unread, pin=turn_pin(st),
                                   run_key=getattr(st, "compact_key", None),
                                   handoff_st=st)
            _after_condense(st, _unread, _before_ext)
            if len(st.convo) < _before_ext:
                st.read_sigs_seen.clear()
            _did = ("condensed the history and " if len(st.convo) < _before_ext
                    else "")
            yield {"type": "thought", "role": "system",
                   "text": f"⏳ still making progress — {_did}extended the "
                           f"turn by {int(st.turn_budget_s)}s "
                           f"({st.extensions_used}/{st.ext_budget})"}
        else:
            from ._best_state import restore_if_worse
            yield from restore_if_worse(st)
            _fire_stop("deadline", st.cwd)
            yield {"type": "message",
                   "text": f"(stopped: hit the {int(st.turn_budget_s)}s turn "
                           "time budget — raise the turn deadline in "
                           "Settings → Agent limits (or "
                           "AIFORGE_CHAT_TURN_DEADLINE_S) if this was real "
                           "long-running work)"}
            yield {"type": "done"}
            return "return"
    return None

def _drain_steering(st, session_id):
    """Fold any user-injected mid-run steering/rejections into the working
    context as ONE user turn before the next model call (merging into a trailing
    user turn to avoid two-in-a-row), and surface each as a steer event."""
    from aiforge_core.runtime import chat_interject
    # Mid-run steering (Gap A): fold any user-injected guidance into the
    # working context as a user turn BEFORE the next model call, so the
    # agent adjusts course without a Stop + new turn. Surface it so the UI
    # shows the steer was applied.
    if session_id is not None:
        _items = chat_interject.drain_items(session_id)
        # the user's goal edits (progress panel): their own queue
        _items = [("goals", t) for t in chat_interject.drain_goals(session_id)] + _items
        if _items:
            from aiforge_core.runtime import chat_steer
            _steers = [t for k, t in _items if k not in ("reject", "goals")]
            # the user's own goal edits (progress panel): already the goals,
            # handed over as they are — no goal pass (the board is revised)
            _goal_edits = [t for k, t in _items if k == "goals"]
            st.steers.extend(_steers)
            if _items:
                # the user spoke: their words decide the next step, not a
                # forced edit armed before they did
                from .._native import clear_force_write
                clear_force_write(getattr(st, "session_id", None))
            from . import _steer_reply
            _steer_reply.on_drain(st, _steers)
            _rejects = [t for k, t in _items if k == "reject"]
            # ONE block for everything that drained together, so three
            # queued messages cannot each claim to be the latest.
            # goal edits first: a message drained with them is newer, and its
            # goal pass's GOAL NOW comes after
            _parts = list(_goal_edits)
            _parts += ([chat_steer.steer_block(_steers)] if _steers else [])
            _parts += [chat_steer.reject_note(g) for g in _rejects]
            _board_events: list = []
            _goal_events: list = []
            _asking = False
            if _steers:
                # The goals follow the message: the earlier goal is kept and
                # changed by it, never replaced by it (runtime/chat_goals).
                # A message that cannot be placed is asked about first, and
                # the board waits for the answer.
                _gnote, _asking = _steer_goals(st, session_id, _steers, _goal_events)
                _parts.append(_gnote)
            if _goal_edits:
                # the work follows the user's goals: what serves a dropped one
                # may come off the board, and the board is brought in line
                if any(("Goal dropped " in g or "Goal marked done " in g) for g in _goal_edits):
                    st.user_dropped_goal = True
                if not _steers:
                    note = yield from _revise_board(st, _goal_edits, _board_events)
                    _parts.append(note)
            if _steers and not _asking:
                # The task list follows the message: the harness brings the
                # board in line with it (a model call), else the model is
                # shown the board and told to.
                note = yield from _revise_board(st, _steers, _board_events)
                _parts.append(note)
                # After the revision, which rebuilds the board: a target that
                # came with the message holds an enforced item of its own.
                if _board_new_targets(st, session_id, _steers):
                    from ._tasks import board_items
                    _board_events[:] = [e for e in _board_events
                                        if e.get("type") != "subtasks"]
                    _board_events.append({"type": "subtasks",
                                          "items": board_items(st.board)})
            if _goal_events or _goal_edits:
                _blk = _sync_goals(st, session_id, _goal_edits)
                if _blk:
                    _parts.insert(0, _blk)
            _directive = "\n\n".join(p for p in _parts if p)
            _append_directive(st, _directive)
            for _k, _t in _items:
                if _k == "goals":
                    yield {"type": "thought", "role": "goals",
                           "text": "Goals edited in the panel — the agent was told"}
                    continue
                yield chat_steer.steer_event(_t)
            yield from _goal_events
            yield from _board_events


def _steer_goals(st, session_id, steers, events) -> "tuple[str, bool]":
    """Bring the chat's goals in line with mid-run message(s); the note the
    agent gets with them: the whole goal now, or a question to ASK the user
    when the message could not be placed, and whether it is a question. A
    visible step goes in ``events``."""
    if getattr(st, "builder", None) or getattr(st, "strict_finish", False):
        return "", False
    try:
        from aiforge_core.runtime import chat_goals
        if not chat_goals.enabled():
            return "", False
        board = getattr(st, "board", None) or {}
        doing = [it.get("title") for it in board.values()
                 if it.get("status") == "running"] or \
                [it.get("title") for it in board.values()
                 if it.get("status") == "pending"][:1]
        out = chat_goals.on_message(
            session_id, "\n".join(str(s) for s in steers), role=st.role,
            mid_run=True, working_on="; ".join(str(t) for t in doing if t))
    except Exception:  # noqa: BLE001 — the steer stands without the goals
        return "", False
    from aiforge_core.runtime import chat_decisions
    said = " / ".join(str(s) for s in steers)
    if out.get("question"):
        events.append({"type": "thought", "role": "goals",
                       "text": "Not clear how this changes the goal — asking: "
                               + out["question"]})
        chat_decisions.record(session_id, "Asked you: " + out["question"],
                              by="harness", kind="question", why=said)
        st.goal_question = out["question"]      # the loop asks and ends the turn
        return chat_goals.ask_directive(out["question"]), True
    st.goal_changes = list(out.get("changes") or [])
    if out.get("changes"):
        events.append({"type": "thought", "role": "goals",
                       "text": "Goals: " + "; ".join(out["changes"])})
        chat_decisions.record(session_id, chat_decisions.goal_lines(out["changes"]),
                              by="you", kind="goal", why=said)
    return (chat_goals.now_directive(out.get("current") or "",
                                     out.get("changes") or []), False)


_GOAL_EDIT = re.compile(r"(?:^|\] |; )(?:Goal )?(dropped|marked done|changed) g\d+")


def _swap_goal_block(text: str, new: str, mark: str) -> "str | None":
    """``text`` with its GOALS block (from ``mark`` to the next blank line —
    a compressed or condensed copy too) replaced by ``new``; None when it
    has none."""
    i = text.find(mark)
    if i < 0:
        return None
    end = text.find("\n\n", i)
    end = len(text) if end < 0 else end
    if new:
        return text[:i] + new + text[end:]
    return text[:i] + text[end + 2 if end < len(text) else end:]


def _sync_goals(st, session_id, panel_notes=()) -> str:
    """The goals changed mid-turn: what the model and the checks read follows.

    The GOALS block was put in the prompt when the turn began (the system
    prompt, or the turn note in carry-on mode); a note further down saying
    otherwise left two GOAL NOWs, the old one where the model trusts most.
    Every copy is replaced with the goals as they are now. Returns the block
    to add to the step's note when no copy was there to replace.

    A goal dropped or finished mid-turn: the checks that read the turn's
    request (spec, examples, review) would send the model back to its parts,
    so they stand down (``st.goals_cut``); a goal reworded: the change is
    added under the request, never a paraphrase in its place."""
    if session_id is None or getattr(st, "builder", None) or getattr(st, "strict_finish", False):
        return ""
    try:
        from aiforge_core.runtime import chat_goals
        new = chat_goals.block(session_id)
        data = chat_goals.goals(session_id)
    except Exception:  # noqa: BLE001 — the notes stand without the swap
        return ""
    swapped = False
    for m in st.convo or []:
        if isinstance(m.get("content"), str):
            out = _swap_goal_block(m["content"], new, chat_goals.MARK)
            if out is not None:
                m["content"], swapped = out, True
    note = getattr(st, "turn_note_text", None)
    if isinstance(note, str):
        out = _swap_goal_block(note, new, chat_goals.MARK)
        if out is not None:
            st.turn_note_text = out
    st.goals_block = new
    chat_goals.mark_shown(session_id, data.get("now") or [])   # told now: may close
    lines = list(getattr(st, "goal_changes", None) or []) + [str(n) for n in panel_notes]
    st.goal_changes = []
    kinds = {m.group(1) for ln in lines for m in _GOAL_EDIT.finditer(ln)}
    if kinds & {"dropped", "marked done"}:
        st.goals_cut = True
    if "changed" in kinds and data.get("current"):
        base = getattr(st, "goal_original", None) or getattr(st, "goal", "") or ""
        st.goal_original = base
        st.goal = (base + "\n\n[changed by the user since — this wins over the "
                   "above where they differ] " + str(data["current"]))
    return "" if swapped else new


def _board_new_targets(st, session_id, steers=()) -> bool:
    """A target that came with a steer gets its enforced board item now, as
    one in the turn's own message did at start. The steer's target is stored
    here too: the steer route may not have stored it yet (a no-op if it has)."""
    try:
        from aiforge_core.runtime import chat_private
        from aiforge_core.runtime import targets as _targets
        if not chat_private.is_temporary(session_id):
            for text in steers:
                _targets.capture(session_id, text,
                                 turn=getattr(st, "turn_no", None))
        from aiforge_core.runtime import chat_goals as _cg
        turn = getattr(st, "turn_no", None)
        items = _targets.board_items(
            session_id, turn=turn if turn is not None else _cg._user_turns(session_id),
            goal=" ".join([str(getattr(st, "goal", "") or ""), *map(str, steers)]))
    except Exception:  # noqa: BLE001 — a target store miss never blocks the turn
        return False
    if not items:
        return False
    if getattr(st, "board", None) is None:
        st.board = {}
    added = [s for s in items if s not in st.board]
    for slug, item in items.items():
        st.board.setdefault(slug, item)
    st.board_used = True
    return bool(added)


def _revise_board(st, steers, events):
    """The note on the task board that goes with a mid-run message. When the
    board was revised, the dock's new list is put in ``events``."""
    from . import _plan_llm
    from ._tasks import board_items, revised_note, steer_note
    board = getattr(st, "board", None)
    if board is None:
        board = st.board = {}
    if not (_plan_llm.enabled() and getattr(st, "session_id", None) is not None
            and not getattr(st, "builder", None)
            and not getattr(st, "strict_finish", False)
            and not getattr(st, "plan_mode", False)
            and not getattr(st, "readonly_mode", False)):
        return steer_note(board)
    yield {"type": "thought", "role": "system",
           "text": "⧗ updating the task list for your message…"}
    new, changes = _plan_llm.revise(str(getattr(st, "role", "") or "chat"), board,
                                    steers, getattr(st, "goal", "") or "",
                                    st.session_id)
    if new is None:
        return steer_note(board)
    if changes:
        from aiforge_core.runtime import chat_decisions
        chat_decisions.record(st.session_id, chat_decisions.board_lines(changes),
                              by="you", kind="plan",
                              why=" / ".join(str(s) for s in steers))
        board.clear()
        board.update(new)
        # The board is in use now: a FINAL with its items open is held, as
        # when the model put them there itself.
        st.board_used = True
        try:                      # a board grown to item size starts its log now
            from ._items import ensure_started
            ensure_started(st)
        except Exception:  # noqa: BLE001
            pass
        events.append({"type": "subtasks", "items": board_items(board)})
    return revised_note(board, changes)

def _condense_and_report(st, role, complete_fn, session_id, _meter):
    """Auto-condense the running history to stay within the window (clearing the
    duplicate-read guard + notifying once when it fires), then emit the context-
    fullness + LLM-request usage snapshot."""
    # The window is resolved ONCE for all of this (condense budget, meter,
    # source label); the events are yielded after the cache block closes.
    from .._context._window import step_cache
    with step_cache():
        events = _condense_events(st, role, complete_fn, session_id, _meter)
    yield from events


#: Newest history kept whole when old tool output is pruned, in tokens.
_PRUNE_KEEP_TOKENS = 25_000
#: ... and once the context has been shrinking over and over (tight mode).
_PRUNE_KEEP_TIGHT = 10_000
#: A prune at the condense point must free at least this share of the budget.
#: Every prune is a full prompt re-read on a local server: few and deep, not
#: many and shallow (click-completion rerun: 13 prunes in 41 min, each
#: freeing 15-30%, ~520 s of re-reads). It keeps the newest ~20% whole.
_PRUNE_MIN_SHARE = 0.35
#: The thrash guard: this many shrinks within the last N steps.
_TIGHT_AFTER, _TIGHT_WINDOW = 3, 8
_STOP_AFTER, _STOP_WINDOW = 5, 10
_TIGHT_NOTE = ("\n\n[harness: the context keeps filling up and being shrunk. "
               "From now on: read files in ranges (read_lines) and only the "
               "part you need, grep before reading, do not re-read what you "
               "already have, and do not re-run commands with long output — "
               "pipe them through tail or grep.]")


def _prune_line() -> float:
    """Share of the condense budget from which a deep prune is considered
    (``AIFORGE_CTX_PRUNE_AT``, default 1.0: at the condense point only). 0.7
    was tried: every prune is a full prompt re-read on a one-slot server, and
    click runs went from 32 cache busts (682 s) to 50-55 (1,250-1,480 s,
    41% of the run) for a smaller context."""
    try:
        return min(1.0, max(0.3, float(os.environ.get("AIFORGE_CTX_PRUNE_AT", "1.0"))))
    except ValueError:
        return 1.0


def _prune_at_condense_point(st, role) -> int:
    """The cheap first stage at the condense point: old reads and command
    output become a head, a tail and an id (``_aging``), the newest ~25K tokens
    stay whole. No message is dropped, nothing is asked of the model; when that
    is enough the condense below has nothing to do. Returns how many shrank."""
    from .._context._compaction import _hist_chars, _system_chars
    from .._context._window import _chars_per_token, _ctx_budget_chars
    try:
        budget = _ctx_budget_chars(role, sys_chars=_system_chars(st.convo))
        # Considered from a soft line below the condense point, so a run does
        # not sit at the 85% line for most of its life (a big-repo run's median
        # prompt was ~110K tokens against OpenCode's ~71K): the same rule then
        # applies — only a deep prune (>= _PRUNE_MIN_SHARE of the budget) runs.
        if budget <= 0 or _hist_chars(st.convo[1:]) <= budget * _prune_line():
            return 0
        from .._context._aging import age_observations
        # Keep the newest ~25K tokens whole (10K when tight), but never more
        # than 40% (20%) of the budget: on a small window a fixed 25K would
        # leave nothing to prune.
        tight = getattr(st, "ctx_tight", False)
        keep_chars = min(int((_PRUNE_KEEP_TIGHT if tight else _PRUNE_KEEP_TOKENS)
                             * _chars_per_token(role)),
                         int(budget * (0.15 if tight else 0.2)))
        protect = st.batch_mark if st.batch_unread else None
        # Every aged message is an edit in the middle of the history: the
        # model server re-reads everything after it (a live run paid 41 s to
        # free 4K chars, then condensed anyway). Prune only when it frees a
        # real share of the budget; else the condense below does the work once.
        freed = age_observations(st.convo, protect_from=protect, force=True,
                                 keep_chars=keep_chars, dry=True)
        if freed < _PRUNE_MIN_SHARE * budget:
            return 0
        n = age_observations(
            st.convo, protect_from=protect,
            forget=getattr(st, "read_sigs_seen", None), force=True,
            keep_chars=keep_chars)
        if n:
            st.pruned = getattr(st, "pruned", 0) + n
        return n
    except Exception:  # noqa: BLE001 — pruning never blocks a step
        return 0


def _thrash_guard(st) -> list:
    """The history had to shrink again. Shrinking over and over means the
    work does not fit the way it is being done: first tighten (keep less,
    tell the model to read in ranges and keep outputs short), then stop the
    turn with a clear message instead of churning — every shrink costs a
    rebuild of the prompt and loses detail. Returns UI events."""
    step = getattr(st, "step_n", 0)
    st.shrinks = [s for s in getattr(st, "shrinks", []) if s > step - _STOP_WINDOW] + [step]
    recent = [s for s in st.shrinks if s > step - _TIGHT_WINDOW]
    events: list = []
    if len(st.shrinks) >= _STOP_AFTER:
        st.ctx_stop = True
        return events
    if len(recent) >= _TIGHT_AFTER and not getattr(st, "ctx_tight", False):
        st.ctx_tight = True
        last = st.convo[-1] if st.convo else None
        if last and last.get("role") == "user" and isinstance(last.get("content"), str):
            st.convo[-1] = {**last, "content": last["content"] + _TIGHT_NOTE}
        events.append({"type": "thought", "role": "system",
                       "text": "⚙ the context keeps filling up — keeping less "
                               "history and asking the agent to read in smaller parts"})
    return events


def _condense_events(st, role, complete_fn, session_id, _meter) -> list:
    # Auto-condense the running history before the call so a long session
    # can't overflow the model's context window (MUST). Tell the user it
    # happened (one-time per condense) for transparency.
    events: list = []
    _before = len(st.convo)
    _unread = _unread_batch_msgs(st)
    _prune_at_condense_point(st, role)
    st.convo = _compact_convo(st.convo, role=role, complete_fn=complete_fn,
                              session_id=session_id, keep_min=_unread,
                              pin=turn_pin(st),
                              run_key=getattr(st, "compact_key", None),
                              handoff_st=st)
    _after_condense(st, _unread, _before)
    if len(st.convo) < _before:
        # The dropped turns took their tool RESULTS with them, so a read
        # whose output is no longer in the window is no longer a duplicate.
        # Without this the guard tells the model "you already ran this, its
        # result is above" about content the condense just deleted — and the
        # turn can never recover the file it is being refused.
        st.read_sigs_seen.clear()
    if len(st.convo) < _before:
        # A condense dropped messages (pruning alone is cheap and not counted).
        events.extend(_thrash_guard(st))
    if len(st.convo) < _before and not st.condensed_notified:
        st.condensed_notified = True   # notify ONCE, not every over-budget turn
        events.append({"type": "thought", "role": "system",
                       "text": "⚙ condensed earlier context to stay within the window"})
    # M3: surface how full the context window is (char-estimate; ~4 chars/
    # token) so the user can see they're approaching the condense point.
    # MUST mirror _compact_convo's math exactly (history-only sum vs a
    # budget that reserves the ACTUAL system prompt, list-safe _text_of).
    _sys_len = (len(_text_of(st.convo[0]))
                if st.convo and st.convo[0].get("role") == "system" else 0)
    _ctx_chars = sum(len(_text_of(m)) for m in st.convo[1:])
    _ctx_budget = _ctx_budget_chars(role, sys_chars=_sys_len)
    if _ctx_budget > 0:
        # ~4 chars/token. The meter shows the context against the MODEL'S
        # window ("30k / 256k") and where compaction fires.
        from .._context._window import (
            _chars_per_token,
            _history_fraction,
            _window_source,
            _window_tokens,
        )
        _cpt = _chars_per_token(role)        # measured when on, else 4
        _model_win = _window_tokens(role) or int((_ctx_budget + _sys_len) / _cpt)
        _win_src = _window_source(role)[1]
        _ctx_tokens = int((_ctx_chars + _sys_len) / _cpt)   # what is sent
        _compact_at = int((_ctx_budget + _sys_len) / _cpt)
        _calls = _meter.snapshot(session_id) if _meter is not None else {}
        events.append({"type": "usage", "context_chars": _ctx_chars,
               "budget_chars": _ctx_budget,
               "context_tokens": _ctx_tokens,
               "window_tokens": _model_win,
               "window_source": _win_src,
               "compact_at_tokens": _compact_at,
               "compact_pct": round(_history_fraction(role) * 100),
               "pct": min(100, round(_ctx_tokens * 100 / max(1, _model_win))),
               # Requests actually sent to the LLM — this turn, this chat,
               # and the machine-wide rate. "Why is one question 40 calls?"
               "llm_turn": _calls.get("turn", 0),
               "llm_session": _calls.get("session", 0),
               "llm_per_min": _calls.get("per_minute", 0),
               # How many of those requests came back with nothing. A
               # subset of llm_turn, not an extra: "12 requests, 7 failing"
               # is a retry storm, "12 requests" alone looks like a
               # thorough turn.
               "llm_turn_failed": _calls.get("turn_failed", 0),
               "llm_failed_per_min": _calls.get("failed_per_minute", 0),
               # Tokens the model has WRITTEN for this message so far,
               # as the provider reported them.
               "llm_turn_tokens_out": _calls.get("turn_tokens_out", 0)})
    return events


def _after_condense(st, unread, before):
    """Re-point the batch at its results and, when the history shrank, pin
    the task board back where the model can see it."""
    _rebase_batch(st, unread)
    if len(st.convo) < before and st.board:
        pin_board(st.convo, st.board)
    if len(st.convo) < before:
        _repin_turn_note(st)
        # The action log goes back into the note on THIS step too: pinned on
        # the next step's start, it was a second edit of the note right after
        # the condense — one more full prompt re-read on a local server.
        try:
            from aiforge_core.runtime import action_log
            action_log.ensure_pinned(st)
        except Exception:  # noqa: BLE001 — the note never blocks a step
            pass
        try:
            from ._contract_gate import progress_note
            note = progress_note(st)
            if note:
                # merged into a trailing user turn: two user turns in a row
                # break some providers (claude_local)
                from ._convo import _append_directive
                _append_directive(st, note)
        except Exception:  # noqa: BLE001 — advisory only
            pass


def _repin_turn_note(st) -> None:
    """The message's prompt blocks (rules, skills, checklist) were in a note
    in the history; a condense that folded it away puts them in the condense
    note, so they still apply for the rest of the turn."""
    text = _without_pinned_blocks(getattr(st, "turn_note_text", ""))
    if not text:
        return
    from .._context import _note
    from ._convo import has_turn_note
    if has_turn_note(st.convo):
        return
    at = _note.note_index(st.convo)
    if not at or text in (st.convo[at].get("content") or ""):
        return
    st.convo[at] = {**st.convo[at], "content": st.convo[at]["content"] + "\n\n" + text}


def _without_pinned_blocks(text: str) -> str:
    from .._context._compaction import strip_pinned_blocks
    return strip_pinned_blocks(text)


def _stuck_output_guard(st, out):
    """Stuck-output guard: on N identical model replies, first recover with a
    progress recap + nudge (bounded); if it keeps repeating, stop and ask the
    user. Returns continue/return/None."""
    # Stuck-output loop: identical model reply N times running. A local model
    # deep in a long tool chain (esp. a many-file read sweep) loses track and
    # re-emits an action it already ran — so FIRST recover with a progress
    # recap + "do the NEXT step" nudge (bounded); only give up if that keeps
    # failing. The old hard bail here discarded all the work done so far.
    if detect("output", st, out):
        if may_recover(st):
            st.recent_outputs.clear()          # fresh slate for the recovered plan
            _recap = _progress_recap(st.convo)
            # The repeated assistant turn goes in BEFORE the nudge — else two
            # consecutive user turns (the prior OBSERVATION + this nudge)
            # break providers like claude_local.
            yield from nudge(
                st, "↺ repeated output — recap + nudge to continue",
                "[loop guard — not the user] You repeated the SAME output — "
                "that makes no progress. "
                + (_recap + ". " if _recap else "")
                + "Take the NEXT, DIFFERENT step now: act on something not yet "
                "done (e.g. the next unread file), or output `FINAL: <answer>` "
                "if the task is fully complete. Do NOT repeat a previous action.",
                reply=out)
            return "continue"
        return (yield from finish_stuck(
            st, "You keep sending the same reply.",
            Pause("I seem to be going in circles on this. Could you "
                  "clarify what you'd like me to do, or give a bit "
                  "more detail? (I stopped rather than keep retrying "
                  "the same thing.)"),
            reply=out, prepare=st.recent_outputs.clear))

    return None


_IDLE_REPLIES = IDLE_REPLIES      # the tests count steps against it


def _last_reply(st) -> str:
    for m in reversed(getattr(st, "convo", None) or []):
        if isinstance(m, dict) and m.get("role") == "assistant":
            return _text_of(m)
    return ""


def _idle_reply_guard(st):
    """A reply that ran no tool and did not end the turn (narration, a
    refused FINAL, a second plan-mode question). Any tool call resets the
    count; a run that keeps talking without acting is a loop, whatever its
    step count. The first trip nudges, the next one stops and asks — that
    budget refills only when the model acts. Returns continue/return."""
    signal = detect("reply", st, _last_reply(st))
    if signal is None:
        return "continue"
    if signal.kind == MONOLOGUE:
        # Three replies in a row that run no tool and say the same thing:
        # a monologue. Change approach now; do not wait for eight.
        return (yield from change_approach(
            st, "You keep saying the same thing without acting."))
    if signal.detail == "nudge":
        yield from nudge(
            st, "↺ replying without acting — nudge to act or finish",
            "[loop guard — not the user] Your last replies ran no tool and "
            "did not finish. Either take the next ACTION now, or answer with "
            "`FINAL: <answer>` — or, if you need something from the user, "
            "ask ONE clear question.")
        return "continue"
    return (yield from finish_stuck(
        st, "You keep replying without acting.",
        Pause("I keep replying without making progress. I've paused — "
              "could you tell me what you'd like me to do next?")))


def _builder_nudge(st, builder, n):
    """Once a builder session has interviewed enough, inject a one-time reminder
    to call the finalize tool NOW so the session ends with an artifact."""
    # Builder nudge (#7): a local model can interview forever and never emit
    # the finalize tool, leaving the session with no artifact. Once it has had
    # enough back-and-forth, inject a one-time reminder to finalize NOW.
    if builder and not st.builder_nudged and n >= _BUILDER_NUDGE_AFTER:
        st.builder_nudged = True
        _fin = _BUILDER_FINALIZE_TOOL.get(builder, _THE_FINALIZE_TOOL)
        st.convo.append({"role": "user", "content":
            f"[system reminder] You have gathered enough detail. Call "
            f"`{_fin}` NOW with the collected values to finish — do not keep "
            f"asking questions. If one required value is genuinely missing, "
            f"ask ONLY for that, then finalize."})
