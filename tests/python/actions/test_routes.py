"""/api/actions routes over a FastAPI TestClient with the Jira source on a
fake client."""
from __future__ import annotations

import time
import urllib.parse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.actions.sources import jira as jira_src
from aiforge_core.api.routes import actions as routes
from tests.python.actions.fakes import (
    ARJUN, ME, PRIYA, FakeJira, comment, history, issue,
)


@pytest.fixture
def fake_jira(monkeypatch):
    fj = FakeJira([
        issue("AF-519", summary="Scan comments", assignee=ME, reporter=PRIYA,
              histories=[history(1, PRIYA, 30, {"field": "assignee", "to": "acc-me"})]),
        issue("AF-512", summary="DC stock", assignee=PRIYA, comments=[
            comment(7, ARJUN, 20, "[~accountid:acc-me] backfill?")]),
    ])
    monkeypatch.setattr(jira_src, "JiraClient", lambda: fj)
    return fj


@pytest.fixture(autouse=True)
def other_sources_off(monkeypatch):
    """Confluence / Email are built-in sources too; keep them "not configured"
    so these Jira route tests never read this box's integration config."""
    from aiforge_core.actions.sources import confluence, email
    monkeypatch.setattr(confluence.ConfluenceActionsSource, "configured", lambda self: False)
    monkeypatch.setattr(email.EmailActionsSource, "configured", lambda self: False)


def by_src(r) -> dict:
    return {x["source"]: x for x in r["results"]}


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def q(item_id: str) -> str:
    return urllib.parse.quote(item_id, safe="")


def test_scan_list_counts_state(client, fake_jira):
    r = client.post("/api/actions/scan", params={"wait": True}).json()
    assert r["ok"] and by_src(r)["jira"]["count"] == 2

    items = client.get("/api/actions/items").json()
    assert items["total"] == 2
    w = client.get("/api/actions/items", params={"needs_reply": True}).json()["items"]
    assert [x["id"] for x in w] == ["jira:AF-512#7:mention"] and w[0]["waiting_s"] > 0

    c = client.get("/api/actions/counts").json()
    assert c["waiting"]["total"] == 1 and c["jira"]["total"] == 2
    assert c["sections"]["waiting"] == {"Mentions": 1}
    assert c["sections"]["jira"] == {"Assigned to you": 1, "New comments": 1}

    one = client.get("/api/actions/items/" + q("jira:AF-512#7:mention")).json()
    assert one["kind"] == "mention"
    assert client.get("/api/actions/items/" + q("jira:nope:x")).status_code == 404

    sid = q("jira:AF-519:assigned")
    r = client.post(f"/api/actions/items/{sid}/state", json={"action": "done"}).json()
    assert r["ok"] and r["item"]["state"] == "done"
    assert client.get("/api/actions/items").json()["total"] == 1
    assert client.get("/api/actions/items", params={"include_done": True}).json()["total"] == 2
    # A rescan keeps the user's state.
    client.post("/api/actions/scan", params={"wait": True, "source": "jira"})
    assert client.get("/api/actions/items/" + sid).json()["state"] == "done"
    r = client.post(f"/api/actions/items/{sid}/state", json={"action": "undo"}).json()
    assert r["item"]["state"] == "new"
    r = client.post(f"/api/actions/items/{sid}/state",
                    json={"action": "snooze", "until": time.time() + 3600})
    assert r.json()["item"]["state"] == "snoozed"
    assert client.post(f"/api/actions/items/{sid}/state",
                       json={"action": "snooze"}).status_code == 400
    assert client.post("/api/actions/items/" + q("jira:x:y") + "/state",
                       json={"action": "done"}).status_code == 404

    r = client.post("/api/actions/mark-seen", json={"source": "jira"}).json()
    assert r == {"ok": True, "updated": 1}
    assert client.get("/api/actions/counts").json()["jira"]["unread"] == 0


def test_status_and_unknown_source(client, fake_jira):
    st = client.get("/api/actions/status").json()
    j = st["sources"]["jira"]
    assert j["configured"] and not j["connected"] and j["last_scan_at"] is None
    client.post("/api/actions/scan", params={"wait": True})
    st = client.get("/api/actions/status").json()
    assert st["sources"]["jira"]["connected"]
    assert st["sources"]["jira"]["identity"]["display"] == "Mani K"
    assert st["next_scan_at"] and st["interval_s"] == 900
    assert client.post("/api/actions/scan", params={"source": "teams"}).status_code == 404
    assert client.post("/api/actions/mark-seen", json={"source": "teams"}).status_code == 404


def test_scan_background_and_busy(client, fake_jira, monkeypatch):
    from aiforge_core.actions import scanner
    from aiforge_core.runtime import background
    ran = []
    monkeypatch.setattr(background, "spawn", lambda fn, name: ran.append(name) or object())
    assert client.post("/api/actions/scan").json() == {"ok": True, "started": True}
    assert ran == ["actions-scan-now"]
    monkeypatch.setattr(scanner, "busy", lambda: True)
    assert client.post("/api/actions/scan").json()["busy"] is True


def test_settings_get_put(client):
    s = client.get("/api/actions/settings").json()
    assert s["interval_s"] == 900 and s["effective_interval_s"] == 900
    assert s["sources"]["jira"]["projects"] == []
    s = client.put("/api/actions/settings", json={
        "interval_s": 1800, "only_involving_me": False,
        "sources": {"jira": {"projects": ["AF", "OPS"]},
                    "email": {"folders": ["INBOX", " Projects/AIForge", "INBOX"]}}}).json()
    assert s["interval_s"] == 1800 and s["only_involving_me"] is False
    assert s["sources"]["jira"] == {"enabled": True, "projects": ["AF", "OPS"]}
    assert s["sources"]["email"]["folders"] == ["INBOX", "Projects/AIForge"]
    assert client.get("/api/actions/settings").json()["sources"]["jira"]["projects"] == ["AF", "OPS"]


def test_not_configured_jira_is_skipped(client, monkeypatch):
    fj = FakeJira([])
    fj.configured = lambda: False
    monkeypatch.setattr(jira_src, "JiraClient", lambda: fj)
    r = client.post("/api/actions/scan", params={"wait": True}).json()
    assert by_src(r)["jira"] == {"source": "jira", "ok": True, "skipped": "not_configured"}
    assert fj.jql == []
    assert client.get("/api/actions/status").json()["sources"]["jira"]["configured"] is False
