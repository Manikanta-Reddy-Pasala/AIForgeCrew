"""Ticket progress → comments on the external issue; replies → the ticket.

Driven by the ticket's own state, read on every poll pass — not by hooks in
the runner — so it reflects what actually happened, whichever process did it,
and a held queue (tickets left in ``todo``) says nothing until work really
starts. What was already said is remembered in ``metadata.external.wb``:

* ``started``     — the ticket was seen ``in_progress``
* ``pr``          — the PR/MR URL already announced
* ``asked_hash``  — the clarification questions already posted (+ ``asked_id``
  / ``asked_at``: where the human's answer will appear)
* ``blocked_hash``— the blocked reason already posted
* ``done``        — the ticket was seen ``done`` / ``qa``

A failed post sets nothing, so the next pass tries again.

Clarification replies: while the ticket is ``awaiting_input`` and a question
was posted, the first human comments after it are folded into the ticket
exactly like the UI's answer box (``/api/tickets/{id}/answer``): appended to
the body as ``## Clarification``, marked clarified, back to ``todo``.
"""
from __future__ import annotations

import hashlib
import logging

from aiforge_core.triggers.detect import author_allowed, is_ours
from aiforge_core.triggers.model import MARKER, ExternalComment, now_iso, parse_ts

log = logging.getLogger("aiforge.triggers.writeback")

_HANDLED_CAP = 500


def _store():
    from aiforge_core.tickets import store
    return store


