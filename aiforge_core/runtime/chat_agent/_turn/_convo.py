"""Building the turn's conversation: the budget-capped system prompt with its
codegraph and sandbox directives, the history folded into it, and
directives appended mid-turn."""
from __future__ import annotations

import os
import re

from .._context import (
    _WEB_LOOKUP_DIRECTIVE,
    _cap_system_prompt,
    _cave_mode,
    _compress_prompt,
    _has_web_intent,
    _split_asks,
    _sys_prompt_budget_chars,
    _text_of,
)
from .._native import _batch_cap
from .._prompt_text import (
    _SYSTEM,
    BATCH_READS_RULE,
    DECOMPOSE_RULE,
    GOAL_LOOP_RULE,
    LONG_RUN_RULE,
    SUBAGENT_ASK_RULE,
    BIG_SPAWN_RULE,
)
from .._tools import (
    _preferences_context,
    _rules_context,
)
from ._blocks import (
    _append_context_blocks,
    _prepend_priority_blocks,
)


def _codegraph_directive(cwd, readonly_mode) -> str:
    """Ensure this repo's codegraph index (skipped in read-only modes — the
    build writes a .codegraph/ dir into the repo) and return the "CODEGRAPH IS
    AVAILABLE" tool directive when the shared gate says it is usable this run,
    else ''."""
    try:
        from aiforge_core.runtime.tools import codegraph as _cg
        if not readonly_mode:
            _cg.ensure_indexed(cwd)
        if _cg.enabled_for_run(cwd):
                return (
                    "\n\nCODEGRAPH IS AVAILABLE (a pre-built code-relation index "
                    "for THIS repo). USE IT — do not rediscover with grep what "
                    "the graph already knows:\n"
                    "- BEFORE editing or extending any EXISTING symbol, call "
                    "codegraph_callers AND codegraph_impact on it to find every "
                    "call site + everything a change would affect. Grep misses "
                    "call sites and matches comments/strings; the graph does not.\n"
                    "- To ORIENT on an unfamiliar area, call codegraph_explore "
                    "with the task in plain words FIRST (before list_dir/grep).\n"
                    "- To locate a definition, use codegraph_query, not grep.\n"
                    "Tools:\n"
                    "- codegraph_explore  {\"query\": \"where amounts are parsed\"}  "
                    "relevant symbols + their source for a natural-language query\n"
                    "- codegraph_query    {\"query\": \"clean_amount\"}   find a "
                    "symbol + its defining file:line\n"
                    "- codegraph_callers  {\"symbol\": \"foo\"}   every caller of foo\n"
                    "- codegraph_callees  {\"symbol\": \"foo\"}   what foo calls\n"
                    "- codegraph_impact   {\"symbol\": \"foo\"}   blast-radius of "
                    "changing foo — ALWAYS call before editing a shared symbol")
    except Exception:  # noqa: BLE001 — never break prompt build
        pass
    return ""


def _seed_prompt(messages, cwd, readonly_mode, *, native=False, plan_mode=False,
                 session_id=None):
    """Seed the system prompt: extract the raw last-user message, load cave/rules/
    prefs, format the core prompt, and apply the catalog + codegraph gates.
    Returns (last_user, cave, rules, prefs, sys_msg). ``session_id`` lets the
    rules block carry the rules captured for THIS chat.

    Native mode sends rules and no tool catalog. Plan mode sends the short
    read-and-plan rules, not the act prompt. The text catalog is the fallback
    for a model that cannot call tools."""
    last_user = next(
        (_text_of(m) for m in reversed(messages)
         if (m.get("role") or "user") == "user" and m.get("content")), "")
    # _text_of flattens a multimodal (vision) turn's list content to text, so the
    # .split() below can't crash on a list.
    last_user = last_user.split("\n\n---\n[Interpreted request")[0].strip() or last_user

    # Inject a fresh repo map every turn so the agent ALWAYS knows the
    # directory structure of the working dir without re-searching it on
    # each follow-up question (the conversation history only carries prior
    # answers, not the structure it discovered last turn).
    cave = _cave_mode()
    rules = _rules_context(cwd, last_user, session_id=session_id)
    prefs = _preferences_context(cwd)
    if native:
        from .._native_prompt import native_rules, plan_rules
        sys_msg = plan_rules(cwd) if plan_mode else native_rules(cwd)
    else:
        sys_msg = _SYSTEM.format(cwd=cwd)
        # Advertise only integrations this install can reach. Same principle as the
        # CodeGraph gate below: a tool the model is told about but that always
        # answers `*_not_configured` costs prompt budget and invites a wrong pick.
        try:
            from .._catalog_gate import gate_catalog
            sys_msg, _ungated = gate_catalog(sys_msg)
        except Exception:  # noqa: BLE001 — never let gating break a turn
            pass
        # CodeGraph tools are advertised ONLY when actually usable on this run —
        # native mode does not write a tool catalog: those tools, when this
        # turn actually has them, are already on the request's tool list.
        if not plan_mode:
            sys_msg += _codegraph_directive(cwd, readonly_mode)
    sys_msg += _sandbox_directive(readonly_mode)
    return last_user, cave, rules, prefs, sys_msg


