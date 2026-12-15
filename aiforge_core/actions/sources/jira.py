"""Jira source for the Actions inbox.

Reads through the SAME connection the trigger poller uses
(:class:`aiforge_core.triggers.sources.jira.JiraSource`: Jira integration
credentials, env wins, Cloud vs Server search endpoints, the ``triggers.http``
test seam), so there is one Jira configuration and one way to reach it.

One JQL per scan over the watched projects, ``updated`` since the cursor,
with the changelog expanded. Each issue yields up to:

* ``assigned``      — assigned to me inside the window (changelog, else
  created-in-window with me as assignee)
* ``status_change`` — on an issue I reported / watch / am assigned, by someone
  else; changelog when the server returns it, else the status stored in the
  cursor on the previous scan
* ``mention``       — a comment that mentions me (``[~name]``,
  ``[~accountid:…]``, ``@Display Name``); ``needs_reply`` until I comment
  after it. Mentions up to ``retention_days`` old are re-emitted whenever the
  issue changes, so an answer drops ``needs_reply`` on the next scan.
* ``comment``       — a new comment by someone else on an issue assigned to /
  reported by me

Bounded: ``MAX_PAGES`` × ``_PAGE`` issues, the client's own HTTP timeout.
Every field read tolerates absence; one broken issue is skipped, not fatal.
"""
from __future__ import annotations

import logging
import math
import re
import time
import urllib.parse

from aiforge_core.actions.model import ActionItem, item_id, person
from aiforge_core.actions.sources import Source, register
from aiforge_core.actions.unanswered import Me, needs_reply

log = logging.getLogger("aiforge.actions.jira")

MAX_PAGES = 5
_PAGE = 50
_FIELDS = ("summary,status,assignee,reporter,project,comment,updated,created,"
           "priority,duedate,watches,issuetype")
_STATUS_MEMO_CAP = 2000
_SNIPPET = 280
_THREAD_TEXT = 1000


