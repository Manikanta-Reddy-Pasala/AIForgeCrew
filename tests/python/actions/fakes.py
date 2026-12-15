"""A fake Jira client (same methods as ``JiraClient``) and Jira-shaped JSON
builders. Nothing here reaches a network."""
from __future__ import annotations

import time
from datetime import datetime, timezone

ME = {"accountId": "acc-me", "name": "mani.k", "displayName": "Mani K",
      "emailAddress": "mani.k@acme.io"}
PRIYA = {"accountId": "acc-priya", "displayName": "Priya Raman"}
ARJUN = {"accountId": "acc-arjun", "displayName": "Arjun Mehta"}
BOT = {"accountId": "acc-bot", "displayName": "Automation for Jira",
       "accountType": "app"}


def jts(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000+0000")


def ago(minutes: float) -> float:
    return time.time() - minutes * 60


def comment(cid, author, minutes_ago, body):
    return {"id": str(cid), "author": author, "body": body,
            "created": jts(ago(minutes_ago)), "updated": jts(ago(minutes_ago))}


def history(hid, author, minutes_ago, *items):
    return {"id": str(hid), "author": author, "created": jts(ago(minutes_ago)),
            "items": list(items)}


def issue(key, *, summary="Thing", status="To Do", assignee=None, reporter=None,
          watching=False, created_ago=60 * 24 * 10, updated_ago=1, comments=(),
          histories=None, comment_total=None):
    f = {"summary": summary, "status": {"name": status},
         "assignee": assignee, "reporter": reporter,
         "project": {"key": key.split("-")[0]},
         "created": jts(ago(created_ago)), "updated": jts(ago(updated_ago)),
         "watches": {"isWatching": watching},
         "comment": {"comments": list(comments),
                     "total": comment_total if comment_total is not None
                     else len(comments)}}
    d = {"key": key, "fields": f}
    if histories is not None:
        d["changelog"] = {"histories": list(histories)}
    return d


class FakeJira:
    def __init__(self, issues=(), *, me=ME, fail=None, all_comments=None):
        self.issues = list(issues)
        self.me = me
        self.fail = fail
        self.jql: list[str] = []
        self.all_comments = all_comments or {}

    def configured(self):
        return True

    def base(self):
        return "https://jira.example"

    def myself(self):
        return dict(self.me)

    def search(self, jql, **_kw):
        self.jql.append(jql)
        if self.fail:
            raise RuntimeError(self.fail)
        return list(self.issues)

    def comments(self, key):
        return list(self.all_comments.get(key, []))
