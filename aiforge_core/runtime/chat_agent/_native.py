"""Native OpenAI tool-calling for the simple chat loop.

The text ACTION/ARGS_JSON protocol makes local models emit ``ARGS_JSON: {}``
(arg-less tool calls). Native function-calling — what OpenWebUI uses on the same
endpoints — returns real structured arguments. This module decides WHEN to use
native (per-model capability probe + env override) and adapts a native reply
back into the exact text step the existing loop already parses — so the whole
loop (dispatch, edit-guard, verify, compaction) is reused unchanged; native FC
only changes HOW the next step is produced. Text protocol stays the fallback.
"""
from __future__ import annotations

import json
import logging
import os
import re

# Tool selection and history replay live in their own modules; these names
# stay importable from here.
from ._native_replay import (  # noqa: F401
    _parse_action_block,
    flatten_tool_messages,
    to_native_messages,
)
from ._native_select import (  # noqa: F401
    _convo_text,
    _cue_body,
    helped_names,
    remember_session_tools,
    select_native_tools,
    used_families,
)

log = logging.getLogger("aiforge.chat.native")

# model id -> native-tool support (probed once, then cached).
_NATIVE_CACHE: dict[str, bool] = {}
#: Chats whose NEXT model call may only edit files (see force_write_next).
_FORCE_WRITE: set = set()
#: How many forced-write model calls remain for a chat. Default is one real
#: edit (a 3-step burst made sqlglot abandon Tokens at 0/12). Counters still
#: exist so a non-edit (plan_progress) does not spend the step.
_FORCE_WRITE_LEFT: dict = {}
#: Default forced-write steps when the probe guard arms one.
FORCE_WRITE_BURST = 1
#: The tools a forced write step offers: the one shared list of writing tools.
from aiforge_core.runtime.tools.mutating import FILE_WRITE_TOOLS as WRITE_TOOLS  # noqa: E402


def force_write_next(session_id, steps: int | None = None) -> None:
    """The next native call(s) of this chat offer only the edit tools, with
    tool_choice="required": a model that ignored two "write the change"
    notes (20 shell probes, no edit) is made to write. Default one real
    edit (see ``_force_write_must_edit``); a longer burst is opt-in via
    ``steps``. Costs a prompt re-read; the loops it ends cost 20+ minutes."""
    if session_id is None:
        return
    n = FORCE_WRITE_BURST if steps is None else max(1, int(steps))
    left = _FORCE_WRITE_LEFT.get(session_id, 0)
    _FORCE_WRITE_LEFT[session_id] = max(left, n)
    _FORCE_WRITE.add(session_id)


def _narrow_forced_tools() -> bool:
    """``AIFORGE_FORCE_WRITE_NARROW_TOOLS=1``: a forced write step offers only
    the edit tools (the old behaviour). Off by default — it costs a full
    prompt re-read on every forced step and servers did not honour it."""
    return os.environ.get("AIFORGE_FORCE_WRITE_NARROW_TOOLS", "0").lower() in (
        "1", "true", "yes")


def clear_force_write(session_id) -> None:
    """Drop a forced write or final step not yet used (a new turn, a steer)."""
    _FORCE_WRITE.discard(session_id)
    _FORCE_WRITE_LEFT.pop(session_id, None)
    _FORCE_FINAL.discard(session_id)


def _tool_names(msg: dict) -> list[str]:
    names = []
    for c in msg.get("tool_calls") or []:
        if not isinstance(c, dict):
            continue
        n = (c.get("function") or {}).get("name") or c.get("name")
        if n:
            names.append(str(n))
    return names


def _spend_force_write(session_id) -> None:
    left = _FORCE_WRITE_LEFT.get(session_id, 1) - 1
    if left <= 0:
        _FORCE_WRITE.discard(session_id)
        _FORCE_WRITE_LEFT.pop(session_id, None)
    else:
        _FORCE_WRITE_LEFT[session_id] = left
        _FORCE_WRITE.add(session_id)


