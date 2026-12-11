"""Which triggers does an issue carry right now?

Pure functions — no I/O — so every rule is unit-testable on its own:

* ``assign``  — the bot identity is among the issue's assignees;
* ``label``   — the configured label is on it (case-insensitive);
* ``mention`` — a comment by someone OTHER than the bot, created at/after the
  source's baseline, not already handled, says ``@aiforge <instruction>``.

Loop prevention lives here: the bot's own comments never trigger anything,
and neither does a comment carrying the AIForge marker (a bot whose identity
could not be resolved still never answers itself).
"""
from __future__ import annotations

import re
from datetime import datetime

from aiforge_core.triggers.model import (
    MARKER, ExternalComment, ExternalIssue, Trigger,
)


def bot_ids(cfg: dict, resolved: "list[str] | tuple[str, ...]" = ()) -> set[str]:
    """Every identifier that means "the bot", lower-cased."""
    ids = {str(x).strip().lower() for x in resolved if str(x or "").strip()}
    if cfg.get("bot_user"):
        ids.add(cfg["bot_user"].strip().lower())
    return ids


def is_ours(comment: ExternalComment, bots: set[str]) -> bool:
    # Jira wiki needs the marker's "[" escaped ("\\[AIForge]"), so strip that.
    head = (comment.body or "").lstrip().lstrip("\\")
    return comment.author.matches(bots) or head.startswith(MARKER)


def _mention_re(keyword: str) -> "re.Pattern[str] | None":
    kw = (keyword or "").strip()
    if not kw:
        return None
    # Not inside a word or an e-mail address (``x@aiforge.io``), and not a
    # longer handle (``@aiforgebot``).
    return re.compile(rf"(?<![\w@.]){re.escape(kw)}(?![\w-])", re.IGNORECASE)


def mention_instruction(body: str, keyword: str) -> "str | None":
    """The instruction after the keyword, or None when not mentioned. A bare
    mention gives "" (still a trigger: "please take this")."""
    rx = _mention_re(keyword)
    if rx is None or not body:
        return None
    m = rx.search(body)
    if not m:
        return None
    rest = body[m.end():].strip().lstrip(":,-").strip()
    # The instruction is the mention's own text; quoted lines from an earlier
    # comment (email-style "> ...") are not part of it.
    lines = [ln for ln in rest.splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def author_allowed(c: ExternalComment, cfg: dict) -> bool:
    """May this comment's author start or steer work?

    ``allowed_authors`` (when set) is the whole answer. Otherwise a tracker
    that can say who may write (GitHub repo permission, GitLab project access
    level) must say yes — on a public repo or project a drive-by commenter,
    or an org member with read access only, cannot put the agent to work."""
    allowed = {str(a).strip().lower() for a in (cfg.get("allowed_authors") or [])
               if str(a).strip()}
    if allowed:
        return c.author.matches(allowed)
    return c.is_trusted() is not False


def _after(c: ExternalComment, baseline: "datetime | None") -> bool:
    if baseline is None:
        return True
    dt = c.created_dt
    return dt is None or dt >= baseline


def detect(issue: ExternalIssue, cfg: dict, bots: set[str], *,
           baseline: "datetime | None" = None,
           handled: "set[str] | None" = None) -> list[Trigger]:
    out: list[Trigger] = []
    handled = handled or set()
    if bots and any(a.matches(bots) for a in issue.assignees):
        out.append(Trigger(kind="assign"))
    label = (cfg.get("label") or "").strip().lower()
    if label and any(str(lb).strip().lower() == label for lb in issue.labels):
        out.append(Trigger(kind="label"))
    for c in issue.comments:
        if str(c.id) in handled or is_ours(c, bots) or not _after(c, baseline):
            continue
        instr = mention_instruction(c.body, cfg.get("keyword") or "")
        # The author check last: it may ask the tracker, so only for a
        # comment that would otherwise start work.
        if instr is None or not author_allowed(c, cfg):
            continue
        out.append(Trigger(kind="mention", by=c.author.display or
                           (c.author.ids[0] if c.author.ids else ""),
                           instruction=instr, comment_id=str(c.id)))
    return out


__all__ = ["bot_ids", "is_ours", "author_allowed", "mention_instruction", "detect"]
