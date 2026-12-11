"""Tracker-neutral shapes: an external issue, its comments, a detected trigger.

Every source adapter turns its own JSON into these, so detection, intake and
writeback are written once and never branch on the tracker."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

SOURCES = ("jira", "gitlab", "github")

# Every comment AIForge posts starts with this. Loop prevention keys on the
# author first (the bot identity); the marker is the second line of defence
# for an install whose bot identity could not be resolved.
MARKER = "[AIForge]"


@dataclass
class ExternalUser:
    """Whoever wrote / is assigned. ``ids`` = every identifier the tracker
    gave for them (username, account id, key, e-mail, display name)."""
    ids: tuple[str, ...] = ()
    display: str = ""

    def matches(self, wanted: "set[str]") -> bool:
        return bool(wanted) and any(i.lower() in wanted for i in self.ids if i)


@dataclass
class ExternalComment:
    id: str
    author: ExternalUser
    body: str
    created: str = ""          # ISO-8601 as the tracker sent it
    # May the author write to the project? None = the tracker does not say
    # (Jira). GitHub and GitLab set ``trust_check`` instead: it asks the
    # tracker (repo permission / project access level) only when a comment
    # could actually start work, and the answer is kept in ``trusted``.
    trusted: "bool | None" = None
    trust_check: "Callable[[], bool] | None" = field(
        default=None, repr=False, compare=False)

    def is_trusted(self) -> "bool | None":
        if self.trusted is None and self.trust_check is not None:
            try:
                self.trusted = bool(self.trust_check())
            except Exception:  # noqa: BLE001 — a failed lookup is untrusted
                self.trusted = False
        return self.trusted

    @property
    def created_dt(self) -> "datetime | None":
        return parse_ts(self.created)


@dataclass
class ExternalAttachment:
    name: str
    url: str
    size: int = 0


@dataclass
class ExternalIssue:
    source: str                # jira | gitlab | github
    key: str                   # ENG-12 | group/proj#4 | owner/repo#7
    project: str               # ENG | group/proj | owner/repo — the allowlist unit
    ref: dict                  # what the adapter needs to address it again
    url: str
    title: str
    body: str = ""
    labels: list[str] = field(default_factory=list)
    assignees: list[ExternalUser] = field(default_factory=list)
    author: ExternalUser = field(default_factory=ExternalUser)
    comments: list[ExternalComment] = field(default_factory=list)
    attachments: list[ExternalAttachment] = field(default_factory=list)
    updated: str = ""
    state: str = "open"


@dataclass
class Trigger:
    kind: str                  # assign | label | mention
    by: str = ""               # who (display) — for the ticket body
    instruction: str = ""      # mention: the text after the keyword
    comment_id: str = ""       # mention: the comment it came from


def parse_ts(raw: str) -> "datetime | None":
    """Tracker timestamps (``2026-12-11T09:30:00Z``,
    ``2026-12-11T09:30:00.000+0000``, ``…+05:30``) as aware UTC, or None."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().replace("Z", "+00:00")
    # Jira: +0000 (no colon) — fromisoformat wants +00:00 before 3.11.
    if len(s) > 5 and s[-5] in "+-" and s[-4:].isdigit() and ":" not in s[-5:]:
        s = s[:-2] + ":" + s[-2:]
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = ["SOURCES", "MARKER", "ExternalUser", "ExternalComment",
           "ExternalAttachment", "ExternalIssue", "Trigger", "parse_ts",
           "now_iso"]