def _force_write_must_edit(client, role, msgs, send, msg, session_id) -> dict:
    """Only a real file edit spends a forced-write step.

    boc4a: the server returned ``plan_progress`` despite edit-only tools, the
    burst burned on board updates, and zero files changed for 35 minutes.
    """
    names = _tool_names(msg)
    wrote = [n for n in names if n in WRITE_TOOLS]
    if wrote:
        _spend_force_write(session_id)
        return msg
    log.info("forced write got %s — not an edit; retrying once",
             names or ["(no tool)"])
    _FORCE_WRITE.add(session_id)          # keep the burst; nothing spent
    nudge = {
        "role": "user",
        "content": (
            "[harness — not the user] Your next step can ONLY edit files "
            "(file_patch / multi_edit / file_write). Do not call "
            "plan_progress, read tools, or the shell. Write the change for "
            "the running board item now."),
    }
    try:
        again = client.complete_raw(
            role, list(msgs) + [nudge], tools=send, tool_choice="required")
    except Exception as exc:  # noqa: BLE001
        log.debug("forced write retry failed: %s", exc)
        out = dict(msg)
        out["tool_calls"] = []          # never run plan_progress as a "write"
        return out
    if _thought_out(again):
        again = _after_thought_out(client, role, list(msgs) + [nudge],
                                   send, "required", again, session_id)
    again_names = _tool_names(again)
    again_wrote = [n for n in again_names if n in WRITE_TOOLS]
    if again_wrote:
        _spend_force_write(session_id)
        keep = []
        for c in again.get("tool_calls") or []:
            n = (c.get("function") or {}).get("name") or c.get("name")
            if n in WRITE_TOOLS:
                keep.append(c)
        out = dict(again)
        out["tool_calls"] = keep
        return out
    # boc5a: read_lines/plan_progress forever → 40 forced steps, never spent
    # the burst, burned the hour. Drop the non-edit and spend one step so
    # the burst ends.
    log.info("forced write retry still %s — dropping and spending one step",
             again_names or names or ["(no tool)"])
    _spend_force_write(session_id)
    # boc7a: clearing tool_calls left empty/scaffolding content → the text
    # parser emitted "malformed step (protocol scaffolding only)" mid-native
    # and the model kept calling run_command. Hand the loop a THOUGHT continue
    # so the next native step stays on edit tools / the board item.
    return {
        "role": "assistant",
        "content": (
            "THOUGHT: [harness] forced write skipped (got "
            f"{again_names or names or ['no tool']}) — next step must "
            "file_patch / multi_edit / file_write the running board item; "
            "do not run_command or read first."),
        "tool_calls": [],
    }


#: Chats whose NEXT native call may not call a tool (see force_final_next).
_FORCE_FINAL: set = set()


def force_final_next(session_id) -> None:
    """The next native call of this chat gets tool_choice="none": the model
    must write its answer. From the done watch it goes through every finish
    check like any other answer; at the turn deadline it is accepted as is."""
    if session_id is not None:
        _FORCE_FINAL.add(session_id)


def _protocol_setting() -> str:
    """``native`` (DEFAULT) | ``text`` | ``auto``. Native is the default
    everywhere — the text ACTION/ARGS_JSON protocol is the fumble-prone legacy
    path. ``auto`` probes the model once; ``text`` forces the legacy protocol.
    Native self-heals to text at runtime only on a DEFINITIVE tools-rejection
    (see :func:`make_native_complete_fn`), so defaulting native is safe even for
    an occasional model that can't do tools."""
    v = (os.environ.get("AIFORGE_CHAT_TOOL_PROTOCOL", "native") or "native").strip().lower()
    return v if v in ("native", "text", "auto") else "native"


def reset_native_cache() -> None:
    _NATIVE_CACHE.clear()


def _probe_timeout() -> int:
    try:
        return int(os.environ.get("AIFORGE_CHAT_NATIVE_PROBE_TIMEOUT_S", "12"))
    except (TypeError, ValueError):
        return 12


def _model_for(role: str) -> str:
    try:
        from aiforge_core.llm.router import resolve
        return resolve(role).model or role
    except Exception:  # noqa: BLE001
        return role


def _tools_unsupported(exc: Exception) -> bool:
    """A DEFINITIVE 'this endpoint can't do native tools' signal (vs a transient
    busy/timeout/transport error). Only a tools/function rejection counts — a
    timeout or connection drop on a model that's merely loading is inconclusive
    and must NOT permanently disable native."""
    # A 5xx / 429 is transient (busy / loading / rate-limited), NEVER a
    # definitive tools-rejection — check the code FIRST, before consuming the
    # one-shot body, so a transient error can't disable native.
    code = getattr(exc, "code", 0)
    if code == 429 or (isinstance(code, int) and code >= 500):
        return False
    # A tools-incapable OpenAI-compatible endpoint returns HTTP 400 whose REASON
    # is in the response BODY — `str(exc)` alone is just "HTTP Error 400: Bad
    # Request" (no tool/reject word). Classify on str(exc) + the HTTP body.
    try:
        from aiforge_core.llm.client._errors import http_err_body
        body = http_err_body(exc)
    except Exception:  # noqa: BLE001
        body = ""
    m = (str(exc) + " " + body).lower()
    mentions_tools = "tool" in m or "function" in m
    # DELIBERATELY excludes generic 400 words — 'invalid' (every OpenAI-compatible
    # 400 body carries `"type":"invalid_request_error"`), 'unknown' ('Unknown
    # parameter'), 'unrecognized'/'unexpected' (Jackson 'Unrecognized field') —
    # each of which, paired with a tools-schema echo (contains "function"), would
    # falsely + PERMANENTLY disable native. The tokens below name a real
    # tools-CAPABILITY rejection and do NOT appear in a generic 400.
    rejected = any(t in m for t in (
        "unsupported", "not support", "does not support", "no such tool",
        "no such function", "not allowed", "not implemented", "not capable",
        "tools are disabled", "function calling is disabled"))
    return mentions_tools and rejected


