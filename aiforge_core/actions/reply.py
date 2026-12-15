"""Send the user's reply to an Actions item back through its source.

* jira — a comment on the issue (``jira_comment`` tool).
* confluence — a reply under the comment (``detail.comment_id``) when there is
  one, else a page comment (``confluence_comment`` tool). The reply-to-comment
  call is a thin helper here over the confluence package's own ``_request``
  (same client, auth, TLS and egress check).
* email — ``email_tool.email_send`` in the thread (``in_reply_to`` /
  ``references`` from ``detail.reply``). If the installed ``email_send``
  does not know those arguments (checked with :mod:`inspect`) it is a plain
  send with ``Re: <subject>``.

Only on the user's explicit confirm (the route refuses otherwise). Jira /
Confluence writes go out inside ``egress.system_write`` — the user reviewed
and confirmed this text, it is not a model-chosen write; the host must still
be a configured, writable integration host. Email goes out inside
``egress.confirmed_email_send``: that one send counts as attended, and only
to the thread's original participants (``detail.reply.to``; without a reply
block, the sender). Any other recipient is refused here, and again by the
egress check itself.

On success the item is marked done and ``detail.replied = {at, url}``.
"""
from __future__ import annotations

import inspect
import logging
import re
import time
import urllib.parse

from aiforge_core.actions import store

log = logging.getLogger("aiforge.actions.reply")

_REASON = "actions inbox reply (user confirmed)"
_MAX_TEXT = 20000


def _native(item: dict) -> str:
    """The ``native_id`` part of ``source:native_id:kind``."""
    iid = str(item.get("id") or "")
    parts = iid.split(":")
    return ":".join(parts[1:-1]) if len(parts) >= 3 else ""


# ── tool seams (tests replace these) ─────────────────────────────────────
def _jira_comment(args: dict) -> dict:
    from aiforge_core.runtime.tools import jira
    return jira.jira_comment(args)


def _confluence_comment(args: dict) -> dict:
    from aiforge_core.runtime.tools import confluence
    return confluence.confluence_comment(args)


def _confluence_reply(page_id: str, parent_id: str, text: str) -> dict:
    """POST a comment whose ancestor is ``parent_id`` (a threaded reply)."""
    from aiforge_core.runtime.tools import confluence
    from aiforge_core.runtime.tools.confluence_format import md_to_storage
    payload = {
        "type": "comment",
        "container": {"id": str(page_id), "type": "page"},
        "ancestors": [{"id": str(parent_id)}],
        "body": {"storage": {"value": md_to_storage(text),
                             "representation": "storage"}},
    }
    r = confluence._request("POST", "/rest/api/content", body=payload)
    if not r.get("ok"):
        return r
    d = r.get("data") if isinstance(r.get("data"), dict) else {}
    return {"ok": True, "id": d.get("id"), "page_id": str(page_id)}


def _email_send_fn():
    from aiforge_core.runtime.tools import email_tool
    return email_tool.email_send


def email_threading(fn) -> "str | None":
    """How ``fn`` takes thread headers: ``"kwargs"`` (named parameters),
    ``"args"`` (keys of its args dict — named in its source), or None."""
    try:
        if "in_reply_to" in inspect.signature(fn).parameters:
            return "kwargs"
    except (TypeError, ValueError):
        pass
    try:
        src = inspect.getsource(fn)
    except (OSError, TypeError):
        src = getattr(fn, "__doc__", "") or ""
    return "args" if "in_reply_to" in src else None


# ── per source ───────────────────────────────────────────────────────────
def _with_focus(url: str, comment_id) -> str:
    if not url or not comment_id:
        return url or ""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}focusedCommentId={urllib.parse.quote(str(comment_id))}"


def _jira(item: dict, text: str) -> dict:
    from aiforge_core.net import egress
    d = item.get("detail") or {}
    key = str(d.get("issue_key") or _native(item).split("#")[0]).strip()
    if not key:
        return {"ok": False, "error": "no Jira issue key on this item"}
    with egress.system_write(_REASON):
        r = _jira_comment({"key": key, "body": text})
    if not r.get("ok"):
        return r
    return {"ok": True, "url": _with_focus(r.get("url") or item.get("url") or "",
                                           r.get("id"))}


def _confluence(item: dict, text: str) -> dict:
    from aiforge_core.net import egress
    d = item.get("detail") or {}
    page_id = str(d.get("page_id") or d.get("content_id") or "").strip()
    if not page_id:
        page_id = _native(item).split("#")[0].strip()
    if not page_id:
        return {"ok": False, "error": "no Confluence page id on this item"}
    parent = ""
    if item.get("kind") in ("page_comment", "mention"):
        parent = str(d.get("comment_id") or "").strip()
    with egress.system_write(_REASON):
        r = (_confluence_reply(page_id, parent, text) if parent
             else _confluence_comment({"id": page_id, "body": text}))
    if not r.get("ok"):
        return r
    base = str(item.get("url") or "").split("?focusedCommentId")[0]
    return {"ok": True, "url": _with_focus(base, r.get("id"))}


