"""Jira (Cloud and Server / Data Center) trigger adapter.

Credentials, TLS and auth scheme come from the Jira integration
(``runtime/tools/jira/_core`` — env wins over Settings), so there is one place
to configure Jira. REST v2 is served by both flavours; the one difference that
matters here is search: Cloud retired ``/rest/api/2/search`` for
``/rest/api/2/search/jql`` (token paging), Server/DC keeps ``startAt``. The
flavour is read off the host (``*.atlassian.net`` / ``*.jira.com``) unless
``AIFORGE_JIRA_CLOUD`` says otherwise.

Polling uses RELATIVE JQL time (``updated >= -12m``): an absolute date in JQL
is read in the bot user's own time zone, which the poller cannot know.
"""
from __future__ import annotations

import math
import os
import urllib.parse
from datetime import datetime, timezone

from aiforge_core.triggers.model import (
    MARKER, ExternalAttachment, ExternalComment, ExternalIssue, ExternalUser,
)
from aiforge_core.triggers.sources.base import (
    MAX_PAGES, Source, since_with_overlap,
)

_FIELDS = ("summary,description,status,labels,assignee,reporter,project,"
           "attachment,comment,updated")
_PAGE = 50


def _user(u) -> ExternalUser:
    if not isinstance(u, dict):
        return ExternalUser()
    ids = tuple(str(u[k]) for k in ("name", "key", "accountId", "emailAddress",
                                     "displayName") if u.get(k))
    return ExternalUser(ids=ids, display=str(u.get("displayName") or u.get("name") or ""))