def _probe_native(role: str) -> bool:
    """Force one tiny tool call; the endpoint supports native FC iff it returns
    a ``tool_calls`` reply. Result is cached per model — but ONLY a definitive
    outcome (a real response, or a tools-rejection error). A transient failure
    (timeout / busy / model reloading) is inconclusive: it is NOT cached and we
    stay OPTIMISTIC (return True) so a momentary endpoint hiccup can't disable
    native for the whole process lifetime (it re-confirms on the next turn).
    Never raises."""
    model = _model_for(role)
    if model in _NATIVE_CACHE:
        return _NATIVE_CACHE[model]
    from aiforge_core.llm import client
    tools = [{"type": "function", "function": {
        "name": "aiforge_ping", "description": "Acknowledge readiness.",
        "parameters": {"type": "object",
                       "properties": {"ack": {"type": "string"}},
                       "required": []}}}]
    msgs = [{"role": "user", "content": "Call the aiforge_ping tool with ack='ok'."}]
    # tool_choice MUST be a string ("none"/"auto"/"required") — LM Studio (and
    # some other OpenAI-compatible servers) reject the object form with HTTP 400
    # ("Invalid tool_choice type: 'object'"). "required" forces a call so the
    # probe gets a deterministic positive signal on a tool-capable endpoint.
    try:
        # A capability probe, not the work: it does not wait out an outage
        # (inconclusive → optimistic below); the real call that follows does.
        from aiforge_core.llm import model_wait
        with model_wait.optional():
            m = client.complete_raw(
                role, msgs, tools=tools, tool_choice="required",
                max_tokens=64, timeout_s=_probe_timeout())
        ok = bool(m.get("tool_calls"))
        _NATIVE_CACHE[model] = ok          # definitive: endpoint responded
        return ok
    except Exception as exc:  # noqa: BLE001
        if _tools_unsupported(exc) and not _rejects_only_tool_choice(exc):
            _NATIVE_CACHE[model] = False   # definitive: endpoint rejects tools
            return False
        # A rejection that names ONLY tool_choice (the probe forces
        # tool_choice="required"; some servers do tools with "auto" but reject
        # a forced mode the runtime uses only for a forced write step) is NOT a tools-capability
        # rejection — the model can do native FC. Stay optimistic, don't cache.
        # Also inconclusive (busy / timeout / reloading).
        log.info("native probe inconclusive (%s) — staying optimistic", exc)
        return True


def _rejects_only_tool_choice(exc: Exception) -> bool:
    """True when the rejection is specifically about the ``tool_choice`` PARAMETER
    (the forced-call mode the probe uses), not about tools support in general —
    so a model that does native FC with ``tool_choice="auto"`` isn't wrongly
    disabled just because it refuses ``"required"``."""
    try:
        from aiforge_core.llm.client._errors import http_err_body
        m = (str(exc) + " " + http_err_body(exc)).lower()
    except Exception:  # noqa: BLE001
        m = str(exc).lower()
    return "tool_choice" in m or "tool choice" in m


def native_tools_enabled(role: str) -> bool:
    """True when the simple loop should use native tool-calling for ``role``.
    ``native``/``text`` force it; ``auto`` (default) probes the model once."""
    s = _protocol_setting()
    if s == "text":
        return False
    # A model that hit a DEFINITIVE tools-rejection on a prior turn is cached
    # False — don't re-wire native (and don't emit the 'native active' banner
    # for a run that will silently run on text).
    if _NATIVE_CACHE.get(_model_for(role)) is False:
        return False
    if s == "native":
        return True
    return _probe_native(role)


# Sentinel: a tool_call whose arguments were ATTEMPTED but are unrecoverable
# (truncated/malformed JSON). Emitting ``ARGS_JSON: {}`` would silently drop the
# model's real args — the exact empty-args failure this feature kills — so we
# signal the caller to redo the turn on the hardened text path instead.
_NATIVE_ARGS_UNRECOVERABLE = "\x00native-args-unrecoverable"


def _resolve_call_args(raw):
    """Resolve a tool call's ``arguments``, DISTINGUISHING a legit empty-args
    call from a malformed one: dict → use it; None/""/"{}" → genuinely empty ({});
    a non-empty string that fails to parse → ATTEMPTED-but-broken (None, don't
    surrender to {})."""
    if isinstance(raw, dict):
        return raw
    if raw is None or (isinstance(raw, str) and raw.strip() in ("", "{}")):
        return {}
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return None
    return None