def _language_directive(role) -> str:
    """The reply language chosen in Settings, or "" (no preference)."""
    try:
        from aiforge_core.config import response_language
        return response_language.for_role(role)
    except Exception:  # noqa: BLE001 — never break prompt build
        return ""


def _sandbox_directive(readonly_mode: bool) -> str:
    """Inside the docker-mode sandbox the agent owns the box: it must install
    whatever the task needs and finish, not stop at "command not found"."""
    try:
        from aiforge_core.runtime.tools import command_risk
        if readonly_mode or not command_risk.in_sandbox():
            return ""
    except Exception:  # noqa: BLE001
        return ""
    repos = os.environ.get("AIFORGE_REPO_ROOT") or "~/.aiforge/repos"
    return ("\n\nSANDBOX: you run inside a disposable Ubuntu 24.04 box with "
            "passwordless sudo and open network. Install ANY package the task "
            "needs (`sudo apt-get update && sudo apt-get install -y <pkg>`, "
            "pip, npm) and complete the task; never stop because a tool is "
            "missing. Packages come from the configured internal registries. "
            f"Projects live in {repos}; the user's own files outside the "
            "mounted folders are not reachable. Pushing, opening PRs and "
            "deleting data still need the user's OK." + _host_directive())


def _host_directive() -> str:
    """What `./run.sh --host-access` adds to the sandbox rules, or ""."""
    from aiforge_core.runtime import host_access
    if not host_access.enabled():
        return ""
    return ("\n\nHOST ACCESS is on. `docker` here drives the HOST's docker (its "
            "containers, not this box's), and `on-host '<command>'` runs a shell "
            "command on the host itself. Use them only when the task is about the "
            "host. Reads run at once; a change (stop, restart, rm, up, build, "
            "install, a file write) follows this chat's approval setting. Send it as "
            "its own command, not inside a script. Folders you mount with `docker run "
            "-v` or compose are HOST paths. This box is the container `aiforge`: "
            "never stop, restart or remove it or the `aiforge-*` containers.")


#: A request this long is treated as big even when it is one sentence-block.
_BIG_REQUEST_CHARS = 600


def _own_words(last_user: str) -> str:
    """The user's message without a reference-only handoff under it. The parts
    of THAT block ("NEXT: add mul and div") are not asks of this message: read
    as such they became a checklist the model had to finish, and a chat asked
    "what is the capital of France?" went back to the unfinished refactor."""
    from aiforge_core.runtime.handoff import REFERENCE_MARK
    return (last_user or "").split("\n\n---\n" + REFERENCE_MARK)[0]


def _task_list(role, words, messages, cwd, session_id, act) -> list[str]:
    """The parts of the user's message as the turn's task list: written by
    the model in a chat act turn (refined, with a check per item), else — or
    when that call fails — split from the wording."""
    from . import _plan_llm
    # A turn the harness started (a resume brief, a finished command) is not
    # the user asking for new work.
    if act and session_id is not None and _plan_llm.enabled() \
            and not (words or "").lstrip().startswith("⟳"):
        _say_planning(session_id)
        planned = _plan_llm.plan_asks(role, _request_only(words), messages,
                                      cwd, session_id)
        if planned is not None:
            return planned
    return _split_asks(words)


def _say_planning(session_id) -> None:
    """The plan call runs before the turn's first event: say so in the live
    run (and in the run's phase, which a quiet spell reports)."""
    try:
        from aiforge_core.runtime import chat_runs
        chat_runs.set_phase(session_id, "writing the task list")
        chat_runs.publish(session_id, {"type": "thought", "role": "system",
                                       "text": "⧗ writing the task list…"})
    except Exception:  # noqa: BLE001 — a status line never breaks a turn
        pass