def _q(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


class JiraSource(Source):
    name = "jira"

    def _conf(self) -> dict:
        from aiforge_core.runtime.tools.jira import _core
        return _core._conf()

    def base(self) -> str:
        return self._conf().get("base_url", "")

    def headers(self) -> dict:
        from aiforge_core.runtime.tools.jira import _core
        return _core._headers()

    def context(self):
        from aiforge_core.runtime.tools.jira import _core
        try:
            return _core._ssl_ctx()
        except ValueError:
            return None

    def configured(self) -> bool:
        c = self._conf()
        return bool(c.get("base_url") and c.get("token"))

    def cloud(self) -> bool:
        env = (os.environ.get("AIFORGE_JIRA_CLOUD") or "").strip().lower()
        if env in ("1", "true", "yes", "on"):
            return True
        if env in ("0", "false", "no", "off"):
            return False
        h = self.host()
        return h.endswith(".atlassian.net") or h.endswith(".jira.com")

    # ── reads ────────────────────────────────────────────────────────────
    def whoami(self) -> dict:
        r = self._req("GET", "/rest/api/2/myself")
        if not r.get("ok"):
            return r
        u = _user(r.get("data") or {})
        return {"ok": True, "ids": list(u.ids), "display": u.display}

    def _jql(self, since: "datetime | None") -> str:
        projects = ", ".join(_q(p) for p in self.cfg.get("projects") or [])
        jql = f"project in ({projects}) AND statusCategory != Done"
        s = since_with_overlap(since)
        if s is None:
            who = ["assignee = currentUser()"]
            if self.cfg.get("bot_user"):
                who.append(f"assignee = {_q(self.cfg['bot_user'])}")
            if self.cfg.get("label"):
                who.append(f"labels = {_q(self.cfg['label'])}")
            jql += " AND (" + " OR ".join(who) + ")"
        else:
            mins = max(1, math.ceil(
                (datetime.now(timezone.utc) - s).total_seconds() / 60))
            jql += f" AND updated >= -{mins}m"
        return jql + " ORDER BY updated ASC"

    def poll(self, since, bots):
        if not self.cfg.get("projects"):
            return [], ""
        jql = self._jql(since)
        out: list[ExternalIssue] = []
        token, start = None, 0
        for _ in range(MAX_PAGES):
            if self.cloud():
                params = {"jql": jql, "fields": _FIELDS, "maxResults": _PAGE}
                if token:
                    params["nextPageToken"] = token
                r = self._req("GET", "/rest/api/2/search/jql", params=params)
            else:
                r = self._req("GET", "/rest/api/2/search", params={
                    "jql": jql, "fields": _FIELDS, "maxResults": _PAGE,
                    "startAt": start})
            if not r.get("ok"):
                return out, str(r.get("error") or "search failed")
            data = r.get("data") if isinstance(r.get("data"), dict) else {}
            issues = data.get("issues") or []
            out.extend(i for i in (self._issue(x) for x in issues) if i)
            start += len(issues)
            token = data.get("nextPageToken")
            total = data.get("total")
            if not issues or data.get("isLast") or (
                    self.cloud() and not token) or (
                    isinstance(total, int) and start >= total):
                break
        return out, ""

    def _issue(self, d) -> "ExternalIssue | None":
        if not isinstance(d, dict) or not d.get("key"):
            return None
        f = d.get("fields") if isinstance(d.get("fields"), dict) else {}
        key = str(d["key"])
        proj = (f.get("project") or {}).get("key") or key.rsplit("-", 1)[0]
        cm = f.get("comment") if isinstance(f.get("comment"), dict) else {}
        comments = [self._comment(c) for c in (cm.get("comments") or [])]
        total = cm.get("total")
        if isinstance(total, int) and total > len(comments):
            comments = self.comments({"key": key})
        atts = [ExternalAttachment(name=str(a.get("filename") or "attachment"),
                                   url=str(a.get("content") or ""),
                                   size=int(a.get("size") or 0))
                for a in (f.get("attachment") or []) if isinstance(a, dict)]
        return ExternalIssue(
            source="jira", key=key, project=str(proj), ref={"key": key},
            url=f"{self.base()}/browse/{key}",
            title=str(f.get("summary") or key),
            body=str(f.get("description") or ""),
            labels=[str(x) for x in (f.get("labels") or [])],
            assignees=[_user(f["assignee"])] if f.get("assignee") else [],
            author=_user(f.get("reporter")), comments=comments,
            attachments=atts, updated=str(f.get("updated") or ""),
            state=str(((f.get("status") or {}).get("statusCategory") or {})
                      .get("key") or "open"))

    @staticmethod
    def _comment(c) -> ExternalComment:
        c = c if isinstance(c, dict) else {}
        return ExternalComment(id=str(c.get("id") or ""), author=_user(c.get("author")),
                               body=str(c.get("body") or ""),
                               created=str(c.get("created") or ""))

    def fetch(self, ref):
        key = urllib.parse.quote(str(ref.get("key") or ""))
        r = self._req("GET", f"/rest/api/2/issue/{key}", params={"fields": _FIELDS})
        return self._issue(r.get("data")) if r.get("ok") else None

    def comments(self, ref):
        key = urllib.parse.quote(str(ref.get("key") or ""))
        out: list[ExternalComment] = []
        start = 0
        for _ in range(MAX_PAGES):
            r = self._req("GET", f"/rest/api/2/issue/{key}/comment",
                          params={"startAt": start, "maxResults": 100})
            if not r.get("ok"):
                break
            data = r.get("data") if isinstance(r.get("data"), dict) else {}
            rows = data.get("comments") or []
            out.extend(self._comment(c) for c in rows)
            start += len(rows)
            total = data.get("total")
            if not rows or not isinstance(total, int) or start >= total:
                break
        return out

    def check_project(self, project):
        r = self._req("GET", f"/rest/api/2/project/{urllib.parse.quote(project)}")
        return {"ok": bool(r.get("ok")), "project": project,
                **({} if r.get("ok") else {"error": r.get("error")})}

    # ── writes ───────────────────────────────────────────────────────────
    def post_comment(self, ref, body):
        from aiforge_core.runtime.tools.jira_format import to_jira_wiki
        key = urllib.parse.quote(str(ref.get("key") or ""))
        text = to_jira_wiki(body) or ""
        if text.startswith(MARKER):
            # "[x]" is a link in wiki markup; escaped it shows as written.
            text = "\\" + text
        r = self._req("POST", f"/rest/api/2/issue/{key}/comment",
                      body={"body": text})
        if not r.get("ok"):
            return r
        d = r.get("data") if isinstance(r.get("data"), dict) else {}
        return {"ok": True, "id": str(d.get("id") or "")}

    def transition(self, ref, name):
        key = urllib.parse.quote(str(ref.get("key") or ""))
        r = self._req("GET", f"/rest/api/2/issue/{key}/transitions")
        if not r.get("ok"):
            return r
        want = str(name).strip().lower()
        d = r.get("data") if isinstance(r.get("data"), dict) else {}
        for t in d.get("transitions") or []:
            if want in (str(t.get("id")).lower(), str(t.get("name") or "").lower(),
                        str((t.get("to") or {}).get("name") or "").lower()):
                return self._req("POST", f"/rest/api/2/issue/{key}/transitions",
                                 body={"transition": {"id": t.get("id")}})
        return {"ok": False, "error": f"no transition matching {name!r}"}

    # ── webhooks ─────────────────────────────────────────────────────────
    def webhook_target(self, headers, payload):
        issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
        key = str(issue.get("key") or "")
        if not key:
            return {"ignore": "no issue in payload"}
        f = issue.get("fields") if isinstance(issue.get("fields"), dict) else {}
        proj = (f.get("project") or {}).get("key") or key.rsplit("-", 1)[0]
        sender = payload.get("user")
        if isinstance(payload.get("comment"), dict):
            sender = payload["comment"].get("author") or sender
        return {"ref": {"key": key}, "project": str(proj),
                "sender": list(_user(sender).ids), "ignore": None}


__all__ = ["JiraSource"]