def _call_of(call) -> "tuple[str, object]":
    """``(name, args)`` of one native tool call, another agent's tool name
    (read_file, write, edit, bash...) already turned into the tool it means
    (``_tools._aliases``), so batching, the step text and every gate see the
    real call. ``args`` is None when they cannot be parsed."""
    fn = (call or {}).get("function") or {}
    name = fn.get("name") or ""
    args = _resolve_call_args(fn.get("arguments"))
    if name and isinstance(args, dict):
        from ._registry import TOOLS
        from ._tools._aliases import resolve
        name, args = resolve(name, args, TOOLS)
    return name, args


def _action_text(name: str, args: dict) -> str:
    return f"ACTION: {name}\nARGS_JSON: {json.dumps(args, ensure_ascii=False)}"


def _synth_step(msg: dict) -> str:
    """Adapt a native assistant message into the text step the loop's ``_parse``
    already understands. A ``tool_calls`` reply → a synthetic ACTION/ARGS_JSON
    line carrying the REAL structured args; a plain reply → its recovered text
    (content, else the reasoning channel, think-stripped). Only the FIRST tool
    call becomes this step; :func:`_queued_steps` hands the loop the rest when
    they are all read-only. Returns the
    ``_NATIVE_ARGS_UNRECOVERABLE`` sentinel when a named call's arguments were
    attempted but can't be parsed (caller falls back to text for that turn)."""
    from aiforge_core.llm.client._text import msg_text, strip_think
    calls = msg.get("tool_calls") or []
    if not calls:
        # Out of tokens mid-reasoning: the reasoning channel is an unfinished
        # thought, not the reply — return nothing so the empty-turn retry runs.
        if (msg.get("_finish_reason") == "length"
                and not strip_think((msg.get("content") or "").strip())):
            return ""
        return msg_text(msg)
    name, args = _call_of(calls[0])
    if not name:
        return msg_text(msg)          # nameless call carries no action → content
    if not isinstance(args, dict):
        return _NATIVE_ARGS_UNRECOVERABLE
    from ._prompt import _COMPLETION_TOOL_NAMES
    if name.lower() in _COMPLETION_TOOL_NAMES:
        # A "done"-style pseudo-call: its answer is read off the step text, so
        # narration appended here would be published — minus its first line.
        return _action_text(name, args)
    return _action_text(name, args) + _narration(msg)


def _narration(msg: dict) -> str:
    """What the model SAID alongside its tool call, as a trailing THOUGHT line.

    The user watched that text stream in, and the step used to drop it — gone
    from the chat the moment the tool started, and never saved. It goes AFTER
    the action so its prose can never be read as the action or its args, and
    a line opening with "WORD:" is indented so it cannot end the thought early
    or pass for a protocol marker."""
    from aiforge_core.llm.client._text import strip_think
    text = strip_think((msg.get("content") or "").strip()).strip()
    # A hybrid model may also WRITE the text protocol in its content: keep the
    # prose, not a second copy of the call.
    text = re.sub(r"^[ \t]*THOUGHT[ \t]*:[ \t]*", "", text, flags=re.I)
    cut = re.search(r"^[ \t]*(ACTION|ARGS_JSON|FINAL|ASK)[ \t]*:", text, re.M)
    text = (text[:cut.start()] if cut else text).strip()
    if not text:
        return ""
    text = re.sub(r"(?m)^(?=[ \t]*[A-Za-z_]+[ \t]*:)", " ", text)
    return f"\nTHOUGHT: {text}"


def _batch_cap() -> int:
    """Most calls one reply may run without asking the model again."""
    try:
        return max(0, int(os.environ.get("AIFORGE_CHAT_BATCH_READS", "8")))
    except (TypeError, ValueError):
        return 8