def _request_only(words: str) -> str:
    """The user's request without a block the harness put under it (a
    retry's resume brief, a hand-off, the enhancer's restatement): what was
    done or planned before is not new work. A "continue" whose resume brief
    quotes the request is that request."""
    from aiforge_core.runtime.chat_resume import quoted_request
    from ._state import _ADDED_BLOCKS
    text = words or ""
    for marker in _ADDED_BLOCKS:
        text = text.split(marker)[0]
    if len(text.strip()) < 40:
        quoted = quoted_request(words or "")
        if quoted:
            return quoted
    return text


def _recipes_text(cwd) -> str:
    """The RECIPES block for the project ``cwd`` is in ("" when none / off).
    Looked up at the main checkout's root, so a chat worktree shares them."""
    try:
        from aiforge_core.runtime import recipes, repo_ident
        return recipes.block(repo_ident.git_toplevel(cwd) or cwd)
    except Exception:  # noqa: BLE001 — a recipes read never breaks prompt build
        return ""


def _targets_text(session_id) -> str:
    """The TARGETS block for this session ("" when none / off)."""
    try:
        from aiforge_core.runtime import targets
        return targets.block(session_id) if session_id is not None else ""
    except Exception:  # noqa: BLE001 — targets module lands in Task 5
        return ""


def _lessons_text(session_id) -> str:
    """This chat's LESSONS block ("" when none / off): the user's corrections
    and the approaches that failed, from every earlier turn."""
    try:
        from aiforge_core.runtime import chat_lessons
        return chat_lessons.block(session_id) if session_id is not None else ""
    except Exception:  # noqa: BLE001 — a lessons read never breaks prompt build
        return ""


def _goals_text(session_id, builder, strict_finish) -> str:
    """This chat's GOALS block ("" when none / off): every goal the user set,
    and the one this turn works on. Not for a builder or a pipeline worker:
    their request is a machine-built seed, not the user's goal."""
    if session_id is None or builder or strict_finish:
        return ""
    try:
        from aiforge_core.runtime import chat_goals
        return chat_goals.block(session_id)
    except Exception:  # noqa: BLE001 — a goals read never breaks prompt build
        return ""