def _re(subject: str) -> str:
    s = (subject or "").strip()
    return s if re.match(r"^(re|aw|sv)\s*:", s, re.I) else f"Re: {s}".strip()


def participants(item: dict) -> "list[str]":
    """Who a reply to this email item may go to: the thread's original
    participants as the source recorded them (``detail.reply.to``), else the
    sender. Bare lower-cased addresses."""
    from email.utils import getaddresses
    d = item.get("detail") or {}
    rp = d.get("reply") if isinstance(d.get("reply"), dict) else {}
    raw = rp.get("to") or d.get("reply_to") or d.get("from") \
        or (item.get("author") or {}).get("email")
    if not raw:
        return []
    vals = raw if isinstance(raw, (list, tuple)) else [raw]
    out: list[str] = []
    for _, a in getaddresses([str(v) for v in vals if v]):
        a = a.strip().lower()
        if a and "@" in a and a not in out:
            out.append(a)
    return out


def _email(item: dict, text: str, to_override=None) -> dict:
    d = item.get("detail") or {}
    rp = d.get("reply") if isinstance(d.get("reply"), dict) else {}
    allowed = participants(item)
    if not allowed:
        return {"ok": False, "error": "no address to reply to on this item"}
    to = allowed
    if to_override:
        from email.utils import getaddresses
        vals = to_override if isinstance(to_override, (list, tuple)) else [to_override]
        want = [a.strip().lower() for _, a in getaddresses([str(v) for v in vals if v])
                if a and "@" in a]
        bad = [a for a in want if a not in allowed] or ([] if want else ["(none)"])
        if bad:
            return {"ok": False, "error": "recipient_not_in_thread",
                    "hint": ("a reply from the Actions page can only go to the "
                             f"thread's participants ({', '.join(allowed)}); "
                             f"refused: {', '.join(bad)}")}
        to = want
    subject = _re(rp.get("subject") or item.get("title") or "")
    in_reply_to = rp.get("in_reply_to") or d.get("message_id") or ""
    refs = rp.get("references") or ([in_reply_to] if in_reply_to else [])
    args = {"to": to[0] if len(to) == 1 else list(to), "subject": subject,
            "body": text}
    fn = _email_send_fn()
    how = email_threading(fn) if in_reply_to else None
    from aiforge_core.net import egress
    with egress.confirmed_email_send(_REASON, allowed):
        if how == "kwargs":
            r = fn(args, in_reply_to=in_reply_to, references=refs)
        elif how == "args":
            r = fn({**args, "in_reply_to": in_reply_to, "references": refs})
        else:
            r = fn(args)
    if not isinstance(r, dict):
        r = {"ok": bool(r)}
    if not r.get("ok"):
        return r
    return {"ok": True, "url": item.get("url") or None, "threaded": bool(how)}


_SENDERS = {"jira": _jira, "confluence": _confluence, "email": _email}


def send(item_id: str, text: str, to=None) -> dict:
    """Post ``text`` as the reply. ``{ok, url?, item?}`` or ``{ok: False,
    error, hint?}``; unknown item → ``{"ok": False, "error": "not_found"}``.
    ``to`` (email only, optional) narrows the recipients; every address must
    be one of :func:`participants`, else ``recipient_not_in_thread``."""
    item = store.get(item_id)
    if item is None:
        return {"ok": False, "error": "not_found"}
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "empty reply"}
    if len(text) > _MAX_TEXT:
        return {"ok": False, "error": f"reply too long (max {_MAX_TEXT} chars)"}
    sender = _SENDERS.get(item.get("source") or "")
    if sender is None:
        return {"ok": False, "error": f"cannot reply to source {item.get('source')!r}"}
    if to and item.get("source") != "email":
        return {"ok": False, "error": "'to' applies to email replies only"}
    try:
        r = sender(item, text, to) if to else sender(item, text)
    except Exception as exc:  # noqa: BLE001 — report, never 500
        log.warning("actions reply %s failed: %s", item_id, exc)
        return {"ok": False, "error": str(exc) or exc.__class__.__name__}
    if not r.get("ok"):
        out = {"ok": False, "error": str(r.get("error") or "reply failed")}
        if r.get("hint"):
            out["hint"] = r["hint"]
        return out
    url = r.get("url") or None
    store.patch_detail(item_id, {"replied": {"at": time.time(), "url": url}})
    it = store.set_state(item_id, "done")
    out = {"ok": True, "url": url, "item": it}
    return out


__all__ = ["send", "email_threading", "participants"]