#: Reads bounded by per-request timeouts of seconds. The turn deadline is only
#: checked between calls, so a read-only tool that waits for minutes by design
#: (a pipeline watch, a crawl, a type check, a document summary that calls a
#: model) never joins a batch.
#: Reads a batch (and an ADK reply, see doer_tools._threaded) may run at the
#: same time. Each is thread-safe: no chdir, and no writes of ours but a TLS
#: pin (net.trust, atomic and locked). File reads of one path take a lock in
#: the doer so they do not overlap a write of that same path.
CONCURRENT_READS = frozenset({
    "jira_read", "jira_search", "jira_transitions", "jira_worklog",
    "jira_remote_links",
    "confluence_read", "confluence_search", "confluence_children",
    "confluence_spaces", "confluence_page_by_title", "confluence_labels",
    "confluence_comments", "confluence_descendants",
    "gitlab_read", "gitlab_search", "gitlab_pipelines", "gitlab_pipeline",
    "sonar_report", "blackduck_report",
    # A `codegraph` subprocess reading the SQLite index; the index is built
    # before the turn (ensure_indexed), never by a query.
    "codegraph_query", "codegraph_callers", "codegraph_callees",
    "codegraph_impact", "codegraph_explore",
    # Egress-gated inside the tool; the batch also checks the gate before
    # starting one early.
    "web_fetch",
    # Local lookups. A grep or a git log on a real repo is not instant, and
    # several of them in one reply should not wait on each other.
    "file_read", "read_files", "read_lines", "list_dir", "find", "grep",
    "git_status", "git_diff", "git_log", "git_blame", "notebook_read",
})
BATCHABLE_READS = CONCURRENT_READS | {
    # These share a connection or a cache, so they join a batch but run one
    # after another on the calling thread.
    "memory_lookup", "search_chat_sessions", "skill_search", "workflow_search",
    "resolve_repo", "list_services", "session_actions",
}
#: Bookkeeping the loop handles itself; safe to run inside a batch of reads.
_BATCHABLE = BATCHABLE_READS | {"plan_progress"}
#: File writes that need no earlier result. A reply made only of these, each to
#: a different path, is one decision: the loop runs them in order without a
#: model call between them (``AIFORGE_CHAT_BATCH_WRITES=0`` turns this off).
ORDERED_FILE_CALLS = frozenset({"file_write", "file_create", "file_patch"})


def _ordered_batch_on() -> bool:
    return os.environ.get("AIFORGE_CHAT_BATCH_WRITES", "1").strip().lower() \
        not in ("0", "false", "no", "off")


def _independent_writes(calls: list) -> "list[str] | None":
    """The action text of each call when the whole reply is writes to distinct
    paths, else None (a read, a command or a repeated path keeps the old rule:
    later writes wait for the model's next turn)."""
    if len(calls) < 2 or not _ordered_batch_on():
        return None
    steps: list[str] = []
    paths: set[str] = set()
    for c in calls:
        name, args = _call_of(c)
        if name not in ORDERED_FILE_CALLS or not isinstance(args, dict):
            return None
        path = str(args.get("path") or args.get("file_path") or "")
        if not path or path in paths:
            return None
        paths.add(path)
        steps.append(_action_text(name, args))
    return steps


#: Programs whose every form only reads. (``sort -o``, ``uniq IN OUT``,
#: ``tree -o`` write files, so they are not here; ``sort``/``uniq`` are only
#: allowed through the stdin-less checks below.)
_RO_PROGRAMS = frozenset({"ls", "cat", "head", "tail", "pwd", "wc", "grep", "rg",
                          "which", "stat", "file", "du", "basename",
                          "dirname", "echo", "date", "whoami", "uname", "env",
                          "printenv", "diff", "cmp"})
_WRITES_A_FILE = ("-o", "--output", "--out")
_RO_GIT = frozenset({"status", "log", "diff", "show", "branch", "rev-parse",
                     "ls-files", "blame", "remote", "describe", "shortlog",
                     "ls-tree", "cat-file", "config"})
_SHELL_META = frozenset(";&|<>`$(){}\n\\")


def _readonly_command(cmd) -> bool:
    """True for a plain read-only command (``ls``, ``git status``, ``grep …``):
    one program, no pipe, redirect or substitution. Such calls in one reply
    do not depend on each other, so they run together like any other read.
    ``find`` qualifies without -exec/-delete/-ok. Anything else is a command the
    model must see the result of before it chooses the next."""
    import shlex
    text = cmd if isinstance(cmd, str) else ""
    if not text.strip() or any(ch in _SHELL_META for ch in text):
        return False
    try:
        argv = shlex.split(text)
    except ValueError:
        return False
    if not argv:
        return False
    prog = argv[0]
    if any(a in _WRITES_A_FILE or a.startswith("--output=") or a.startswith("--out=")
           for a in argv[1:]):
        return False
    if prog == "git":
        rest = [a for a in argv[1:] if not a.startswith("-")]
        if not rest or rest[0] not in _RO_GIT:
            return False
        if rest[0] in ("branch", "remote", "config"):
            return all(a.startswith("-") or a in ("branch", "remote", "config")
                       for a in argv[1:]) and not any(
                a in ("-d", "-D", "-m", "-M", "--set", "--unset", "add", "remove",
                      "rm", "rename", "set-url") for a in argv[1:])
        return True
    if prog == "find":
        return not any(a in ("-exec", "-execdir", "-delete", "-ok", "-okdir",
                             "-fprint", "-fls") for a in argv)
    return prog in _RO_PROGRAMS and prog not in ("env",) or prog == "env" and len(argv) == 1