def _build_convo(messages, cwd, role, *, readonly_mode, plan_mode,
                 analyze_mode, builder, strict_finish, session_id, native=False,
                 unlimited=False, stable_system=False, carried=False):
    """Build the ReAct conversation: assemble the budget-capped system prompt
    (rules, prefs, banners, catalog/codegraph gates, multi-ask checklist, and
    every dynamic context block via the shared bundle), fold history + vision
    images into the message list. Returns
    ``(convo, bundle, asks, dropped_playbooks)``."""
    last_user, cave, rules, prefs, sys_msg = _seed_prompt(
        messages, cwd, readonly_mode, native=native, plan_mode=plan_mode,
        session_id=session_id)
    _core = sys_msg              # the same for every message of the chat
    # Multi-part message (simple mode has no enhancer/spec, so nothing else
    # tracks the parts): derive an ASK CHECKLIST and pin it HIGH in the
    # system prompt — the model must cover every part, not answer #1 and stop.
    # Skipped on strict_finish (pipeline Doer / subtask runners): there the
    # "user message" is a MACHINE-built seed whose instruction bullets
    # ("CONTEXT-FIRST…", "MINIMAL DIFF…") are style rules, not asks — counting
    # them made the Doer enumerate its own charter in FINAL and burned an extra
    # model turn on the completeness gate every run.
    from .._native_prompt import is_plan_execution
    _asks = [] if (builder or strict_finish or is_plan_execution(last_user)) \
        else _task_list(role, _own_words(last_user), messages, cwd, session_id,
                        act=not (readonly_mode or plan_mode or analyze_mode))
    sys_msg = _prepend_priority_blocks(
        sys_msg, _asks, prefs, rules, analyze_mode, plan_mode, builder,
        recipes_text=_recipes_text(cwd),
        targets_text=_targets_text(session_id),
        lessons_text=_lessons_text(session_id),
        goals_text=_goals_text(session_id, builder, strict_finish))
    # Reply language (Settings): part of the protected core, never trimmed —
    # a half-kept block said "write in X" and lost its "never change code or
    # protocol markers" clause. (llm.client adds it for every other call.)
    _lang = _language_directive(role)
    if _lang:
        sys_msg += "\n\n" + _lang
    # Where the per-message blocks start and end around the core (stable mode).
    _pre_len = len(sys_msg) - len(_core) - (len(_lang) + 2 if _lang else 0)
    _core_end = len(sys_msg)
    # C2: budget the (un-condensable) system prompt. The CORE prompt + rules
    # above are ALWAYS kept; each optional block below is appended via a
    # budget-aware helper that truncates/drops it (lowest priority = appended
    # last = dropped first) when it would blow the cap. `_cap_system_prompt`
    # is the final backstop guaranteeing len(sys_msg) <= cap.
    _sys_cap = _sys_prompt_budget_chars(role)
    _sys_core_len = len(sys_msg)
    _sys_dropped: list[str] = []
    _sys_seen_blocks: set[str] = set()

    def _add_sys_block(label: str, block: str) -> None:
        nonlocal sys_msg
        if not block:
            return
        # A skill, workflow, OKF brief, or memory hit already in this turn
        # (the seed, or an earlier block) is not pasted again. The first copy
        # stays. A changed body still comes through whole.
        _kind = {"skills": "skill", "workflows": "workflow",
                 "recall": "memory", "project-memory": "okf"}.get(label)
        if _kind:
            from aiforge_core.runtime.context_seen import shrink_block
            block = shrink_block(
                [*messages, {"role": "system", "content": sys_msg}], _kind, block)
            if not block:
                return
        # R7: don't spend budget on a block whose exact text was already added
        # (e.g. prev-session vs a recall block that surfaced the same content).
        _bkey = " ".join(block.split())
        if _bkey in _sys_seen_blocks:
            return
        _sys_seen_blocks.add(_bkey)
        addition = "\n\n" + block
        if len(sys_msg) + len(addition) <= _sys_cap:
            sys_msg += addition
            return
        room = _sys_cap - len(sys_msg)
        if room > 400:              # enough left for a meaningful truncated slice
            sys_msg += addition[:room] + "\n…(truncated to fit context)\n"
        _sys_dropped.append(label)

    # WEB-LOOKUP directive FIRST — it's short + critical, so it must outrank the
    # big optional blocks (repo-map/recall) under a tight window (blocks added
    # LATER drop first). Without top priority the "no web access" notice got
    # trimmed exactly when context was full, and the model answered from stale
    # memory. Read-only tool → safe in plan/analyze too. (Detected on last_user;
    # a bare URL is excluded — it already routes to web_crawl.)
    if last_user and _has_web_intent(last_user):
        _add_sys_block("web-lookup", _WEB_LOOKUP_DIRECTIVE)
    _big = len(_asks) > 1 or len(last_user or "") >= _BIG_REQUEST_CHARS
    if unlimited and _big and not readonly_mode and not builder:
        _add_sys_block("long-run", LONG_RUN_RULE)
    elif _big and not readonly_mode and not builder:
        _add_sys_block("decompose", DECOMPOSE_RULE)
    if native and _batch_cap() > 1:
        _add_sys_block("batch-reads", BATCH_READS_RULE)
    if last_user and not readonly_mode and not builder and wants_goal_loop(last_user):
        _add_sys_block("goal-loop", GOAL_LOOP_RULE)
    if (_big and not readonly_mode and not builder
            and os.environ.get("AIFORGE_CHAT_BIG_SPAWN", "0").strip().lower()
            in ("1", "true", "yes", "on")):
        _add_sys_block("big-spawn", BIG_SPAWN_RULE)
    if last_user and not builder and wants_subagent(last_user):
        _add_sys_block("subagent-ask", SUBAGENT_ASK_RULE)

    _bundle, _img_blocks = _append_context_blocks(
        _add_sys_block, cwd, last_user, messages, session_id, role, cave,
        ample=_sys_cap >= _AMPLE_SYS_CHARS)
    if _sys_dropped:                # one-line note so the trim is visible
        _add_sys_block("_note", "[context note: dropped/trimmed lower-priority "
                       "blocks to fit the window: " + ", ".join(_sys_dropped) + "]")
    # A dropped WORKFLOWS/SKILLS block means the agent may skip a mandatory
    # user procedure (e.g. branch-then-MR) — surface that to the USER instead
    # of failing silently inside the prompt.
    _dropped_playbooks = [b for b in ("workflows", "skills") if b in _sys_dropped]
    _turn_text = ""
    if stable_system and _pre_len >= 0 and sys_msg[_pre_len:_core_end].startswith(_core):
        # One rolling context: the system message stays byte-identical from
        # message to message, so the model server keeps reusing the whole
        # conversation it already processed. What this message picked (rules,
        # skills, workflows, recall, the checklist) rides in a note next to it.
        _turn_text = (sys_msg[:_pre_len] + sys_msg[_core_end:]).strip()
        sys_msg = sys_msg[_pre_len:_core_end]
        _turn_text = _turn_text[:max(0, _sys_cap - len(sys_msg))]
        sys_msg = _compress_prompt(sys_msg)
        _turn_text = _compress_prompt(_turn_text) if _turn_text else ""
    else:
        # Final backstop: guarantee the system prompt is under the cap (keeps
        # the core + rules at the front; truncates the injected tail).
        sys_msg = _cap_system_prompt(sys_msg, _sys_cap, protect=_sys_core_len)
        sys_msg = _compress_prompt(sys_msg)   # trim whitespace bloat (caveman-style)
    convo = _history_to_convo(sys_msg, messages, _img_blocks)
    if _turn_text:
        _insert_turn_note(convo, _turn_text)
    # The session ACTION LOG (what was run, what worked, what failed, what is
    # left to clean up): a harness note right before the newest message. Not
    # in the system message and not in the earlier turns, so both keep their
    # bytes and a prefix-keyed prompt cache survives from turn to turn.
    # A carried transcript already holds what was run: no second account of it.
    if session_id is not None and not carried:
        try:
            from aiforge_core.runtime import action_log
            action_log.insert_note(convo, session_id, cwd)
        except Exception:  # noqa: BLE001 — the log never breaks a turn
            pass
    return convo, _bundle, _asks, _dropped_playbooks


