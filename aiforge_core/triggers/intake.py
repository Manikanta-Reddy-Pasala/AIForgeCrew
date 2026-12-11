"""External issue + triggers → internal ticket. Create once, update after.

The ticket identifier is derived from the issue URL (same rule as the GitHub
label resolver), so the store's unique identifier is the dedupe: a second
poll, a webhook racing a poll, or a restart all land on the same ticket.

Created ticket:
* title / body from the issue, the triggering instruction, recent human
  comments and the attachment list; attachments downloaded (same host only)
  into the ticket's files so the runner hands them to the Doer;
* ``project`` from the source's ``project_map`` — else left empty so the
  runner's own routing (``AIFORGE_PROJECT_ROUTES``) picks the repo;
* ``metadata.external`` = the link back (source, key, url, ref, handled
  comment ids, writeback state); ``metadata.interactive`` lets the clarify gate
  ask about a thin issue (the question is posted on the issue).

Existing ticket: a NEW ``@aiforge`` comment is appended as a follow-up and, if
the ticket had finished or stopped, re-queues it. A label or assignment seen
again changes nothing.
"""
from __future__ import annotations

import logging
from pathlib import Path

from aiforge_core.triggers.model import ExternalIssue, Trigger

log = logging.getLogger("aiforge.triggers.intake")

_PREFIX = {"github": "GH", "gitlab": "GL", "jira": "JI"}
_BODY_CAP = 60_000
_COMMENT_CAP = 2_000
_MAX_COMMENTS = 10
_MAX_ATTACHMENTS = 10
_ATTACH_CAP = 5 * 1024 * 1024
_HANDLED_CAP = 500
# Statuses a follow-up @mention brings back to the queue.
_REQUEUE_FROM = {"done", "blocked", "cancelled", "qa", "qa_failed", "in_review"}


def identifier_for(issue: ExternalIssue) -> str:
    from aiforge_core.runtime.resolver import _identifier_for
    return _identifier_for(issue.url or f"{issue.source}:{issue.key}",
                           _PREFIX.get(issue.source, "EX"))


def _store():
    from aiforge_core.tickets import store
    return store


def _trigger_line(triggers: list[Trigger], cfg: dict) -> str:
    parts = []
    for t in triggers:
        if t.kind == "assign":
            parts.append("assigned to the AIForge bot")
        elif t.kind == "label":
            parts.append(f"label `{cfg.get('label')}`")
        elif t.kind == "mention":
            parts.append(f"{cfg.get('keyword')} by {t.by or 'someone'}")
    return ", ".join(dict.fromkeys(parts))


def _recent_comments(issue: ExternalIssue, bots: set[str]) -> str:
    from aiforge_core.triggers.detect import is_ours
    rows = [c for c in issue.comments if not is_ours(c, bots)][-_MAX_COMMENTS:]
    if not rows:
        return ""
    out = ["## Recent comments on the issue"]
    for c in rows:
        who = c.author.display or (c.author.ids[0] if c.author.ids else "someone")
        out.append(f"**{who}** ({c.created or '?'}):\n{(c.body or '').strip()[:_COMMENT_CAP]}")
    return "\n\n".join(out)


def compose_body(issue: ExternalIssue, triggers: list[Trigger], cfg: dict,
                 bots: set[str]) -> str:
    kind = {"jira": "Jira issue", "gitlab": "GitLab issue",
            "github": "GitHub issue"}.get(issue.source, "issue")
    parts = [(issue.body or "").strip()]
    for t in triggers:
        if t.kind == "mention" and t.instruction:
            parts.append(f"## Instruction (from {t.by or 'a comment'})\n{t.instruction}")
    parts.append(_recent_comments(issue, bots))
    if issue.attachments:
        parts.append("## Attachments on the issue\n" + "\n".join(
            f"- {a.name}" + (f" ({a.url})" if a.url else "") for a in issue.attachments))
    who = issue.author.display or (issue.author.ids[0] if issue.author.ids else "")
    parts.append(f"---\nFrom {kind} {issue.key}: {issue.url}"
                 + (f" (reported by {who})" if who else "")
                 + f". Triggered by {_trigger_line(triggers, cfg)}.")
    body = "\n\n".join(p for p in parts if p)
    return body[:_BODY_CAP]


def _download(src, issue: ExternalIssue, identifier: str) -> list[dict]:
    """Same-host attachments → the ticket's files dir. Best-effort."""
    if not issue.attachments:
        return []
    try:
        from aiforge_core.api._shared import _ticket_files_base
        target = Path(_ticket_files_base()) / identifier
        target.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("triggers: attachment dir unavailable: %s", exc)
        return []
    out: list[dict] = []
    for att in issue.attachments[:_MAX_ATTACHMENTS]:
        name = Path(att.name or "attachment.bin").name or "attachment.bin"
        try:
            r = src.download(att, _ATTACH_CAP)
        except Exception as exc:  # noqa: BLE001
            r = {"ok": False, "error": str(exc)}
        if not r.get("ok") or not isinstance(r.get("bytes"), (bytes, bytearray)):
            log.info("triggers: attachment %s of %s not fetched: %s",
                     name, issue.key, r.get("error"))
            continue
        dest = target / name
        try:
            dest.write_bytes(r["bytes"])
        except OSError as exc:
            log.warning("triggers: attachment write failed %s: %s", dest, exc)
            continue
        out.append({"name": name, "size": len(r["bytes"]),
                    "path": f".aiforge/ticket-files/{identifier}/{name}",
                    "abs_path": str(dest)})
    return out


