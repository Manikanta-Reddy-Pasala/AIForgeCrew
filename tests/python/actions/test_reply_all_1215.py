"""Reply-all from the Actions page (12-15): the sender is To, everyone else
on the message being answered is Cc — never the user's own address, never
anyone outside the thread. Real email_send + real egress, fake SMTP socket."""
from __future__ import annotations

import time
import urllib.parse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.actions import reply, settings, store
from aiforge_core.actions.model import ActionItem, person
from aiforge_core.api.routes import actions as routes
from aiforge_core.net import egress


class _FakeSMTP:
    def __init__(self, box):
        self.box = box

    def send_message(self, msg, to_addrs=None):
        self.box.append((msg, list(to_addrs or [])))

    def quit(self):
        pass


@pytest.fixture
def smtp(monkeypatch):
    from aiforge_core.runtime.tools import email_tool
    box: list = []
    for k in ("AIFORGE_UNATTENDED_WRITES", "AIFORGE_EGRESS_OFF", "AIFORGE_EMAIL_DISABLE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(email_tool, "_smtp_conf", lambda: {
        "host": "127.0.0.1", "port": 2525, "user": "", "password": "",
        "from": "mani@acme.io", "starttls": False})
    monkeypatch.setattr(email_tool, "_smtp_open", lambda c: _FakeSMTP(box))
    monkeypatch.setattr(egress, "attended", lambda: False)
    store.patch_source("email", identity={"emails": ["mani@acme.io"], "ids": ["mani@acme.io"]})
    return box


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def q(i):
    return urllib.parse.quote(i, safe="")


def _item(id_="email:t9:needs_reply"):
    it = ActionItem(id=id_, source="email", kind="needs_reply", title="Release plan",
                    author=person("Priya Raman"), occurred_at=time.time() - 60,
                    needs_reply=True, waiting_since=time.time() - 60, detail={
                        "from": "priya@x.io", "message_id": "<m2@x.io>",
                        "to": ["Mani <mani@acme.io>", "arjun@x.io"],
                        "cc": ["lead@x.io", "MANI@acme.io", "priya@x.io"],
                        "reply": {"to": "priya@x.io", "subject": "Re: Release plan",
                                  "in_reply_to": "<m2@x.io>", "references": ["<m2@x.io>"]}})
    store.upsert([it])
    return it


def test_reply_lists_drop_me_and_the_sender_from_cc(smtp):
    to, cc = reply.reply_lists(store.get(_item().id))
    assert to == ["priya@x.io"] and cc == ["arjun@x.io", "lead@x.io"]


def test_aliases_count_as_me(smtp):
    settings.put({"sources": {"email": {"aliases": ["arjun@x.io"]}}})
    assert reply.reply_lists(store.get(_item().id))[1] == ["lead@x.io"]


def test_default_reply_is_reply_all(client, smtp):
    it = _item()
    r = client.post(f"/api/actions/items/{q(it.id)}/reply",
                    json={"text": "Yes.", "confirm": True}).json()
    assert r["ok"] and r["cc"] == ["arjun@x.io", "lead@x.io"]
    msg, rcpt = smtp[0]
    assert rcpt == ["priya@x.io", "arjun@x.io", "lead@x.io"]
    assert "arjun@x.io" in msg["Cc"] and "mani@acme.io" not in (msg["Cc"] or "").lower()


def test_cc_can_be_narrowed_or_emptied(client, smtp):
    it = _item()
    r = client.post(f"/api/actions/items/{q(it.id)}/reply",
                    json={"text": "Yes.", "confirm": True, "cc": ["LEAD@x.io"]}).json()
    assert r["ok"] and smtp[-1][1] == ["priya@x.io", "lead@x.io"]
    it2 = _item("email:t10:needs_reply")
    r = client.post(f"/api/actions/items/{q(it2.id)}/reply",
                    json={"text": "Yes.", "confirm": True, "cc": []}).json()
    assert r["ok"] and smtp[-1][1] == ["priya@x.io"]


def test_reply_all_false_sends_to_sender_only(client, smtp):
    it = _item()
    r = client.post(f"/api/actions/items/{q(it.id)}/reply",
                    json={"text": "Yes.", "confirm": True, "reply_all": False}).json()
    assert r["ok"] and smtp[0][1] == ["priya@x.io"] and r["cc"] == []


def test_cc_outside_thread_refused(client, smtp):
    it = _item()
    r = client.post(f"/api/actions/items/{q(it.id)}/reply",
                    json={"text": "x", "confirm": True, "cc": ["outsider@evil.io"]}).json()
    assert not r["ok"] and r["error"] == "recipient_not_in_thread" and smtp == []


def test_recipients_route(client, smtp):
    it = _item()
    r = client.get(f"/api/actions/items/{q(it.id)}/recipients").json()
    assert r == {"to": ["priya@x.io"], "cc": ["arjun@x.io", "lead@x.io"]}
    assert client.get(f"/api/actions/items/{q('email:nope')}/recipients").status_code == 404


def test_cc_rejected_for_jira(client, smtp):
    it = ActionItem(id="jira:AF-1#1:mention", source="jira", kind="mention", title="t",
                    author=person("P"), occurred_at=time.time(), detail={"issue_key": "AF-1"})
    store.upsert([it])
    r = reply.send(it.id, "ok", cc=["a@x.io"])
    assert not r["ok"] and "email replies only" in r["error"]