#: Opens the note that carries one message's prompt blocks (stable mode).
TURN_NOTE_OPEN = "<<AIFORGE_TURN_CONTEXT>>"
#: Closes it: what the harness adds to the message after the note (the
#: "Already read" block of a resumed turn) is not part of it.
TURN_NOTE_CLOSE = "<<END_AIFORGE_TURN_CONTEXT>>"
#: The reply that used to follow the note when it was a message of its own.
#: No longer written; a conversation saved by an older build may hold it.
TURN_NOTE_ACK = "Understood — I will apply that to your next message."


def is_turn_note(m) -> bool:
    """A note that is a message of its own (as older builds wrote it)."""
    return (isinstance(m, dict) and m.get("role") == "user"
            and isinstance(m.get("content"), str)
            and m["content"].startswith(TURN_NOTE_OPEN))


_TURN_NOTE_RE = re.compile(r"\s*" + re.escape(TURN_NOTE_OPEN) + r".*?(?:"
                           + re.escape(TURN_NOTE_CLOSE) + r"|\Z)", re.S)


def strip_turn_note(text: str) -> str:
    """``text`` without the note: the user's words, and whatever was added to
    the message after the note (a steer, the "Already read" block)."""
    return _TURN_NOTE_RE.sub("", text or "") if TURN_NOTE_OPEN in (text or "") else (text or "")


def _texts(m) -> list:
    c = m.get("content") if isinstance(m, dict) else None
    if isinstance(c, str):
        return [c]
    if isinstance(c, list):
        return [str(p.get("text") or "") for p in c if isinstance(p, dict)]
    return []


def has_turn_note(convo) -> bool:
    """The note is still somewhere in ``convo``. The marker on a line of its
    own: one quoted inside a one-line summary of the message is not the note."""
    return any(TURN_NOTE_OPEN + "\n" in text for m in convo or () for text in _texts(m))


def turn_note_of(convo) -> str:
    """The note's text as it stands in ``convo`` ("" when there is none)."""
    found = ""
    for m in convo or ():
        for text in _texts(m):
            if TURN_NOTE_OPEN + "\n" not in text:
                continue
            found = text[text.index(TURN_NOTE_OPEN):]
            end = found.find(TURN_NOTE_CLOSE)
            if end >= 0:
                found = found[:end + len(TURN_NOTE_CLOSE)]
    return found