def _project_for(issue: ExternalIssue, cfg: dict) -> "str | None":
    pm = cfg.get("project_map") or {}
    for k, v in pm.items():
        if k.lower() == issue.project.lower():
            return v
    return None


def create(src, cfg: dict, issue: ExternalIssue, triggers: list[Trigger],
           bots: set[str]) -> dict:
    store = _store()
    ident = identifier_for(issue)
    files = _download(src, issue, ident) if cfg.get("download_attachments") else []
    handled = [t.comment_id for t in triggers if t.comment_id]
    md = {
        "source": f"{issue.source}_issue",
        "issue_url": issue.url,
        "submitter": issue.author.display,
        "interactive": bool(cfg.get("clarify", True)),
        "external": {
            **_link_fields(issue),
            "triggers": [t.kind for t in triggers],
            "handled_comments": handled, "wb": {},
        },
    }
    if issue.source == "github":
        md["issue_number"] = issue.ref.get("number")
    if files:
        md["attached_files"] = files
    try:
        t = store.create(title=(issue.title or issue.key)[:300],
                         body=compose_body(issue, triggers, cfg, bots),
                         project=_project_for(issue, cfg),
                         labels=["external", issue.source],
                         metadata=md, identifier=ident)
    except Exception as exc:  # noqa: BLE001 — a racing webhook created it first
        existing = store.get(ident)
        if existing is None:
            raise
        log.info("triggers: %s already created (%s)", ident, exc)
        return {"action": "exists", "identifier": ident}
    store.add_event(t.id, "triggers", "external_trigger",
                    f"Created from {issue.key} ({_trigger_line(triggers, cfg)})",
                    {"key": issue.key, "url": issue.url,
                     "triggers": [t_.kind for t_ in triggers]})
    log.info("triggers: created %s from %s (%s)", ident, issue.key,
             ",".join(t_.kind for t_ in triggers))
    return {"action": "created", "identifier": ident}


def _link_fields(issue: ExternalIssue) -> dict:
    return {"source": issue.source, "key": issue.key, "url": issue.url,
            "project": issue.project, "ref": issue.ref}


def _pr_follow_up(ticket, fresh: list[Trigger]) -> dict:
    """When the ticket's PR is still open and babysat, the requeued run must
    build on the PR branch (``babysit_fix``), not reset the ticket branch to
    base and force-push over the PR's commits. Empty patch otherwise."""
    try:
        from aiforge_core.runtime import pr_babysit
    except Exception:  # noqa: BLE001
        return {}
    brief = "\n\n".join(
        f"Follow-up from {t.by or 'a comment'} on the linked issue:\n"
        f"{t.instruction or '(mentioned without an instruction)'}" for t in fresh)
    try:
        return pr_babysit.follow_up_patch(ticket, brief) or {}
    except Exception as exc:  # noqa: BLE001 — fall back to a plain requeue
        log.warning("triggers: PR follow-up patch failed for %s: %s",
                    ticket.identifier, exc)
        return {}


def _babysit_lock(ticket_id):
    """The PR babysitter's per-ticket lock (a no-op when it is unavailable),
    so a requeue and a running babysit pass never overwrite each other."""
    try:
        from aiforge_core.runtime.pr_babysit import ticket_lock
        return ticket_lock(ticket_id)
    except Exception:  # noqa: BLE001
        import contextlib
        return contextlib.nullcontext()


def follow_up(ticket, triggers: list[Trigger],
              issue: "ExternalIssue | None" = None) -> dict:
    """New @mentions on an issue that already has a ticket. ``issue`` fills in
    the link back when the ticket has none yet (made by the label resolver)."""
    store = _store()
    ext = dict((ticket.metadata or {}).get("external") or {})
    linked_now = issue is not None and not ext.get("ref")
    if linked_now:
        ext.update(_link_fields(issue))
        ext.setdefault("wb", {})
    handled = list(ext.get("handled_comments") or [])
    fresh = [t for t in triggers if t.kind == "mention" and t.comment_id
             and t.comment_id not in handled]
    if not fresh:
        if linked_now:
            store.patch_fields(ticket.id, metadata_patch={"external": ext})
            return {"action": "linked", "identifier": ticket.identifier}
        return {"action": "noop", "identifier": ticket.identifier}
    for t in fresh:
        text = t.instruction or "(mentioned without an instruction)"
        store.append_body(ticket.id, f"\n\n## Follow-up from {t.by or 'a comment'}\n{text}\n")
        store.add_comment(ticket.id, "external", text,
                          {"external_comment_id": t.comment_id, "by": t.by})
        handled.append(t.comment_id)
    ext["handled_comments"] = handled[-_HANDLED_CAP:]
    requeue = ticket.status in _REQUEUE_FROM
    if requeue:
        wb = dict(ext.get("wb") or {})
        for k in ("started", "done", "blocked_hash", "asked_hash", "asked_id",
                  "asked_at"):
            wb.pop(k, None)
        ext["wb"] = wb
        patch = {"external": ext, "awaiting_input": False}
        with _babysit_lock(ticket.id):
            # re-read: a babysit pass may have saved since ``ticket`` was read
            cur = store.get(ticket.id) or ticket
            patch.update(_pr_follow_up(cur, fresh))
            store.update_status(ticket.id, "todo", role="triggers",
                                metadata_patch=patch)
    else:
        store.patch_fields(ticket.id, metadata_patch={"external": ext})
    return {"action": "requeued" if requeue else "updated",
            "identifier": ticket.identifier}


__all__ = ["identifier_for", "compose_body", "create", "follow_up"]
