"""Does this thread wait on the user? — one rule for every source.

Jira comments, Confluence page comments and mail threads all reduce to "an
ordered list of messages with authors". The rule:

    needs_reply = the LAST message is not mine
                  AND some message after my last one involves me
                  (mentions me, replies to me, or is addressed directly to me)

``waiting_since`` is the time of the FIRST such message after my last one —
that is how long the asker has been waiting, not how old the newest nudge is.

A message is a dict (sources build them from their own payloads)::

    {"author": "accountId-or-name" | {"ids": [...], "name": ...},
     "at": 1765790000.0,            # epoch seconds
     "text": "…",                   # scanned for mentions of me
     "mentions": ["id", ...],       # optional, explicit mention ids
     "reply_to": "id" | [...],      # optional, author of the parent message
     "to": ["id", ...],             # optional, direct recipients (mail To:)
     "direct": True}                # optional, the source already knows it's to me

Identity (from each source's ``identity()``)::

    {"ids": [...], "names": [...], "emails": [...], "display": "Mani K"}
"""
from __future__ import annotations

import re
from typing import Iterable


class Me:
    """The user's handles, matched case-insensitively."""

    def __init__(self, identity: "dict | None"):
        identity = identity or {}
        vals: list[str] = []
        for k in ("ids", "names", "emails"):
            v = identity.get(k)
            if isinstance(v, (list, tuple)):
                vals.extend(str(x) for x in v if x)
        for k in ("display", "account_id", "name", "email"):
            if identity.get(k):
                vals.append(str(identity[k]))
        self.handles = {v.strip().lower() for v in vals if str(v).strip()}
        self.display = str(identity.get("display") or "").strip()
        self._mention_re = self._build_mention_re()

    def __bool__(self) -> bool:
        return bool(self.handles)

    def _build_mention_re(self) -> "re.Pattern | None":
        alts: list[str] = []
        for h in self.handles:
            # Jira wiki mentions: [~name] and [~accountid:abc]
            alts.append(r"\[~(?:accountid:)?" + re.escape(h) + r"\]")
            if "@" not in h:
                alts.append(r"@" + re.escape(h) + r"(?![\w.-])")
        if self.display:
            first = self.display.split()[0]
            for n in {self.display.lower(), first.lower()}:
                alts.append(r"@" + re.escape(n) + r"(?![\w.-])")
        if not alts:
            return None
        return re.compile("|".join(alts), re.IGNORECASE)

    def is_me(self, who) -> bool:
        return bool(self.handles & _ids(who))

    def mentioned_in(self, text: str) -> bool:
        return bool(text and self._mention_re and self._mention_re.search(text))


def _ids(who) -> set[str]:
    """Every handle an author / recipient value carries, lower-cased."""
    if who is None:
        return set()
    if isinstance(who, dict):
        out: set[str] = set()
        for k in ("ids", "names", "emails"):
            if isinstance(who.get(k), (list, tuple)):
                out |= {str(x).strip().lower() for x in who[k] if x}
        for k in ("id", "accountId", "name", "key", "emailAddress", "email",
                  "displayName", "display"):
            if who.get(k):
                out.add(str(who[k]).strip().lower())
        return out
    if isinstance(who, (list, tuple, set)):
        out = set()
        for x in who:
            out |= _ids(x)
        return out
    s = str(who).strip().lower()
    return {s} if s else set()


def involves_me(msg: dict, me: Me) -> bool:
    """Is this one message aimed at me (mention, reply, direct)?"""
    if msg.get("direct"):
        return True
    if me.handles & _ids(msg.get("mentions")):
        return True
    if me.handles & _ids(msg.get("reply_to")):
        return True
    if me.handles & _ids(msg.get("to")):
        return True
    return me.mentioned_in(str(msg.get("text") or ""))


def needs_reply(thread: Iterable[dict], identity: "dict | Me | None"
                ) -> "tuple[bool, float | None]":
    """``(needs_reply, waiting_since)`` for an ordered thread (oldest first).

    No identity → ``(False, None)``: without knowing who "me" is, every
    message would look unanswered.
    """
    me = identity if isinstance(identity, Me) else Me(identity)
    msgs = [m for m in thread if isinstance(m, dict)]
    if not me or not msgs:
        return False, None
    if me.is_me(msgs[-1].get("author")):
        return False, None
    last_mine = -1
    for i, m in enumerate(msgs):
        if me.is_me(m.get("author")):
            last_mine = i
    for m in msgs[last_mine + 1:]:
        if involves_me(m, me):
            at = m.get("at")
            try:
                return True, float(at) if at is not None else None
            except (TypeError, ValueError):
                return True, None
    return False, None


__all__ = ["Me", "involves_me", "needs_reply"]
