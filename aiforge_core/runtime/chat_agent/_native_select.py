"""Which tools a native turn sends, read from the user's own words.

Split from ``_native`` so that module stays about the model call. The core
list is short; a family is added when the user's words point at it, when
``tool_help`` asked for it, when a tool of that family already ran, or when
an earlier turn of this session used it (``_sticky_tools``).
"""
from __future__ import annotations

import json
import re

# A user-role message the loop wrote, not the person. The body after the
# header (pytest's docs URL, a path named ticket) must not add tools either.
# A steer merged on with a blank line is the person's words and is kept.
_HARNESS_SEGMENT = re.compile(
    r"^(?:OBSERVATION:|<<AIFORGE_CTX_NOTE>>|\[loop guard|\[(?:[^\]]*not the user|system reminder)"
    r"[^\]]*\]|You (?:narrated|signalled|described) )")
# A steer, or the correction typed when a tool call is rejected. Both are
# the person's words and are merged onto the observation with a blank line.
_USER_SEGMENT = (
    "[NEW MESSAGE FROM THE USER",
    "The user rejected the last action",
)


# Blocks the server appends. They quote the tool catalog, READMEs and
# memory, so "jira" / "https://" in there would add every integration to
# the native list. The person's own words are the part before the marker.
_CUE_TAILS = (
    "\n\n---\n[Interpreted request",
    "\n\n---\n[Deliverable",
    "\n\n---\n[RESUME]",
    "\n\n---\n[Already read",
    "\n\n---\n[HANDOFF",
    "\n\n---\n[GOALS — the harness",      # runtime/chat_goals.TURN_NOTE_MARK
)


def _strip_server_tail(text: str) -> str:
    """The text before the first server-appended block, or the text itself."""
    head = text or ""
    cut = None
    for mark in _CUE_TAILS:
        i = head.find(mark)
        if i >= 0 and (cut is None or i < cut):
            cut = i
    return head if cut is None else head[:cut]


def _cue_body(content: str) -> str:
    """User words for tool selection.

    The interpreted-request, deliverable, and resume boilerplate quote the
    catalog, so they are not cues. A steer or a rejection typed after that
    block is the person's words, and so is the original request a resume
    quotes. Both stay. The quote is stripped the same way, so a restatement
    saved inside it cannot bring the catalog back."""
    text = content or ""
    quoted = ""
    try:
        from aiforge_core.runtime.chat_resume import quoted_request
        quoted = _strip_server_tail(quoted_request(text))
    except Exception:  # noqa: BLE001 — tool choice must not break the turn
        quoted = ""
    head = _strip_server_tail(text)
    tail = text[len(head):]
    parts = [head]
    if quoted and quoted not in head:
        parts.append(quoted)
    for segment in tail.split("\n\n"):
        if segment.lstrip().startswith(_USER_SEGMENT):
            parts.append(segment)
    return "\n\n".join(p for p in parts if p and p.strip())


def _convo_text(convo) -> str:
    """The user's own words, including a mid-run steer.

    Tool results, loop-guard notes, and automated checks are stored as user
    messages. A URL or the word ticket inside one of those must not add web
    or Jira tools. Once a harness header starts, the rest of that message is
    its body, until a steer or a rejection correction. The system prompt
    names every integration; it is not the user asking for those tools, and
    neither is a copy of that prompt stored as a user turn."""
    parts = []
    for message in convo or []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "\n\n".join(
                str(part.get("text") or "") for part in content
                if isinstance(part, dict))
        # (the prompt-block note the harness adds after the words names
        # skills and rules; a steer merged in after it is still the user)
        from ._turn._convo import strip_turn_note
        content = _cue_body(strip_turn_note(str(content)))
        if content.lstrip().startswith("You are AIForge"):
            continue
        dropping = False
        for segment in content.split("\n\n"):
            stripped = segment.lstrip()
            if not stripped:
                continue
            if stripped.startswith(_USER_SEGMENT):
                dropping = False
                parts.append(segment)
                continue
            if dropping or _HARNESS_SEGMENT.match(stripped):
                dropping = True
                continue
            parts.append(segment)
    return "\n".join(parts)