def _q(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ts(raw) -> "float | None":
    from aiforge_core.triggers.model import parse_ts
    dt = parse_ts(raw) if isinstance(raw, str) else None
    return dt.timestamp() if dt else None


def _auth_refused(exc) -> bool:
    t = str(exc).lower()
    return t.startswith(("http 401", "http 403")) or "unauthor" in t


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _name(u) -> str:
    u = _d(u)
    return str(u.get("displayName") or u.get("name") or u.get("emailAddress") or "")


def _is_bot(u) -> bool:
    u = _d(u)
    if str(u.get("accountType") or "").lower() == "app":
        return True
    n = _name(u).lower()
    return n.endswith(" bot") or n.endswith("[bot]") or n in ("automation for jira",
                                                              "jira automation")


class JiraClient:
    """Thin reader over the trigger adapter's connection. Raises on failure
    (the scanner records it); tests swap in a fake with the same methods."""

    def __init__(self):
        from aiforge_core.triggers.sources.jira import JiraSource
        self._src = JiraSource({})

    def configured(self) -> bool:
        try:
            return self._src.configured()
        except Exception:  # noqa: BLE001
            return False

    def base(self) -> str:
        return self._src.base().rstrip("/")

    def _get(self, path: str, params: "dict | None" = None) -> dict:
        r = self._src._req("GET", path, params=params)
        if not r.get("ok"):
            raise RuntimeError(str(r.get("error") or f"jira GET {path} failed"))
        return r.get("data") if isinstance(r.get("data"), dict) else {}

    def myself(self) -> dict:
        """The token's own account. ``/rest/api/2/myself`` first; when that
        one is refused or missing (some Server/DC proxies block it, Cloud
        sites that retired v2), try ``/rest/api/3/myself`` and the Server
        session endpoint before giving up. Raises with the FIRST error — the
        one that explains the most."""
        first = None
        for path in ("/rest/api/2/myself", "/rest/api/3/myself",
                     "/rest/auth/1/session"):
            try:
                d = self._get(path)
            except RuntimeError as exc:
                first = first or exc
                if _auth_refused(exc):
                    break                  # a bad token fails every path alike
                continue
            if d.get("name") or d.get("accountId") or d.get("key"):
                return d
        raise first or RuntimeError("jira answered without an account")

    def conf_user(self) -> str:
        """The ``User`` field of the Jira integration (basic auth), if any."""
        try:
            return str(self._src._conf().get("user") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def search(self, jql: str, *, fields: str = _FIELDS,
               expand: str = "changelog") -> list[dict]:
        out: list[dict] = []
        token, start = None, 0
        cloud = self._src.cloud()
        for page in range(MAX_PAGES):
            params = {"jql": jql, "fields": fields, "maxResults": _PAGE}
            if expand:
                params["expand"] = expand
            if cloud:
                if token:
                    params["nextPageToken"] = token
                path = "/rest/api/2/search/jql"
            else:
                params["startAt"] = start
                path = "/rest/api/2/search"
            try:
                data = self._get(path, params)
            except RuntimeError:
                if page == 0:
                    raise
                break                      # keep what the first pages gave
            issues = [i for i in (data.get("issues") or []) if isinstance(i, dict)]
            out.extend(issues)
            start += len(issues)
            token = data.get("nextPageToken")
            total = data.get("total")
            if not issues or data.get("isLast") or (cloud and not token) or (
                    isinstance(total, int) and start >= total):
                break
        return out

    def comments(self, key: str) -> list[dict]:
        out: list[dict] = []
        start = 0
        for _ in range(MAX_PAGES):
            data = self._get(f"/rest/api/2/issue/{urllib.parse.quote(key)}/comment",
                             {"startAt": start, "maxResults": 100})
            rows = [c for c in (data.get("comments") or []) if isinstance(c, dict)]
            out.extend(rows)
            start += len(rows)
            total = data.get("total")
            if not rows or not isinstance(total, int) or start >= total:
                break
        return out


@register
class JiraActionsSource(Source):
    name = "jira"
    label = "Jira"
    default_settings = {"enabled": True, "projects": []}

    def __init__(self, cfg=None, common=None, client=None):
        super().__init__(cfg, common)
        self._client = client

    @property
    def client(self):
        if self._client is None:
            self._client = JiraClient()
        return self._client

    def configured(self) -> bool:
        try:
            return bool(self.client.configured())
        except Exception:  # noqa: BLE001
            return False

    def scope(self) -> str:
        return ", ".join(self.cfg.get("projects") or [])

    def identity(self) -> dict:
        d = self.client.myself()
        ids = [str(d[k]) for k in ("accountId", "name", "key", "emailAddress",
                                    "displayName") if d.get(k)]
        return {"ok": bool(ids), "ids": ids,
                "names": [str(d[k]) for k in ("displayName", "name") if d.get(k)],
                "emails": [str(d["emailAddress"])] if d.get("emailAddress") else [],
                "display": str(d.get("displayName") or d.get("name") or ""),
                "account_id": str(d.get("accountId") or d.get("key")
                                  or d.get("name") or "")}

    def fallback_identity(self) -> dict:
        """Who the token belongs to when the account lookup fails: the
        integration's own ``User`` field (username or e-mail)."""
        u = self.client.conf_user() if hasattr(self.client, "conf_user") else ""
        if not u:
            return {}
        return {"ids": [u], "names": [] if "@" in u else [u],
                "emails": [u] if "@" in u else [], "display": u,
                "account_id": u}

    # ── query ────────────────────────────────────────────────────────────
    def jql(self, since: float, now: float) -> str:
        parts = []
        projects = [p for p in self.cfg.get("projects") or [] if str(p).strip()]
        if projects:
            parts.append("project in (" + ", ".join(_q(p) for p in projects) + ")")
        # RELATIVE time: an absolute JQL date is read in the token user's own
        # time zone, which we cannot know (same reason as the trigger poller).
        mins = max(1, math.ceil((now - since) / 60))
        parts.append(f"updated >= -{mins}m")
        if self.common.get("only_involving_me", True):
            who = ["assignee = currentUser()", "reporter = currentUser()",
                   "watcher = currentUser()"]
            for n in {str(x) for x in (self.me.get("names") or []) if x}:
                who.append(f"comment ~ {_q(_q(n))}")
            parts.append("(" + " OR ".join(who) + ")")
        return " AND ".join(parts) + " ORDER BY updated DESC"

    # ── scan ─────────────────────────────────────────────────────────────
    def scan(self, since: float, cursor) -> "tuple[list[ActionItem], dict]":
        now = time.time()
        cur = dict(cursor) if isinstance(cursor, dict) else {}
        memo = dict(cur.get("status") or {}) if isinstance(cur.get("status"), dict) else {}
        me = Me(self.me)
        issues = self.client.search(self.jql(since, now))
        items: list[ActionItem] = []
        for raw in issues:
            try:
                items.extend(self._issue_items(raw, me, since, now, memo))
            except Exception as exc:  # noqa: BLE001 — one odd issue never kills a scan
                log.warning("actions/jira: skipped %s: %s", _d(raw).get("key"), exc)
        if len(memo) > _STATUS_MEMO_CAP:
            memo = dict(list(memo.items())[-_STATUS_MEMO_CAP:])
        return items, {"status": memo}

    def _issue_items(self, raw: dict, me: Me, since: float, now: float,
                     memo: dict) -> list[ActionItem]:
        key = str(_d(raw).get("key") or "")
        if not key:
            return []
        f = _d(raw.get("fields"))
        proj = str(_d(f.get("project")).get("key") or key.rsplit("-", 1)[0])
        status = str(_d(f.get("status")).get("name") or "")
        assignee, reporter = f.get("assignee"), f.get("reporter")
        mine_assigned = bool(assignee) and me.is_me(assignee)
        mine_reported = bool(reporter) and me.is_me(reporter)
        watching = bool(_d(f.get("watches")).get("isWatching"))
        relation = ("assigned to you" if mine_assigned else "reported by you"
                    if mine_reported else "you watch" if watching else "")
        base = {
            "title": f"{key} · {f.get('summary') or key}",
            "url": f"{self.client.base()}/browse/{key}",
            "container": proj,
        }
        detail = {"issue_key": key, "status": status, "relation": relation,
                  "where": " · ".join(x for x in (proj, status) if x),
                  "priority": str(_d(f.get("priority")).get("name") or ""),
                  "due": str(f.get("duedate") or ""),
                  "type": str(_d(f.get("issuetype")).get("name") or "")}
        histories = None
        cl = raw.get("changelog")
        if isinstance(cl, dict) and isinstance(cl.get("histories"), list):
            histories = sorted((h for h in cl["histories"] if isinstance(h, dict)),
                               key=lambda h: _ts(h.get("created")) or 0)
        skip_bots = bool(self.common.get("skip_bots", True))
        out: list[ActionItem] = []

        a = self._assigned(key, f, histories, me, since, mine_assigned)
        if a:
            who, at = a
            if not (skip_bots and _is_bot(who)):
                due = f" Due {detail['due']}." if detail["due"] else ""
                out.append(ActionItem(
                    id=item_id("jira", key, "assigned"), source="jira",
                    kind="assigned", section="Assigned to you",
                    author=person(_name(who)), occurred_at=at,
                    snippet=f"Assigned to you.{due}",
                    detail={**detail, "relation": "assigned to you"}, **base))

        involved = bool(relation)
        if involved or not self.common.get("only_involving_me", True):
            sc = self._status_change(key, status, f, histories, me, since, memo)
            if sc and not (skip_bots and _is_bot(sc["who"])):
                out.append(ActionItem(
                    id=item_id("jira", key, "status_change"), source="jira",
                    kind="status_change", section="Status changes",
                    author=person(_name(sc["who"])), occurred_at=sc["at"],
                    snippet=f"{sc['from'] or '?'} → {sc['to']}",
                    detail={**detail, "status_from": sc["from"],
                            "status_to": sc["to"]}, **base))
        if status:
            memo.pop(key, None)
            memo[key] = status

        out.extend(self._comment_items(key, f, me, since, now, base, detail,
                                       mine_assigned or mine_reported, skip_bots))
        return out

    @staticmethod
    def _assigned(key, f, histories, me, since, mine_assigned):
        if not mine_assigned:
            return None
        if histories is not None:
            for h in reversed(histories):
                at = _ts(h.get("created"))
                if at is None or at < since:
                    break
                for it in h.get("items") or []:
                    if not isinstance(it, dict) or str(it.get("field") or "").lower() != "assignee":
                        continue
                    to = {str(it.get("to") or ""), str(it.get("toString") or "")}
                    if me.handles & {t.lower() for t in to if t}:
                        return h.get("author"), at
        created = _ts(f.get("created"))
        if created is not None and created >= since:
            # Assigned at creation: no changelog entry for it.
            return f.get("reporter") or f.get("creator"), created
        return None

    @staticmethod
    def _status_change(key, status, f, histories, me, since, memo):
        if histories is not None:
            for h in reversed(histories):
                at = _ts(h.get("created"))
                if at is None or at < since:
                    break
                if me.is_me(h.get("author")):
                    continue
                for it in h.get("items") or []:
                    if isinstance(it, dict) and str(it.get("field") or "").lower() == "status":
                        return {"who": h.get("author"), "at": at,
                                "from": str(it.get("fromString") or ""),
                                "to": str(it.get("toString") or status)}
            return None
        # No changelog from this server: compare with the previous scan.
        prev = memo.get(key)
        if prev and status and prev != status:
            return {"who": None, "at": _ts(f.get("updated")) or time.time(),
                    "from": prev, "to": status}
        return None

    def _all_comments(self, key: str, f: dict) -> list[dict]:
        cm = _d(f.get("comment"))
        rows = [c for c in (cm.get("comments") or []) if isinstance(c, dict)]
        total = cm.get("total")
        if isinstance(total, int) and total > len(rows):
            try:
                rows = self.client.comments(key)
            except Exception as exc:  # noqa: BLE001 — keep the embedded page
                log.info("actions/jira: %s comments page failed: %s", key, exc)
        return sorted(rows, key=lambda c: _ts(c.get("created")) or 0)

    def _comment_items(self, key, f, me, since, now, base, detail, mine_issue,
                       skip_bots) -> list[ActionItem]:
        rows = self._all_comments(key, f)
        if not rows:
            return []
        thread = [{"author": c.get("author"), "at": _ts(c.get("created")),
                   "text": str(c.get("body") or ""), "id": str(c.get("id") or "")}
                  for c in rows]
        horizon = now - float(self.common.get("retention_days") or 30) * 86400
        out: list[ActionItem] = []
        for i, m in enumerate(thread):
            at, who = m["at"], m["author"]
            if at is None or me.is_me(who) or (skip_bots and _is_bot(who)):
                continue
            cid = m["id"] or str(i)
            native = f"{key}#{cid}"
            snippet = self._clean(m["text"], me)[:_SNIPPET]
            view = {**detail, "comment_id": cid,
                    "thread": self._thread_view(thread, i, me)}
            if me.mentioned_in(m["text"]) and at >= horizon:
                waits, since_at = needs_reply(thread[i:], me)
                # Waiting only if THIS comment starts the wait; a later
                # mention after my answer is its own item.
                waits = waits and since_at == at
                out.append(ActionItem(
                    id=item_id("jira", native, "mention"), source="jira",
                    kind="mention", section="New comments",
                    author=person(_name(who)), occurred_at=at,
                    needs_reply=waits, waiting_since=at if waits else None,
                    snippet=snippet, detail={**view, "mentioned": True}, **base))
            elif at >= since and (mine_issue or not self.common.get(
                    "only_involving_me", True)):
                out.append(ActionItem(
                    id=item_id("jira", native, "comment"), source="jira",
                    kind="comment", section="New comments",
                    author=person(_name(who)), occurred_at=at,
                    snippet=snippet, detail=view, **base))
        return out

    @staticmethod
    def _clean(text: str, me: Me) -> str:
        """Wiki mentions as readable ``@name``; whitespace collapsed."""
        def sub(m):
            h = m.group(1)
            return "@" + (me.display or "you") if h.lower() in me.handles else "@" + h
        s = re.sub(r"\[~(?:accountid:)?([^\]]+)\]", sub, text or "")
        return re.sub(r"\s+", " ", s).strip()

    def _thread_view(self, thread: list[dict], i: int, me: Me) -> list[dict]:
        """Up to 3 messages of context before the target, the target, and what
        came after (capped) — what the detail pane shows."""
        lo = max(0, i - 3)
        rows = thread[lo:i + 5]
        return [{"who": _name(m["author"]), "at": m["at"],
                 "text": self._clean(m["text"], me)[:_THREAD_TEXT],
                 "mine": me.is_me(m["author"]),
                 "target": (lo + n) == i} for n, m in enumerate(rows)]


__all__ = ["JiraActionsSource", "JiraClient"]