def _queued_steps(msg: dict) -> "tuple[list[str], int]":
    """``(steps, skipped)`` for the 2nd..Nth tool calls of one reply, so a model
    that asks for five lookups at once gets them without four more round trips.

    Every extra call in :data:`_BATCHABLE` is queued, even when the reply also
    contains a write or a command. Those are held (counted in ``skipped``) so
    the model writes on the next turn, after it has seen the reads. A write's
    arguments were chosen before those reads returned, so running it in the
    same reply would act on a guess. ``skipped`` counts the distinct calls
    that will not run — the loop tells the model. Each queued step still goes
    through every loop gate."""
    calls = msg.get("tool_calls") or []
    if len(calls) < 2:
        return [], 0
    writes = _independent_writes(calls)
    if writes is not None:
        keep = writes[1:max(0, _batch_cap())]
        return keep, len(writes) - 1 - len(keep)
    first = _synth_step({**msg, "content": None})   # the call, not its narration
    broken = 0
    held = 0
    wanted: list[str] = []
    for c in calls[1:]:
        name, args = _call_of(c)
        if not isinstance(args, dict):
            broken += 1
            continue
        step = _action_text(name, args)
        if step == first or step in wanted:
            continue
        if name in _BATCHABLE or (name == "run_command"
                                  and _readonly_command(args.get("cmd"))):
            wanted.append(step)
        else:
            held += 1
    steps = wanted[:max(0, _batch_cap() - 1)]
    return steps, len(wanted) - len(steps) + broken + held


def _native_error_is_permanent(exc, model: str) -> bool:
    """DEFINITIVE: this model can't do native tools — cache + fall back to text
    for this and every future turn. A rejection that names ONLY tool_choice is
    NOT a tools-capability signal (same guard the probe uses)."""
    if _tools_unsupported(exc) and not _rejects_only_tool_choice(exc):
        _NATIVE_CACHE[model] = False
        log.info("native unsupported at runtime → text fallback (%s)", model)
        return True
    return False


def _native_error_transient(exc) -> bool:
    """A clearly TRANSIENT error (5xx/429/timeout/model-reloading) → let the
    loop's retry re-issue native. Anything else (an unclassified 400 — a strict
    server rejecting the 'tools' field with unfamiliar wording) is non-transient
    and falls back to text for THIS turn only."""
    try:
        from aiforge_core.llm.client._errors import is_transient_exc
        return bool(is_transient_exc(exc)[0])
    except Exception:  # noqa: BLE001
        return False


def _log_native_step(calls: list) -> None:
    """Observability: log whether a native step produced a tool_call or plain
    content so a run can be audited ("all calls native")."""
    if calls:
        fn = (calls[0] or {}).get("function") or {}
        log.info("native tool_call: %s (n=%d)", fn.get("name"), len(calls))
    else:
        log.info("native content step (no tool_call)")


def _complete_repaired(client, role, msgs, tools, exc):
    """A strict server rejected the replayed history (HTTP 400). Retry once
    with the tool messages flattened to text, tools still on the request;
    only if that fails too, use the text protocol for this call."""
    log.info("native call rejected (%s) → retrying with flattened history", exc)
    try:
        return client.complete_raw(
            role, flatten_tool_messages(msgs), tools=tools, tool_choice="auto")
    except Exception as exc2:  # noqa: BLE001
        if _native_error_transient(exc2):
            raise
        log.info("flattened retry failed → text this call (%s)", exc2)
        return None


def _thought_out(msg) -> bool:
    """The reply stopped at its length limit with no answer and no tool call:
    all of it was reasoning."""
    if not isinstance(msg, dict) or msg.get("_finish_reason") != "length" \
            or msg.get("tool_calls"):
        return False
    from aiforge_core.llm.client._text import strip_think
    return not strip_think((msg.get("content") or "").strip())


def _window_full(role: str, msg: dict) -> bool:
    """The length stop came from the window (prompt + reply reached it), not
    from a server's output cap. Unknown counts: assume the window."""
    usage = msg.get("_usage") or {}
    used = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    if not used:
        return True
    try:
        from ._context._window import _effective_window
        win = _effective_window(role)
    except Exception:  # noqa: BLE001
        win = 0
    return not win or used >= 0.9 * win


