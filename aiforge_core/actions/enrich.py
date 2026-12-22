"""AI enrichment for Actions items: summary, what is asked of the user,
priority, decision + options, suggested actions, a draft reply, related items.

* :func:`enrich_item` — one item, synchronously (the ``/enrich`` endpoint).
* :func:`enrich_pending` — the background pass after each scan: open items
  that wait on the user / are important / are assigned, whose content changed
  since the last enrichment. Bounded (``AIFORGE_ACTIONS_ENRICH_MAX``, default
  20), one at a time; a failure is stored on the item (``ai_error``), never
  raised.
* :func:`kick` — start :func:`enrich_pending` on a background thread unless
  one is already running (the scanner calls it; it never blocks the scan).
* :func:`draft` — a reply text in a tone (``default`` / ``shorter`` /
  ``formal``) for the ``/draft`` endpoint.

The model is the one configured for role ``summarizer`` (falls back to the
``chat`` / ``doer`` row; ``AIFORGE_ACTIONS_ENRICH_ROLE`` picks another) via
:func:`aiforge_core.llm.client.complete` — same routing, failover and outage
wait as every other call. Tests set :data:`llm_fn` instead.

The model's JSON is never trusted as-is: every field is clamped to the
contract shape in :func:`clamp`, and ``context`` is built HERE from Jira keys
and URLs found in the item text (matched against stored items) — the model
cannot add a link.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime

from aiforge_core.actions import settings, store

log = logging.getLogger("aiforge.actions.enrich")

# Test seam: ``fn(messages, *, max_tokens, timeout_s) -> str``.
llm_fn = None

PRIORITIES = ("high", "medium", "low")
ACTION_KINDS = ("reply", "open", "create_task", "approve", "assign", "snooze", "done")
TONES = ("default", "shorter", "formal")
_ROLE_CANDIDATES = ("summarizer", "chat", "doer")
_BG_LOCK = threading.Lock()
_TIMEOUT_S = 120
_PROMPT_CAP = 14000
_THREAD_MSGS = 12
_MSG_TEXT = 2000
_EMAIL_PROMPT = 3           # raise to have open emails read again
_NULLS = ("", "null", "none", "n/a", "na", "-", "nil", "unknown", "no")

_JIRA_KEY = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d{1,7})\b")
_URL = re.compile(r"https?://[^\s<>\"'\])}]+")


# ── model ────────────────────────────────────────────────────────────────
def _role_row(role: str) -> dict:
    try:
        from aiforge_core.config import agent_config
        row = agent_config.load_all().get(role)
    except Exception:  # noqa: BLE001
        return {}
    return row if isinstance(row, dict) else {}


def model_role() -> "str | None":
    """The role enrichment calls, or None when no model is configured."""
    env = (os.environ.get("AIFORGE_ACTIONS_ENRICH_ROLE") or "").strip()
    if env:
        return env
    for r in _ROLE_CANDIDATES:
        row = _role_row(r)
        if row.get("provider") and (row.get("model") or row.get("base_url")):
            return r
        if os.environ.get(f"AIFORGE_{r.upper()}_BASE_URL"):
            return r
    if os.environ.get("AIFORGE_OPENAI_COMPAT_BASE_URL"):
        return "summarizer"
    return None


def model_configured() -> bool:
    return llm_fn is not None or model_role() is not None


def enabled() -> bool:
    """Background enrichment on: setting ``ai_enrich`` and a model."""
    try:
        on = bool(settings.get().get("ai_enrich", True))
    except Exception:  # noqa: BLE001
        on = True
    return on and model_configured()


def _call(messages: list[dict], *, max_tokens: int, timeout_s: int = _TIMEOUT_S,
          temperature: float = 0.2) -> str:
    if llm_fn is not None:
        return str(llm_fn(messages, max_tokens=max_tokens, timeout_s=timeout_s) or "")
    role = model_role()
    if not role:
        raise RuntimeError("no AI model configured (Settings → Models)")
    from aiforge_core.llm import client
    return str(client.complete(role, messages, temperature=temperature,
                               max_tokens=max_tokens, timeout_s=timeout_s) or "")


# ── input ────────────────────────────────────────────────────────────────
def content_hash(item: dict) -> str:
    """What the enrichment depends on; unchanged hash = no new model call."""
    d = item.get("detail") or {}
    basis = {k: item.get(k) for k in ("source", "kind", "title", "snippet",
                                      "container", "needs_reply", "occurred_at")}
    basis["detail"] = {k: d.get(k) for k in sorted(d) if k not in ("replied",)}
    if item.get("source") == "email":
        basis["prompt"] = _EMAIL_PROMPT
    raw = json.dumps(basis, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


def _when(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _identity(source: str) -> dict:
    try:
        return store.source_meta(source).get("identity") or {}
    except Exception:  # noqa: BLE001
        return {}


def _thread_lines(detail: dict) -> list[str]:
    th = detail.get("thread") if isinstance(detail.get("thread"), list) else []
    out = []
    for m in th[-_THREAD_MSGS:]:
        if not isinstance(m, dict):
            continue
        who = m.get("who") or m.get("from") or m.get("author") or "?"
        if m.get("mine"):
            who = f"{who} (the user)"
        tag = "  <-- the message to act on" if m.get("target") else ""
        text = re.sub(r"\s+", " ", str(m.get("text") or "")).strip()[:_MSG_TEXT]
        out.append(f"[{_when(m.get('at'))}] {who}: {text}{tag}")
    return out


def _change_lines(detail: dict) -> list[str]:
    ch = detail.get("changes") if isinstance(detail.get("changes"), list) else []
    out = []
    for c in ch[:30]:
        if isinstance(c, (list, tuple)) and len(c) >= 2:
            out.append(f"{c[0]}: {str(c[1])[:300]}")
        elif isinstance(c, str):
            out.append(c[:300])
    return out


def item_text(item: dict) -> str:
    """The item as plain text for a prompt."""
    d = item.get("detail") or {}
    author = (item.get("author") or {}).get("name") or ""
    lines = [f"Source: {item.get('source')}  Kind: {item.get('kind')}  "
             f"Section: {item.get('section') or ''}",
             f"Title: {item.get('title') or ''}"]
    if item.get("container"):
        lines.append(f"In: {item['container']}")
    if author:
        lines.append(f"From: {author}")
    if item.get("occurred_at"):
        lines.append(f"When: {_when(item['occurred_at'])}")
    lines.append(f"Waiting on the user for a reply: {'yes' if item.get('needs_reply') else 'no'}")
    if d.get("mentioned"):
        lines.append("The user is tagged (@) in it: yes")
    for k in ("where", "status", "status_from", "status_to", "relation",
              "priority", "due", "type", "reason", "version_from", "version_to"):
        v = d.get(k)
        if v not in (None, "", []):
            lines.append(f"{k}: {v}")
    if item.get("snippet"):
        lines.append(f"Snippet: {item['snippet']}")
    th = _thread_lines(d)
    if th:
        lines.append("Thread (oldest first):")
        lines.extend(th)
    ch = _change_lines(d)
    if ch:
        lines.append("Page changes:")
        lines.extend(ch)
    text = "\n".join(lines)
    return text[:_PROMPT_CAP]


# The one grounding rule every prompt here carries. A live draft promised "I'll
# share the detailed schedule by Thursday EOD" — nothing in the thread said so;
# a reply that commits the user to something they never agreed to is worse
# than no draft. :func:`ground_draft` checks the result as well.
_GROUNDING = (
    "Never add a commitment, promise, deadline, date, day, time, number, amount "
    "or name that is not written in the item (or in the user's own "
    "instructions). Do not promise to send, share, finish or follow up by any "
    "time unless the item or the instructions say exactly that. If something "
    "is unknown, leave it out or say it will be confirmed — never guess it.")

# Setting ``draft_accept_deadlines`` (default on): when the item ASKS for
# something by a deadline it states, the draft may say yes to THAT deadline,
# in the item's own words. Still never a new / different / earlier one — and
# :func:`ground_draft` still strips any date or time the item does not carry.
_ACCEPT_DEADLINES = (
    "Exception: when the item asks the user for something by a deadline that "
    "is written in the item, the reply may agree to do it by THAT deadline, "
    "using the item's own words for it (e.g. \"Yes, I'll have it ready by "
    "Wednesday.\"). Never move, shorten or invent a deadline, and never agree "
    "to one the item does not state.")


_NO_DEADLINES = (
    "Do not agree to ANY deadline, date or time, even one the item asks for: "
    "acknowledge the request and say the timing will be confirmed (unless "
    "the user's own instructions give a time).")


def accept_deadlines() -> bool:
    try:
        from aiforge_core.actions import settings
        return bool(settings.get().get("draft_accept_deadlines", True))
    except Exception:  # noqa: BLE001
        return True


def _grounding() -> str:
    """The grounding rule for a draft: with the deadline exception when the
    user allows it (Scan settings → AI drafts may agree to asked deadlines),
    else an explicit "agree to no deadline"."""
    return _GROUNDING + " " + (_ACCEPT_DEADLINES if accept_deadlines()
                               else _NO_DEADLINES)


def guard_deadlines(text: "str | None", instructions: str,
                    regenerate) -> "str | None":
    """With ``draft_accept_deadlines`` OFF: a date / time in the draft that
    the user's own instructions do not carry (even one the item asks for) →
    regenerate once, then drop those sentences. ON: unchanged."""
    if not text or accept_deadlines():
        return text

    def when_bad(t: str) -> list:
        return [b for b in ungrounded(t, instructions or "")
                if _WHEN_RE.fullmatch(b)]
    bad = when_bad(text)
    if not bad:
        return text
    note = ("STRICT: your draft agreed to " + ", ".join(repr(b) for b in bad[:6])
            + ". " + _NO_DEADLINES)
    again = None
    try:
        again = clean_draft(regenerate(note))
    except Exception as exc:  # noqa: BLE001
        log.info("actions draft: deadline regenerate failed: %s", exc)
    if again and not when_bad(again):
        return again
    keep = [sent for sent in re.split(r"(?<=[.!?])\s+", again or text)
            if not when_bad(sent)]
    out = " ".join(keep).strip()
    return out or None


_SYSTEM = (
    "You help a busy person triage their work inbox (Jira, Confluence, email). "
    "Read ONE item and answer with STRICT JSON only — no prose, no markdown "
    "fence. Use only facts in the item; never invent people, dates, links or "
    "numbers. Keep it short and plain. When the user is tagged, the summary says "
    "who tagged them and what for. For draft_reply: " + _GROUNDING)

_SHAPE = """{
 "summary": "2-4 sentences: what this is and where it stands",
 "ask": "one line: what is expected from the user, or null",
 "note": "one line: what the user should know even if nothing is asked of them (a change, date, decision, outage, risk), or null",
 "reply_expected": true,
 "due": "the deadline in the item's OWN words (e.g. \"before Tuesday sign-off\", \"by Wed\") — do not convert it to a calendar date; null when the item states none",
 "priority": "high|medium|low",
 "why": "one line: impact / why it matters",
 "key_points": ["up to 5 short facts"],
 "decision_needed": "the decision the user must make, or null",
 "options": [{"label": "short", "detail": "one line"}],
 "suggested_actions": [{"label": "short button text", "kind": "reply|open|create_task|approve|assign|snooze|done"}],
 "draft_reply": "a reply the user could send as-is if a reply is expected, else null"
}"""


def build_messages(item: dict, *, identity: "dict | None" = None,
                   today: "str | None" = None) -> list[dict]:
    ident = identity if identity is not None else _identity(item.get("source") or "")
    who = ident.get("display") or ", ".join(ident.get("names") or []) or "the user"
    emails = ", ".join(ident.get("emails") or [])
    today = today or datetime.now().strftime("%A %Y-%m-%d")
    user = (f"Today: {today}\nThe user: {who}" + (f" <{emails}>" if emails else "")
            + "\n\nITEM:\n" + item_text(item)
            + "\n\nReturn this JSON shape (options only when a decision is needed, "
              "at most 4; draft_reply without any sign-off or name):\n" + _SHAPE)
    system = _SYSTEM.replace(_GROUNDING, _grounding())
    return [{"role": "system", "content": system},
            {"role": "user", "content": user}]


# ── output ───────────────────────────────────────────────────────────────
def _strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S | re.I).strip()


def _loads_lenient(raw: str):
    try:
        return json.loads(raw)
    except ValueError:
        pass
    # trailing commas, smart quotes
    fixed = re.sub(r",\s*([}\]])", r"\1", raw).replace("“", '"').replace("”", '"')
    try:
        return json.loads(fixed)
    except ValueError:
        return None


def _close_truncated(raw: str) -> str:
    """Best-effort close of JSON cut off mid-way (output cap)."""
    s = raw.rstrip()
    s = re.sub(r',\s*"[^"]*"?\s*:?\s*$', "", s)   # dangling key
    stack, in_str, esc = [], False, False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
    if in_str:
        s += '"'
    s = re.sub(r",\s*$", "", s)
    return s + "".join(reversed(stack))


def parse(text: str) -> "dict | None":
    """The model's JSON object, tolerating fences, prose around it, trailing
    commas and a cut-off tail. Falls back to ``{"summary": …}`` from a
    readable reply or a ``"summary"`` field. None when nothing usable."""
    t = _strip_think(text)
    if not t:
        return None
    from aiforge_core.llm.structured import extract_json
    raw = extract_json(t)
    if raw:
        v = _loads_lenient(raw)
        if isinstance(v, dict):
            return v
    start = t.find("{")
    if start >= 0:
        v = _loads_lenient(_close_truncated(t[start:]))
        if isinstance(v, dict):
            return v
    m = re.search(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)', t)
    if m:
        try:
            s = json.loads('"' + m.group(1) + '"')
        except ValueError:
            s = m.group(1)
        if s.strip():
            return {"summary": s}
    if "{" not in t and len(t) > 20:
        return {"summary": re.sub(r"\s+", " ", t)}
    return None


def _s(v, cap: int) -> "str | None":
    if v is None or isinstance(v, (dict, list)):
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    if s.lower() in _NULLS:
        return None
    return s if len(s) <= cap else s[:cap - 1].rstrip() + "…"


def _bool(v, default: bool) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        low = v.strip().lower()
        if low in ("true", "yes", "y", "1"):
            return True
        if low in ("false", "no", "n", "0"):
            return False
    return default


def _priority(v) -> str:
    low = str(v or "").strip().lower()
    if low in PRIORITIES:
        return low
    if low in ("urgent", "critical", "highest", "blocker", "p0", "p1"):
        return "high"
    if low in ("lowest", "minor", "trivial", "p4", "p5"):
        return "low"
    return "medium"


_SIGNOFF = re.compile(
    r"(\n\s*(best|kind|warm)?\s*(regards|thanks|thank you|cheers|sincerely)[,!.]?\s*)"
    r"(\n.*)?$", re.I | re.S)
_PLACEHOLDER = re.compile(r"\[(your|my)\s*name\]|<your name>|\{name\}"
                          r"|\[(?:insert|add|fill in|tbd|your)\b[^\]]*\]", re.I)


def clean_draft(text) -> "str | None":
    """A draft reply without code fences, sign-off block or name placeholder."""
    if text is None or isinstance(text, (dict, list)):
        return None
    t = _strip_think(str(text)).strip()
    t = re.sub(r"^```[a-z]*\s*|\s*```$", "", t).strip()
    if t.lower() in _NULLS:
        return None
    t = "\n".join(ln for ln in t.splitlines() if not _PLACEHOLDER.search(ln)).strip()
    m = _SIGNOFF.search(t)
    if m and len(t) - m.start() < 120:     # only a short trailing sign-off block
        t = t[:m.start()].rstrip()
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t[:3000] or None


def _text_blob(item: dict) -> str:
    d = item.get("detail") or {}
    parts = [str(item.get("title") or ""), str(item.get("snippet") or "")]
    for m in d.get("thread") or []:
        if isinstance(m, dict):
            parts.append(str(m.get("text") or ""))
    for c in d.get("changes") or []:
        parts.append(str(c[1]) if isinstance(c, (list, tuple)) and len(c) > 1 else str(c))
    return "\n".join(parts)


def context_for(item: dict, limit: int = 6) -> list[dict]:
    """Related items from keys / URLs IN the text: a stored item when one
    matches (its title + url), else the URL itself as found. Never invented."""
    blob = _text_blob(item)
    own_key = str((item.get("detail") or {}).get("issue_key") or "")
    own_url = str(item.get("url") or "")
    keys = []
    for k in _JIRA_KEY.findall(blob):
        if k != own_key and k not in keys:
            keys.append(k)
    urls = []
    for u in _URL.findall(blob):
        u = u.rstrip(".,;:!?")
        if u != own_url and u not in urls:
            urls.append(u)
    out: list[dict] = []
    seen: set[str] = set()
    try:
        found = store.related(keys=keys[:10], urls=urls[:10],
                              exclude=str(item.get("id") or ""), limit=limit)
    except Exception:  # noqa: BLE001
        found = []
    for r in found:
        if r["url"] in seen:
            continue
        seen.add(r["url"])
        out.append({"title": _s(r.get("title"), 160) or r["url"], "url": r["url"],
                    "source": r.get("source") or ""})
    for u in urls:
        if len(out) >= limit:
            break
        if u in seen:
            continue
        seen.add(u)
        src = ("confluence" if ("/wiki/" in u or "/display/" in u or "pageId=" in u
                                or "/pages/" in u)
               else "jira" if "/browse/" in u else "link")
        out.append({"title": u, "url": u, "source": src})
    return out[:limit]


def clamp(raw: dict, item: dict) -> dict:
    """The contract shape from whatever the model returned."""
    raw = raw if isinstance(raw, dict) else {}
    summary = _s(raw.get("summary"), 700) or _s(item.get("snippet"), 300) \
        or _s(item.get("title"), 200) or ""
    reply_expected = _bool(raw.get("reply_expected"), bool(item.get("needs_reply")))
    decision = _s(raw.get("decision_needed"), 240)
    kp = raw.get("key_points") if isinstance(raw.get("key_points"), list) else []
    key_points = [x for x in (_s(p, 220) for p in kp) if x][:5]
    options = []
    if decision:
        for o in (raw.get("options") if isinstance(raw.get("options"), list) else [])[:4]:
            if isinstance(o, dict):
                lab = _s(o.get("label"), 60)
                if lab:
                    options.append({"label": lab, "detail": _s(o.get("detail"), 240) or ""})
            elif isinstance(o, str) and _s(o, 60):
                options.append({"label": _s(o, 60), "detail": ""})
    acts, kinds = [], set()
    for a in (raw.get("suggested_actions")
              if isinstance(raw.get("suggested_actions"), list) else []):
        if not isinstance(a, dict):
            continue
        kind = str(a.get("kind") or "").strip().lower()
        if kind not in ACTION_KINDS or kind in kinds:
            continue
        kinds.add(kind)
        acts.append({"label": _s(a.get("label"), 40) or kind.replace("_", " ").title(),
                     "kind": kind})
        if len(acts) >= 5:
            break
    if not acts:
        if reply_expected:
            acts.append({"label": "Reply", "kind": "reply"})
        acts += [{"label": "Open", "kind": "open"}, {"label": "Mark done", "kind": "done"}]
    draft = clean_draft(raw.get("draft_reply")) if reply_expected else None
    return {
        "summary": summary,
        "ask": _s(raw.get("ask"), 220),
        "note": _s(raw.get("note"), 220),
        "reply_expected": reply_expected,
        "due": _s(raw.get("due"), 80),
        "priority": _priority(raw.get("priority")),
        "why": _s(raw.get("why"), 240) or "",
        "key_points": key_points,
        "decision_needed": decision,
        "options": options,
        "suggested_actions": acts,
        "draft_reply": draft,
        "context": context_for(item),
        "enriched_at": time.time(),
    }


# ── grounding check (cheap, no model) ────────────────────────────────────
# (no "sat" / "sun": ordinary words far more often than days)
_DAYS = ("monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
         "mon|tue|tues|wed|thu|thur|thurs|fri")
_MONTHS = ("january|february|march|april|may|june|july|august|september|"
           "october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|"
           "oct|nov|dec")
# Date / time phrases a reply could invent. "may" (the verb) and "mar" etc. only
# count next to a day number, so ordinary words do not trip it.
_WHEN_RE = re.compile(
    r"\b(?:"
    rf"(?:{_DAYS})\b"
    r"|today|tonight|tomorrow|yesterday|eod|eow|eom|cob|asap"
    r"|end of (?:the )?(?:day|week|month|quarter|sprint)"
    r"|(?:this|next|coming) (?:week|month|quarter|sprint|weekend)"
    r"|(?:in|within) (?:a|an|one|two|three|a few|\d+) (?:hours?|days?|weeks?|months?)"
    rf"|\d{{1,2}}(?:st|nd|rd|th)? (?:{_MONTHS})\b"
    rf"|(?:{_MONTHS}) \d{{1,2}}(?:st|nd|rd|th)?\b"
    r"|\d{1,2}(?::\d{2})? ?(?:am|pm)\b"
    r"|noon|midnight"
    r")", re.I)
_NUM_RE = re.compile(r"\d+(?:[.,:]\d+)*")
_DAY_ALIASES = {
    "monday": ("monday", "mon"), "tuesday": ("tuesday", "tue", "tues"),
    "wednesday": ("wednesday", "wed"),
    "thursday": ("thursday", "thu", "thur", "thurs"), "friday": ("friday", "fri"),
    "saturday": ("saturday",), "sunday": ("sunday",)}
_DAY_OF = {a: d for d, al in _DAY_ALIASES.items() for a in al}


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "").lower())


def ungrounded(text: str, source: str) -> "list[str]":
    """Date/time phrases and numbers in ``text`` that ``source`` (the item +
    the user's instructions) does not contain. Empty = nothing invented that
    this cheap check can see."""
    src = _norm(source)
    src_nums = set(_NUM_RE.findall(src))
    bad: list[str] = []
    for m in _WHEN_RE.finditer(text or ""):
        ph = _norm(m.group(0))
        if ph in bad:
            continue
        day = _DAY_OF.get(ph)
        if day is not None:      # "Wed" in the thread grounds "Wednesday" and back
            if not any(re.search(rf"\b{a}\b", src) for a in _DAY_ALIASES[day]):
                bad.append(ph)
        elif ph not in src:
            bad.append(ph)
    for n in _NUM_RE.findall(text or ""):
        if n not in src_nums and n not in bad:
            bad.append(n)
    return bad


def _sentences(text: str) -> "list[str]":
    out: list[str] = []
    for para in re.split(r"(\n+)", text):
        if para.startswith("\n"):
            out.append(para)
            continue
        out.extend(p for p in re.split(r"(?<=[.!?])\s+", para) if p)
    return out


def strip_ungrounded(text: str, source: str) -> "str | None":
    """``text`` without the sentences that carry an ungrounded phrase."""
    keep: list[str] = []
    for sent in _sentences(text):
        if sent.startswith("\n") or not ungrounded(sent, source):
            keep.append(sent)
    t = ""
    for k in keep:
        t += k if (k.startswith("\n") or not t or t.endswith("\n")) else " " + k
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t or None


def _source_text(item: dict, instructions: str = "") -> str:
    return "\n".join([item_text(item), _text_blob(item), instructions or ""])


def ground_draft(text: "str | None", source: str, regenerate) -> "str | None":
    """Check a draft against its source. Invented date/time/number → call
    ``regenerate(stricter_note)`` once; still invented → drop those sentences.
    None when nothing grounded is left."""
    if not text:
        return text
    bad = ungrounded(text, source)
    if not bad:
        return text
    log.info("actions draft: ungrounded %s — regenerating once", bad)
    note = ("STRICT: your previous draft said " + ", ".join(repr(b) for b in bad[:8])
            + ", which is NOT in the item or the user's instructions. Write it "
              "again WITHOUT any date, day, time, deadline, number or promise "
              "that is not written in the item. " + _GROUNDING)
    again = None
    try:
        again = clean_draft(regenerate(note))
    except Exception as exc:  # noqa: BLE001 — fall back to stripping
        log.info("actions draft regenerate failed: %s", exc)
    if again and not ungrounded(again, source):
        return again
    return ((strip_ungrounded(again, source) if again else None)
            or strip_ungrounded(text, source))


# ── run ──────────────────────────────────────────────────────────────────
def enrich(item: dict) -> dict:
    """One model call → the contract dict. Raises when nothing usable came back."""
    out = _call(build_messages(item), max_tokens=1400)
    raw = parse(out)
    if raw is None:
        raise ValueError("the model returned no usable JSON")
    res = clamp(raw, item)
    # The draft is the last thing in the JSON: a small model leaves it out or
    # runs out of room. Mail that waits on the user always gets one.
    if not res.get("draft_reply") and item.get("source") == "email" \
            and (res["reply_expected"] or item.get("needs_reply")):
        try:
            res["draft_reply"] = draft({**item, "ai": res})
        except Exception as exc:  # noqa: BLE001 — the summary is still worth keeping
            log.info("actions enrich: no draft for %s: %s", item.get("id"), exc)
        return res
    if res.get("draft_reply"):
        src = _source_text(item)

        def regen(note: str) -> str:
            return _call(_draft_messages(item, ai=res, note=note),
                         max_tokens=700, temperature=0.2)

        res["draft_reply"] = guard_deadlines(
            ground_draft(res["draft_reply"], src, regen), "", regen)
    return res


def enrich_item(item_id: str, *, force: bool = False) -> "dict | None":
    """Enrich one stored item (skipped when its content is unchanged and it
    already has ``ai``, unless ``force``). Returns the item, None if unknown.
    A failure is stored as ``ai_error`` and the item returned."""
    item = store.get(item_id)
    if item is None:
        return None
    h = content_hash(item)
    meta = store.ai_meta(item_id) or {}
    if not force and item.get("ai") and meta.get("ai_hash") == h:
        return item
    try:
        store.set_ai(item_id, enrich(item), h)
    except Exception as exc:  # noqa: BLE001
        log.info("actions enrich %s failed: %s", item_id, exc)
        store.set_ai_error(item_id, str(exc) or exc.__class__.__name__, h)
    return store.get(item_id)


def max_per_pass() -> int:
    try:
        return max(0, int(os.environ.get("AIFORGE_ACTIONS_ENRICH_MAX", "20")))
    except ValueError:
        return 20


_ERROR_RETRY_S = 3600


def enrich_pending(limit: "int | None" = None) -> dict:
    """The background pass. ``{enriched, failed, skipped}``; never raises."""
    out = {"enriched": 0, "failed": 0, "skipped": 0}
    if not enabled():
        out["off"] = True
        return out
    n = max_per_pass() if limit is None else max(0, int(limit))
    if n <= 0:
        return out
    now = time.time()
    try:
        cands = store.ai_candidates(limit=500)
    except Exception as exc:  # noqa: BLE001
        log.info("actions enrich: candidates failed: %s", exc)
        return out
    done = 0
    for it in cands:
        if done >= n:
            break
        h = content_hash(it)
        if it.get("ai") and it.get("_ai_hash") == h:
            out["skipped"] += 1
            continue
        # The same content failed recently: wait before trying again.
        if (it.get("_ai_error_hash") == h
                and now - float(it.get("_ai_at") or 0) < _ERROR_RETRY_S):
            out["skipped"] += 1
            continue
        done += 1
        try:
            store.set_ai(it["id"], enrich(it), h)
            out["enriched"] += 1
        except Exception as exc:  # noqa: BLE001
            log.info("actions enrich %s failed: %s", it.get("id"), exc)
            out["failed"] += 1
            try:
                store.set_ai_error(it["id"], str(exc) or exc.__class__.__name__, h)
            except Exception:  # noqa: BLE001
                pass
    return out


def kick():
    """Start :func:`enrich_pending` in the background; None when off or one
    is already running. Returns the thread."""
    if not enabled() or _BG_LOCK.locked():
        return None

    def run():
        if not _BG_LOCK.acquire(blocking=False):
            return
        try:
            enrich_pending()
        except Exception as exc:  # noqa: BLE001
            log.info("actions enrich pass failed: %s", exc)
        finally:
            _BG_LOCK.release()

    try:
        from aiforge_core.runtime import background
        return background.spawn(run, name="actions-enrich")
    except Exception:  # noqa: BLE001
        t = threading.Thread(target=run, name="actions-enrich", daemon=True)
        t.start()
        return t


# ── draft ────────────────────────────────────────────────────────────────
_TONE = {
    "default": "Clear, friendly and to the point.",
    "shorter": "Very short: 1-3 sentences.",
    "formal": "Formal and professional.",
}


def _draft_messages(item: dict, *, tone: str = "default", instructions: str = "",
                    ai: "dict | None" = None, note: str = "") -> list[dict]:
    ai = ai if ai is not None else (item.get("ai") or {})
    ident = _identity(item.get("source") or "")
    who = ident.get("display") or "the user"
    parts = [f"Write the reply {who} would send to this item.",
             "ITEM:\n" + item_text(item)]
    if ai.get("ask"):
        parts.append(f"What is asked of {who}: {ai['ask']}")
    if ai.get("summary"):
        parts.append(f"Summary: {ai['summary']}")
    parts.append(f"Tone: {_TONE.get(tone, _TONE['default'])}")
    if (instructions or "").strip():
        parts.append(f"The user's instructions for this reply: {instructions.strip()[:1000]}")
    parts.append("Reply with ONLY the message text: no subject line, no greeting "
                 "placeholder, no sign-off, no name, no quotes around it. "
                 + _grounding())
    if note:
        parts.append(note)
    return [{"role": "system", "content": "You write short work replies. "
             "You only state what the item or the user's instructions support."},
            {"role": "user", "content": "\n\n".join(parts)}]


def draft(item: dict, *, tone: str = "default", instructions: str = "") -> str:
    """A reply the user could send, plain text, no sign-off or name; checked by
    :func:`ground_draft` against the item + instructions."""
    tone = tone if tone in TONES else "default"

    def gen(note: str = "", temperature: float = 0.4) -> str:
        return _call(_draft_messages(item, tone=tone, instructions=instructions,
                                     note=note),
                     max_tokens=700, temperature=temperature)

    text = clean_draft(gen())
    if not text:
        raise ValueError("the model returned an empty draft")
    text = ground_draft(text, _source_text(item, instructions),
                        lambda note: gen(note, 0.2))
    text = guard_deadlines(text, instructions, lambda note: gen(note, 0.2))
    if not text:
        raise ValueError("the draft only contained details that are not in the "
                         "item — add them in the instructions")
    return text


__all__ = ["enrich", "enrich_item", "enrich_pending", "kick", "draft", "parse",
           "clamp", "content_hash", "context_for", "build_messages",
           "clean_draft", "enabled", "model_role", "model_configured",
           "ground_draft", "ungrounded", "strip_ungrounded",
           "ACTION_KINDS", "PRIORITIES", "TONES"]
