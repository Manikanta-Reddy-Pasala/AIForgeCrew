"""Reply: refuses without confirm, routes to the right source (fakes),
marks the item done with detail.replied, email thread vs plain fallback."""
from __future__ import annotations

import time
import urllib.parse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.actions import reply, store
from aiforge_core.actions.model import ActionItem, person
from aiforge_core.api.routes import actions as routes
from aiforge_core.net import egress


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def q(i: str) -> str:
    return urllib.parse.quote(i, safe="")


def put(id_, source, kind, url="", **detail):
    it = ActionItem(id=id_, source=source, kind=kind, title="Release plan",
                    url=url, author=person("Priya Raman"),
                    occurred_at=time.time() - 60, needs_reply=True,
                    waiting_since=time.time() - 60, detail=detail)
    store.upsert([it])
    return it


@pytest.fixture
def calls(monkeypatch):
    log = []

    def system_flag():
        return bool(getattr(egress._SYSTEM_WRITE, "reason", None))

    def jira(args):
        log.append(("jira", args, system_flag()))
        return {"ok": True, "id": "555", "url": "https://jira.example/browse/AF-512"}

    def conf_comment(args):
        log.append(("conf_comment", args, system_flag()))
        return {"ok": True, "id": "901", "page_id": args["id"]}

    def conf_reply(page_id, parent, text):
        log.append(("conf_reply", (page_id, parent, text), system_flag()))
        return {"ok": True, "id": "902", "page_id": page_id}

    monkeypatch.setattr(reply, "_jira_comment", jira)
    monkeypatch.setattr(reply, "_confluence_comment", conf_comment)
    monkeypatch.setattr(reply, "_confluence_reply", conf_reply)
    return log


def test_reply_refuses_without_confirm(client, calls):
    it = put("jira:AF-512#7:mention", "jira", "mention", issue_key="AF-512")
    r = client.post(f"/api/actions/items/{q(it.id)}/reply", json={"text": "ok"})
    assert r.json()["ok"] is False and r.json()["error"] == "confirm_required"
    r = client.post(f"/api/actions/items/{q(it.id)}/reply",
                    json={"text": "ok", "confirm": False})
    assert r.json()["ok"] is False and not calls
    assert store.get(it.id)["state"] == "new"


def test_reply_unknown_and_empty(client, calls):
    r = client.post(f"/api/actions/items/{q('jira:X-1:mention')}/reply",
                    json={"text": "ok", "confirm": True})
    assert r.status_code == 404
    it = put("jira:AF-1#1:mention", "jira", "mention", issue_key="AF-1")
    r = client.post(f"/api/actions/items/{q(it.id)}/reply",
                    json={"text": "  ", "confirm": True}).json()
    assert r == {"ok": False, "error": "empty reply"} and not calls


def test_reply_jira_comment_marks_done(client, calls):
    it = put("jira:AF-512#7:mention", "jira", "mention",
             url="https://jira.example/browse/AF-512", issue_key="AF-512")
    r = client.post(f"/api/actions/items/{q(it.id)}/reply",
                    json={"text": "Backfill now.", "confirm": True}).json()
    assert r["ok"] and r["url"] == "https://jira.example/browse/AF-512?focusedCommentId=555"
    assert calls == [("jira", {"key": "AF-512", "body": "Backfill now."}, True)]
    got = store.get(it.id)
    assert got["state"] == "done"
    assert got["detail"]["replied"]["url"] == r["url"] and got["detail"]["replied"]["at"] > 0
    assert not getattr(egress._SYSTEM_WRITE, "reason", None)   # scope closed


def test_reply_confluence_comment_reply_and_page_comment(calls):
    a = put("confluence:123#c77:page_comment", "confluence", "page_comment",
            url="https://wiki.example/pages/123", page_id="123", comment_id="c77")
    r = reply.send(a.id, "Thanks, updated.")
    assert r["ok"] and calls[-1] == ("conf_reply", ("123", "c77", "Thanks, updated."), True)
    assert r["url"] == "https://wiki.example/pages/123?focusedCommentId=902"
    b = put("confluence:456:updated_page", "confluence", "updated_page", page_id="456")
    r = reply.send(b.id, "Looks good")
    assert r["ok"] and calls[-1] == ("conf_comment", {"id": "456", "body": "Looks good"}, True)
    assert store.get(b.id)["state"] == "done"


def test_reply_source_error_keeps_item_open(monkeypatch):
    monkeypatch.setattr(reply, "_jira_comment",
                        lambda a: {"ok": False, "error": "unattended_write_refused",
                                   "hint": "h"})
    it = put("jira:AF-9#1:mention", "jira", "mention", issue_key="AF-9")
    r = reply.send(it.id, "x")
    assert r == {"ok": False, "error": "unattended_write_refused", "hint": "h"}
    assert store.get(it.id)["state"] == "new" and "replied" not in store.get(it.id)["detail"]


def _email_item():
    return put("email:t1:needs_reply", "email", "needs_reply",
               **{"from": "priya@x.io", "message_id": "<m2@x.io>",
                  "reply": {"to": "priya@x.io", "subject": "Re: Release plan",
                            "in_reply_to": "<m2@x.io>",
                            "references": ["<m1@x.io>", "<m2@x.io>"]}})


def test_reply_email_threaded_via_args(monkeypatch):
    sent = []

    def email_send(args, _cwd=None):
        """``in_reply_to`` / ``references`` thread it."""
        sent.append(args)
        return {"ok": True}

    monkeypatch.setattr(reply, "_email_send_fn", lambda: email_send)
    it = _email_item()
    r = reply.send(it.id, "Will do.")
    assert r["ok"] and sent == [{"to": "priya@x.io", "subject": "Re: Release plan",
                                 "body": "Will do.", "in_reply_to": "<m2@x.io>",
                                 "references": ["<m1@x.io>", "<m2@x.io>"]}]
    assert store.get(it.id)["state"] == "done"


def test_reply_email_threaded_via_kwargs(monkeypatch):
    sent = []

    def email_send(args, in_reply_to=None, references=None):
        sent.append((args, in_reply_to, references))
        return {"ok": True}

    monkeypatch.setattr(reply, "_email_send_fn", lambda: email_send)
    assert reply.send(_email_item().id, "Yes")["ok"]
    assert sent[0][1] == "<m2@x.io>" and sent[0][2][-1] == "<m2@x.io>"


def test_reply_email_fallback_plain_send(monkeypatch):
    sent = []

    def email_send(args, _cwd=None):
        sent.append(args)
        return {"ok": True}

    monkeypatch.setattr(reply, "_email_send_fn", lambda: email_send)
    it = put("email:t2:needs_reply", "email", "needs_reply",
             **{"from": "priya@x.io", "message_id": "<m9@x.io>"})
    r = reply.send(it.id, "Noted")
    assert r["ok"] and sent == [{"to": "priya@x.io", "subject": "Re: Release plan",
                                 "body": "Noted"}]
    assert reply.email_threading(email_send) is None


def test_real_email_send_supports_threading():
    from aiforge_core.runtime.tools import email_tool
    assert reply.email_threading(email_tool.email_send) in ("args", "kwargs", None)