def _after_thought_out(client, role, msgs, send, choice, msg, session_id):
    """A reply that spent its whole length reasoning. A forced final, or a
    server output cap, gets one re-post with reasoning off right away (no
    later step is guaranteed: the deadline stops the turn next). A full
    window marks this role+model to condense earlier, and the empty step
    makes the loop shrink the history and ask again; a forced final stays
    forced for that."""
    full = _window_full(role, msg)
    if full:
        from ._context._window import note_reasoning_room
        note_reasoning_room(role)
    if choice == "none" or not full:
        log.info("reply spent on reasoning (finish=length, window full=%s) → re-post, "
                 "reasoning off", full)
        from aiforge_core.llm import model_outage
        from aiforge_core.llm import reasoning as _reasoning
        try:
            with _reasoning.forced_off():
                again = client.complete_raw(role, msgs, tools=send, tool_choice=choice)
            if not _thought_out(again):
                return again
        except Exception as exc:  # noqa: BLE001 — keep the first reply
            if model_outage._is_cancel(exc) or model_outage.stall_budget_spent(exc):
                raise
            log.debug("reasoning-off re-post failed: %s", exc)
    else:
        log.info("reply spent on reasoning (window full) → condense earlier, ask again")
    if choice == "none":
        _FORCE_FINAL.add(session_id)
    return msg


#: A tool call written into the text of a reply (qwen's own markup), in the
#: shape of a real call at the start of a line: a final answer that quotes
#: ``<tool_call>`` inline is not one.
_TEXT_CALL = re.compile(
    r"^[ \t]*(?:<tool_call>\s*(?:\{|<function=)|<function=[\w.-]+>\s*<parameter=)"
    r".*?(?:</tool_call>|</function>\s*(?!\s*</tool_call>)|\Z)", re.M | re.S)
_PROSE_ONLY = ("[harness — not the user] Tools are off for this reply: a tool call "
               "written as text is not run. Write the final answer now, in plain "
               "prose: what is done, what is not, and what still fails.")
_NO_SUMMARY = ("(no final summary: the last reply was a tool call written as text "
               "while tools were off — the harness notes below say what changed)")


def _prose(msg) -> str:
    from aiforge_core.llm.client._text import strip_think
    return strip_think(str(msg.get("content") or ""))


def _cut_calls(msg) -> str:
    return re.sub(r"\n{3,}", "\n\n", _TEXT_CALL.sub("", _prose(msg))).strip()


def _final_in_prose(client, role, msgs, send, msg):
    """A forced final (tools off) that came back as a tool call written as
    text: click t5's whole answer was ``<tool_call><function=run_command>…``.
    One re-post asking for prose; still a call, the markup is cut out (of
    the re-post first); nothing left, a fixed line, never the reasoning."""
    if not _TEXT_CALL.search(_prose(msg)):
        return msg
    log.info("forced final came back as a text tool call → re-post for prose")
    again = None
    try:
        from aiforge_core.llm import reasoning as _reasoning
        with _reasoning.forced_off():   # the deadline is near: no long think
            again = client.complete_raw(role, msgs + [{"role": "user", "content": _PROSE_ONLY}],
                                        tools=send, tool_choice="none")
        if not _TEXT_CALL.search(_prose(again)) and _prose(again).strip():
            return {**again, "tool_calls": None}
    except Exception as exc:  # noqa: BLE001 — keep the first reply
        from aiforge_core.llm import model_outage
        if model_outage._is_cancel(exc) or model_outage.stall_budget_spent(exc):
            raise
        log.debug("prose re-post failed: %s", exc)
    for m in (again, msg):
        cut = _cut_calls(m) if isinstance(m, dict) else ""
        if cut:
            return {**m, "content": cut, "tool_calls": None, "reasoning_content": None}
    return {**msg, "content": _NO_SUMMARY, "tool_calls": None, "reasoning_content": None}