def _h(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def _pr_word(source: str) -> str:
    return "merge request" if source == "gitlab" else "pull request"


def _ext(ticket) -> dict:
    return dict((ticket.metadata or {}).get("external") or {})


def _save(ticket, ext: dict, extra: "dict | None" = None) -> None:
    _store().patch_fields(ticket.id, metadata_patch={"external": ext, **(extra or {})})
    ticket.metadata = {**(ticket.metadata or {}), "external": ext, **(extra or {})}


# ── clarification replies ─────────────────────────────────────────────────
def _replies(comments: list[ExternalComment], wb: dict, handled: set[str],
             bots: set[str], cfg: dict) -> list[ExternalComment]:
    ids = [str(c.id) for c in comments]
    asked_id = str(wb.get("asked_id") or "")
    if asked_id and asked_id in ids:
        after = comments[ids.index(asked_id) + 1:]
    else:
        asked_at = parse_ts(str(wb.get("asked_at") or ""))
        after = [c for c in comments
                 if asked_at is None or (c.created_dt and c.created_dt > asked_at)]
    return [c for c in after if str(c.id) not in handled
            and not is_ours(c, bots) and author_allowed(c, cfg)]


def fold_replies(ticket, comments: list[ExternalComment], bots: set[str],
                 cfg: dict) -> bool:
    """Feed human answers to a posted question back into the ticket. True when
    the ticket was re-queued."""
    md = ticket.metadata or {}
    ext = _ext(ticket)
    wb = dict(ext.get("wb") or {})
    if not md.get("awaiting_input") or not (wb.get("asked_id") or wb.get("asked_at")):
        return False
    handled = list(ext.get("handled_comments") or [])
    found = _replies(comments, wb, set(handled), bots, cfg)
    if not found:
        return False
    store = _store()
    lines = []
    for c in found:
        who = c.author.display or (c.author.ids[0] if c.author.ids else "someone")
        lines.append(f"{who}: {(c.body or '').strip()}")
        handled.append(str(c.id))
    answer = "\n\n".join(lines)
    store.append_body(ticket.id, f"\n\n## Clarification\n{answer}\n")
    store.add_comment(ticket.id, "external", answer, {"external_reply": True})
    store.add_event(ticket.id, "clarify", "clarification_answer", answer,
                    {"source": ext.get("source"), "comment_ids": [c.id for c in found]})
    ext["handled_comments"] = handled[-_HANDLED_CAP:]
    for k in ("asked_id", "asked_at"):
        wb.pop(k, None)
    ext["wb"] = wb
    store.update_status(ticket.id, "todo", role="triggers",
                        metadata_patch={"external": ext, "clarified": True,
                                        "awaiting_input": False})
    log.info("triggers: %s answered on %s — re-queued", ticket.identifier, ext.get("key"))
    return True


# ── status comments ───────────────────────────────────────────────────────
def _post(src, ext: dict, text: str) -> dict:
    try:
        return src.post_comment(ext.get("ref") or {}, f"{MARKER} {text}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _transition(src, cfg: dict, ext: dict, kind: str) -> None:
    tr = cfg.get("transitions") or {}
    name = str(tr.get(kind) or "").strip()
    if not (tr.get("enabled") and name):
        return
    try:
        r = src.transition(ext.get("ref") or {}, name)
    except Exception as exc:  # noqa: BLE001
        r = {"ok": False, "error": str(exc)}
    if not r.get("ok"):
        log.warning("triggers: transition %r on %s failed: %s", name,
                    ext.get("key"), r.get("error"))


def _blocked_reason(md: dict) -> str:
    for k in ("blocked_reason", "error"):
        v = str(md.get(k) or "").strip()
        if v:
            return v[:800]
    return "the run stopped and needs a person to look at it"


def _plan(ticket, src_name: str, wb: dict) -> "list[tuple[str, str, dict]]":
    """``[(kind, text, wb_patch), ...]`` — what to say now, in order."""
    md, status, ident = ticket.metadata or {}, ticket.status, ticket.identifier
    out: list[tuple[str, str, dict]] = []
    if status == "in_progress" and not wb.get("started"):
        out.append(("started", f"Started work on this as {ident}.", {"started": True}))
    pr = str(md.get("pr_url") or md.get("mr_url") or "").strip()
    if pr and wb.get("pr") != pr:
        out.append(("pr", f"Opened a {_pr_word(src_name)}: {pr}", {"pr": pr}))
    if status == "blocked":
        qs = [str(q) for q in (md.get("clarify_questions") or []) if str(q).strip()]
        if md.get("awaiting_input") and qs:
            qh = _h("\n".join(qs))
            if wb.get("asked_hash") != qh:
                text = ("I need a bit more detail before I start:\n"
                        + "\n".join(f"- {q}" for q in qs)
                        + "\n\nReply in a comment here and the work continues.")
                out.append(("asked", text, {"asked_hash": qh, "asked_at": now_iso()}))
        else:
            reason = _blocked_reason(md)
            rh = _h(reason)
            if wb.get("blocked_hash") != rh:
                out.append(("blocked", f"Blocked on {ident}: {reason}",
                            {"blocked_hash": rh}))
    if status in ("done", "qa") and not wb.get("done"):
        tail = f" {_pr_word(src_name).capitalize()}: {pr}" if pr else ""
        out.append(("done", f"Done ({ident}).{tail}", {"done": True}))
    return out


def sync(src, cfg: dict, ticket, bots: set[str],
         comments: "list[ExternalComment] | None" = None) -> list[str]:
    """Bring the issue up to date with the ticket. Returns the kinds posted.

    ``comments`` (already fetched by the caller) saves a round trip for the
    reply check; None fetches them only when a reply is actually awaited."""
    ext = _ext(ticket)
    if not ext:
        return []
    md = ticket.metadata or {}
    wb = dict(ext.get("wb") or {})
    if md.get("awaiting_input") and (wb.get("asked_id") or wb.get("asked_at")):
        if comments is None:
            try:
                comments = src.comments(ext.get("ref") or {})
            except Exception as exc:  # noqa: BLE001
                log.warning("triggers: comments of %s unreadable: %s", ext.get("key"), exc)
                comments = []
        if fold_replies(ticket, comments, bots, cfg):
            return ["answer"]
    if not cfg.get("writeback", True):
        return []
    posted: list[str] = []
    for kind, text, patch in _plan(ticket, src.name, wb):
        r = _post(src, ext, text)
        if not r.get("ok"):
            log.warning("triggers: %s comment on %s failed: %s", kind,
                        ext.get("key"), r.get("error"))
            wb["last_error"] = str(r.get("error") or "post failed")[:300]
            break
        wb.update(patch)
        wb.pop("last_error", None)
        if kind == "asked":
            wb["asked_id"] = str(r.get("id") or "")
        posted.append(kind)
        _transition(src, cfg, ext, {"asked": "blocked"}.get(kind, kind))
    if posted or wb != (ext.get("wb") or {}):
        ext["wb"] = wb
        _save(ticket, ext)
    return posted


def finished(ticket) -> bool:
    """Nothing left to tell the issue: done and said, or cancelled."""
    wb = (_ext(ticket).get("wb") or {})
    return ticket.status == "cancelled" or (
        ticket.status in ("done", "qa") and bool(wb.get("done")))


__all__ = ["fold_replies", "sync", "finished"]