_SCRIPTED: dict = {}          # folder -> (checked at, has one)
_SCRIPTED_TTL_S = 60.0


def has_scripted_workflow(session_id) -> bool:
    """A saved workflow with a script exists for this chat's folder (or
    globally): only then is ``workflow_run`` worth a place on the native list.
    Never raises."""
    import time
    try:
        from aiforge_core.runtime import cleanup_inventory, workflows
        cwd = cleanup_inventory.session_cwd(session_id) if session_id is not None else ""
        key = (cwd, str(workflows._global_dir()))
        hit = _SCRIPTED.get(key)
        now = time.monotonic()
        if hit and now - hit[0] < _SCRIPTED_TTL_S:
            return hit[1]
        found = any(workflows.scripts_for(getattr(w, "source", "") or "")
                    for w in workflows.load(cwd or None))
        _SCRIPTED[key] = (now, found)
        return found
    except Exception:  # noqa: BLE001
        return False


def select_native_tools(convo, *, mode: str = "act", builder: str = "",
                        schemas: list | None = None,
                        session_id=None) -> list:
    """The native schemas this turn actually sends.

    The banner and the model call both use this, so the "(N tools)" line is
    the list on the wire. Family tools are added from the user's words, not
    from the system prompt (that prompt names every integration and used to
    make the count the whole gated catalog, about 63). ``tool_help`` extras
    and families this session used before stay on the list."""
    from ._tools._schemas import NATIVE_TOOL_SCHEMAS, filter_native
    if schemas is None:
        try:
            from ._catalog_gate import gate_schemas
            schemas = gate_schemas(NATIVE_TOOL_SCHEMAS)
        except Exception:  # noqa: BLE001 — never break a turn
            schemas = list(NATIVE_TOOL_SCHEMAS)
    extra = helped_names(convo) | used_families(convo)
    try:
        from . import _sticky_tools
        extra |= _sticky_tools.kept(session_id)
    except Exception:  # noqa: BLE001
        pass
    if has_scripted_workflow(session_id):
        extra = set(extra) | {"workflow_run"}
    from aiforge_core.agent_defs import policy as _agent_policy
    extra = set(extra) | _agent_policy.allowed_extras()
    return _agent_policy.native_filter(filter_native(
        list(schemas), mode=mode or "act", text=_convo_text(convo),
        builder=builder or "", extra=extra))


def remember_session_tools(convo, session_id) -> None:
    """Keep the families this turn enabled for the session's later turns.
    Never raises."""
    if session_id is None:
        return
    try:
        from . import _sticky_tools
        from ._tools._families import named_families
        names = (named_families(_convo_text(convo)) | helped_names(convo)
                 | used_families(convo))
        _sticky_tools.keep(session_id, sorted(names))
    except Exception:  # noqa: BLE001
        pass


_ACTION_NAME = re.compile(r"ACTION:\s*([A-Za-z0-9_]+)")
_HELP_NAME = re.compile(
    r'ACTION:\s*tool_help\s*\nARGS_JSON:\s*(\{.*?\})', re.S)


def helped_names(convo) -> set[str]:
    """Tool or family names ``tool_help`` added earlier in this turn."""
    found: set[str] = set()
    for message in convo or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content") or ""
        if not isinstance(content, str):
            continue
        for match in _HELP_NAME.finditer(content):
            try:
                name = str(json.loads(match.group(1)).get("name") or "").strip()
            except (ValueError, TypeError):
                name = ""
            if name:
                found.add(name)
    return found


def used_families(convo) -> set[str]:
    """Families of the tools already called in this conversation."""
    from ._tools._families import family_of
    found: set[str] = set()
    for message in convo or []:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        for match in _ACTION_NAME.finditer(content):
            fam = family_of(match.group(1))
            if fam:
                found.add(fam)
        # a call on a notebook (file_read x.ipynb): its cell tools come along
        if _ACTION_NAME.search(content) and ".ipynb" in content.lower():
            found.add("notebook")
    return found
