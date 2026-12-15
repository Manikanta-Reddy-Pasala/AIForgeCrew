"""The one shape every Actions source produces.

A source turns "something in Jira / Confluence / Email that involves the user"
into an :class:`ActionItem`. The id is STABLE across scans
(``"{source}:{native_id}:{kind}"``) because the store keys the user's own
state (seen / done / snoozed) on it: a rescan that re-reads the same comment
must land on the same row, not a new unread one.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

SOURCES = ("jira", "confluence", "email")
KINDS = ("assigned", "status_change", "comment", "mention", "new_page",
         "updated_page", "page_comment", "needs_reply", "important")
STATES = ("new", "seen", "done", "snoozed")

# The tab sub-sections the UI shows. A source picks one per item; the list
# endpoint filters on it verbatim, so keep the labels in one place.
SECTIONS = {
    "jira": ("Assigned to you", "Status changes", "New comments"),
    "confluence": ("New pages", "Updated pages", "Comments on your pages"),
    "email": ("Needs reply", "Important updates"),
}
# "Waiting on you" splits by WHY it waits.
WAITING_SECTIONS = ("Mentions", "Direct to you")


def item_id(source: str, native_id: str, kind: str) -> str:
    return f"{source}:{native_id}:{kind}"


def initials(name: str) -> str:
    """"Priya Raman" → "PR", "mani.k" → "MK", "" → "?"."""
    parts = [p for p in str(name or "").replace(".", " ").replace("_", " ").split() if p]
    if not parts:
        return "?"
    return "".join(p[0] for p in parts[:2]).upper()


def person(name: str) -> dict:
    name = str(name or "").strip()
    return {"name": name, "initials": initials(name)}


@dataclass
class ActionItem:
    id: str
    source: str
    kind: str
    title: str
    section: str = ""
    url: str = ""
    author: dict = field(default_factory=lambda: person(""))
    container: str = ""                 # project / space / mail folder
    occurred_at: float = 0.0            # epoch seconds of the event itself
    needs_reply: bool = False
    waiting_since: "float | None" = None
    snippet: str = ""
    # thread, changes, version_from/to, diff_url, status_from/to, related,
    # where, relation … free-form, documented per source in README.md.
    detail: dict = field(default_factory=dict)
    ai_summary: "str | None" = None
    # User state — owned by the store, a source never sets it.
    state: str = "new"
    snoozed_until: "float | None" = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ActionItem":
        known = {f for f in cls.__dataclass_fields__}  # noqa: C416
        return cls(**{k: v for k, v in d.items() if k in known})


def waiting_section(item: "ActionItem | dict") -> str:
    """Which "Waiting on you" sub-section an item that needs a reply goes in:
    a mention (kind ``mention`` or ``detail.mentioned``) is "Mentions",
    anything else addressed to the user is "Direct to you"."""
    if isinstance(item, ActionItem):
        kind, detail = item.kind, item.detail
    else:
        kind, detail = item.get("kind"), item.get("detail")
    mentioned = isinstance(detail, dict) and bool(detail.get("mentioned"))
    return "Mentions" if kind == "mention" or mentioned else "Direct to you"


__all__ = ["ActionItem", "SOURCES", "KINDS", "STATES", "SECTIONS",
           "WAITING_SECTIONS", "item_id", "initials", "person",
           "waiting_section"]