def make_native_complete_fn(mode: str = "act", builder: str = "",
                            session_id=None):
    """A drop-in ``complete_fn(role, convo) -> str`` that calls the model with
    native tools and returns the adapted text step. The core tool schemas go
    natively; the long tail stays in the system prompt and is still callable
    as a text ACTION, and is added natively when the message names that
    system. A steer can add tools. It does not remove them."""
    from aiforge_core.llm import client
    from ._tools._schemas import NATIVE_TOOL_SCHEMAS

    queued: list[str] = []
    skipped = [0]
    # The last reply came from a plain-text fallback (the tool-enabled call
    # was refused): no tools and no text-protocol instructions, so prose in
    # it is not an answer. See ``last_degraded``.
    degraded = [False]
    gated: list[dict] = []    # integration gate, once per turn
    tools: list[dict] = []    # grows if a later message names another system

    def take_queued() -> "tuple[list[str], int]":
        """The read-only calls the last reply batched after its first one, and
        how many of its other calls will not run."""
        items, n = list(queued), skipped[0]
        queued.clear()
        skipped[0] = 0
        return items, n

    def last_degraded() -> bool:
        return degraded[0]

    def _fn(role: str, convo: list[dict]) -> str:
        take_queued()
        degraded[0] = False
        # Known-incapable model (a prior turn hit a definitive tools-rejection) →
        # text protocol, transparently. This is the ONLY thing that disables
        # native, and it's per-model + self-discovered, never transient.
        model = _model_for(role)
        if _NATIVE_CACHE.get(model) is False:
            _FORCE_WRITE.discard(session_id)     # text protocol: nothing to force
            _FORCE_WRITE_LEFT.pop(session_id, None)
            _FORCE_FINAL.discard(session_id)
            return client.complete(role, convo)
        if not gated:
            try:
                from ._catalog_gate import gate_schemas
                gated[:] = gate_schemas(NATIVE_TOOL_SCHEMAS)
            except Exception as exc:  # noqa: BLE001 — never break a turn
                log.debug("schema gate failed, sending all: %s", exc)
                gated[:] = list(NATIVE_TOOL_SCHEMAS)
        have = {((s.get("function") or {}).get("name")) for s in tools}
        for schema in select_native_tools(
                convo, mode=mode, builder=builder, schemas=gated,
                session_id=session_id):
            name = (schema.get("function") or {}).get("name")
            if name not in have:
                tools.append(schema)
        remember_session_tools(convo, session_id)
        msgs = to_native_messages(convo)
        send, choice = tools, "auto"
        if session_id in _FORCE_FINAL:
            _FORCE_FINAL.discard(session_id)
            _FORCE_WRITE.discard(session_id)
            _FORCE_WRITE_LEFT.pop(session_id, None)
            choice = "none"
            log.info("forced final step: no tool call")
        elif session_id in _FORCE_WRITE:
            only = [t for t in tools if (t.get("function") or {}).get("name") in WRITE_TOOLS]
            if only:
                # The tool list stays the SAME as every other step. The schemas
                # are the head of the prompt, so a narrowed list made the server
                # re-read the whole conversation (20-165 s at 150-450k chars, up
                # to 285 s a run) — and local servers ignored the narrowing
                # anyway (15 of 18 forced calls came back with read_lines /
                # run_command). The edit is enforced where it always was:
                # _force_write_must_edit drops a non-edit and retries once.
                if _narrow_forced_tools():
                    send = only
                choice = "required"
                log.info("forced write step: %d edit tools required (%d left)",
                         len(only), _FORCE_WRITE_LEFT.get(session_id, 1))
        try:
            msg = client.complete_raw(role, msgs, tools=send, tool_choice=choice)
        except Exception as exc:  # noqa: BLE001
            from aiforge_core.llm import model_outage
            if model_outage.stall_budget_spent(exc):
                raise           # the turn waited out its budget: no fallback
            if model_outage.is_context_overflow(exc):
                # The prompt does not fit the window. A repair re-send or the
                # text protocol would send the same (or a bigger) prompt again;
                # the turn loop shrinks the conversation instead.
                raise
            if _native_error_is_permanent(exc, model):
                degraded[0] = True
                return client.complete(role, convo)
            if _native_error_transient(exc):
                if choice == "required":
                    _FORCE_WRITE.add(session_id)    # keep the burst; nothing spent
                elif choice == "none":
                    _FORCE_FINAL.add(session_id)
                raise
            msg = _complete_repaired(client, role, msgs, tools, exc)
            if msg is None:
                degraded[0] = True
                return client.complete(role, convo)
        if _thought_out(msg):
            msg = _after_thought_out(client, role, msgs, send, choice, msg, session_id)
        if choice == "none":
            msg = _final_in_prose(client, role, msgs, send, msg)
        if choice == "required" and session_id is not None:
            # Some servers honour tool_choice loosely: boc4a burned a 3-step
            # force burst on plan_progress with zero file edits. Only a real
            # write spends a burst step; anything else is dropped and re-forced.
            msg = _force_write_must_edit(client, role, msgs, send, msg, session_id)
        _log_native_step(msg.get("tool_calls") or [])
        step = _synth_step(msg)
        if step == _NATIVE_ARGS_UNRECOVERABLE:
            # The model attempted tool args but they were truncated/malformed:
            # the call comes back to it as an error result of that tool (it
            # sends them again), on native tool calling. The text-protocol redo
            # stays behind AIFORGE_NATIVE_BAD_ARGS_TEXT=1.
            if os.environ.get("AIFORGE_NATIVE_BAD_ARGS_TEXT", "0") in ("1", "true"):
                log.info("native args unrecoverable → text fallback for this turn")
                degraded[0] = True
                return client.complete(role, convo)
            fn0 = ((msg.get("tool_calls") or [{}])[0] or {}).get("function") or {}
            raw = str(fn0.get("arguments") or "")
            log.info("native args unrecoverable → invalid_arguments result (%s)", fn0.get("name"))
            return _action_text(fn0.get("name") or "unknown",
                                {"_invalid_args": f"{len(raw)} chars, ends: {raw[-120:]!r}"})
        queued[:], skipped[0] = _queued_steps(msg)
        return step

    _fn.take_queued = take_queued
    _fn.last_degraded = last_degraded
    return _fn