def _insert_turn_note(convo: list, text: str) -> None:
    """Put ``text`` at the END of the newest user message, as a harness note
    (the user's words stay first, and the saved transcript cuts it off there).

    Never as a message of its own before it: roles alternate, so that needed
    a one-line reply in the assistant's place ("Understood — I will apply
    that to your next message."), and the model gave that line back as its
    answer to a short message."""
    body = (f"{TURN_NOTE_OPEN}\n[Harness context for the message above — rules, "
            f"skills and memory picked for it by the harness, not written by me. "
            f"Do not reply to this block: do what the message above asks.]\n{text}"
            f"\n{TURN_NOTE_CLOSE}")
    if not convo or convo[-1].get("role") != "user":
        return
    last = convo[-1]
    content = last.get("content")
    if isinstance(content, str):
        last["content"] = content + "\n\n" + body
    elif isinstance(content, list):
        last["content"] = [*content, {"type": "text", "text": body}]


_SUBAGENT_RE = re.compile(
    r"\b(?:sub[- ]?agents?|spawn(?:ed|ing)?\s+(?:an?\s+|one\s+|two\s+|\d+\s+)?(?:new\s+)?agents?"
    r"|(?:separate|another|second|parallel|helper)\s+agents?|agents?\s+in\s+parallel"
    r"|delegate\s+(?:it|this|that|them)?\s*to\s+(?:an?\s+)?agent)\b", re.I)


def wants_subagent(text: str) -> bool:
    """The user asked for the work (or a part) to run in a sub-agent."""
    return bool(_SUBAGENT_RE.search(text or ""))


_GOAL_LOOP_RE = re.compile(
    r"\b(?:loop(?:ing)?\s+(?:until|till|on|it)|in\s+a\s+loop|iterate|keep\s+(?:going|trying|at\s+it|working)"
    r"|(?:until|till)\s+(?:it|they|we|you|the)\b|do\s+not\s+stop|don'?t\s+stop"
    r"|target\s+is|must\s+(?:be\s+)?(?:under|within|below|less\s+than)"
    r"|should\s+(?:be\s+)?(?:under|within|below|less\s+than)"
    r"|within\s+\d+\s*(?:ms|milliseconds?|seconds?|s)\b)", re.I)


def wants_goal_loop(text: str) -> bool:
    """The message gives a target and asks to keep going until it is met.
    ``AIFORGE_CHAT_GOAL_LOOP=0`` turns the rule off."""
    from aiforge_core.runtime.stuck_policy import Policy
    if not Policy.load().goal_loop:
        return False
    return bool(_GOAL_LOOP_RE.search(text or ""))


#: A system-prompt budget this large holds every block, so none is dropped by
#: priority and the order can follow prompt-cache stability instead.
_AMPLE_SYS_CHARS = 120_000


def _history_to_convo(sys_msg, messages, _img_blocks):
    """Assemble the message list: system prompt + each history turn, then fold
    this turn's vision image parts into the latest user turn (multimodal
    content) when the model is vision-capable. Returns ``convo``."""
    convo: list[dict] = [{"role": "system", "content": sys_msg}]
    for m in messages:
        r = m.get("role") or "user"
        convo.append({"role": "assistant" if r == "assistant" else "user",
                      "content": m.get("content") or ""})
    # When the model is vision-capable, fold the actual images into the latest
    # user turn (multimodal content) so it can SEE them, not just their text.
    if _img_blocks:
        for _m in reversed(convo):
            if _m.get("role") == "user":
                _m["content"] = [{"type": "text", "text": _m.get("content") or ""},
                                 *_img_blocks]
                break
    return convo


def _append_directive(st, _directive):
    """Append a steer/reject directive as a user turn — merged into a trailing
    user turn (list-safe for a vision turn) to avoid two consecutive user turns
    that break some providers, else a fresh turn."""
    # If the last turn is already a user message (e.g. the
    # OBSERVATION we just appended after a tool step), MERGE the
    # steer into it — two consecutive user turns break some
    # providers (claude_local). Otherwise append a fresh user turn.
    _last = st.convo[-1] if st.convo else None
    if _last is not None and _last.get("role") == "user":
        _c = _last.get("content")
        if isinstance(_c, list):
            # A VISION turn's content is a list of parts. `+=` on a
            # list extends it with the string's CHARACTERS: one
            # steer became 364 single-character parts, invisible to
            # _text_of (so the condenser and the context meter both
            # missed it) while still being sent.
            _c.append({"type": "text", "text": _directive})
        else:
            _last["content"] = f"{_c or ''}\n\n{_directive}"
    else:
        st.convo.append({"role": "user", "content": _directive})
