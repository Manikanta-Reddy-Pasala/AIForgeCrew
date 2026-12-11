"""Settings routes + config/state persistence + the webhook path's auth
exemption + the narrow egress allowance the writeback uses."""
from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.api.routes import triggers as tr
from aiforge_core.triggers import config, state
from tests.python.triggers import fakes


@pytest.fixture
def client(env):
    app = FastAPI()
    app.include_router(tr.router)
    return TestClient(app)


def test_defaults_every_source_off(env):
    for s in ("jira", "gitlab", "github"):
        c = config.get(s)
        assert c["enabled"] is False and c["label"] == "aiforge"
        assert c["keyword"] == "@aiforge" and c["projects"] == []
        assert c["transitions"]["enabled"] is False
        assert not config.active(s)


def test_get_masks_the_secret(client):
    client.put("/api/integrations/triggers/jira", json={
        "enabled": True, "projects": "ENG, OPS", "webhook_secret": "abc"})
    body = client.get("/api/integrations/triggers").json()
    j = body["sources"]["jira"]
    assert j["has_webhook_secret"] is True and "webhook_secret" not in j
    assert j["projects"] == ["ENG", "OPS"]
    assert "abc" not in json.dumps(body)
    assert body["webhook_paths"]["jira"] == "/api/triggers/jira"


def test_resaving_without_secret_keeps_it(client):
    client.put("/api/integrations/triggers/gitlab", json={"webhook_secret": "keep-me"})
    client.put("/api/integrations/triggers/gitlab", json={"label": "bot", "webhook_secret": ""})
    assert config.get("gitlab")["webhook_secret"] == "keep-me"
    assert config.get("gitlab")["label"] == "bot"


def test_interval_is_clamped_and_transitions_merge(client):
    client.put("/api/integrations/triggers/jira", json={
        "interval_s": 1, "transitions": {"enabled": True, "done": "Done"}})
    client.put("/api/integrations/triggers/jira", json={"transitions": {"started": "Go"}})
    c = config.get("jira")
    assert c["interval_s"] == 15
    assert c["transitions"] == {"enabled": True, "started": "Go", "pr": "",
                                "blocked": "", "done": "Done"}


def test_github_token_saved_write_only(client, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    r = client.put("/api/integrations/triggers/github", json={"github_token": " t0k "})
    assert r.status_code == 200
    body = client.get("/api/integrations/triggers").json()
    assert body["github"]["has_token"] is True
    assert "t0k" not in json.dumps(body)


def test_unknown_source_404(client):
    assert client.put("/api/integrations/triggers/trello", json={}).status_code == 404
    assert client.post("/api/triggers/trello", content=b"{}").status_code == 404


def test_test_connection_reports_projects(client, wire):
    f = wire(fakes.FakeJira())
    f.add_issue("ENG-1")
    client.put("/api/integrations/triggers/jira", json={"enabled": True,
                                                        "projects": ["ENG", "NOPE"]})
    r = client.post("/api/integrations/triggers/jira/test").json()
    assert r["user"] == "AIForge Bot"
    assert {p["project"]: p["ok"] for p in r["projects"]} == {"ENG": True, "NOPE": False}
    assert r["ok"] is False and "NOPE" in r["error"]


def test_poll_now_route(client, wire):
    f = wire(fakes.FakeGithub())
    f.add_issue("acme/app", 1, labels=["aiforge"])
    client.put("/api/integrations/triggers/github", json={"enabled": True,
                                                          "projects": ["acme/app"]})
    r = client.post("/api/integrations/triggers/github/poll").json()
    assert r["ok"] and r["created"] == 1


def test_webhook_route_end_to_end(client, wire):
    f = wire(fakes.FakeGithub())
    f.add_issue("acme/app", 1, labels=["aiforge"])
    client.put("/api/integrations/triggers/github", json={
        "enabled": True, "projects": ["acme/app"], "webhook_secret": "whs"})
    raw = json.dumps({"issue": {"number": 1}, "repository": {"full_name": "acme/app"},
                      "sender": {"login": "alice"}}).encode()
    sig = "sha256=" + hmac.new(b"whs", raw, hashlib.sha256).hexdigest()
    r = client.post("/api/triggers/github", content=raw,
                    headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": sig})
    assert r.status_code == 202
    r = client.post("/api/triggers/github", content=raw,
                    headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": "sha256=00"})
    assert r.status_code == 401


def test_webhook_paths_exempt_from_api_token_exactly():
    from aiforge_core.api._bind_security import _auth_exempt
    for s in ("jira", "gitlab", "github"):
        assert _auth_exempt(f"/api/triggers/{s}")
    assert not _auth_exempt("/api/triggers/jira/../tickets")
    assert not _auth_exempt("/api/triggers/other")
    assert not _auth_exempt("/api/integrations/triggers")
    assert not _auth_exempt("/api/integrations/triggers/jira/poll")


def test_state_persists_and_survives_corruption(env, tmp_path):
    state.patch_source("jira", {"cursor": "2026-12-11T10:00:00+00:00"})
    state.link("JI-x", "jira")
    assert state.source("jira")["cursor"].startswith("2026-12-11")
    assert state.linked() == {"JI-x": "jira"}
    p = tmp_path / "triggers_state.json"
    assert p.exists()
    p.write_text("{broken")
    assert state.source("jira") == {}
    assert (tmp_path / "triggers_state.corrupt").exists()
    state.unlink("JI-x")


def test_register_periodic_respects_global_switch(env, monkeypatch):
    from aiforge_core.runtime import periodic
    from aiforge_core.triggers import service
    calls = []
    monkeypatch.setattr(periodic, "register", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(periodic, "start", lambda: None)
    monkeypatch.setenv("AIFORGE_TRIGGERS", "0")
    assert service.register_periodic() is False and calls == []
    monkeypatch.delenv("AIFORGE_TRIGGERS")
    assert service.register_periodic() is True
    assert calls[0][0][0] == "assign-to-agent-triggers"


# ── egress: the writeback's narrow allowance ──────────────────────────────
def test_system_write_lifts_only_the_attendance_check(monkeypatch):
    from aiforge_core.net import egress
    monkeypatch.delenv("AIFORGE_UNATTENDED_WRITES", raising=False)
    monkeypatch.setattr(egress, "attended", lambda: False)
    local = "http://localhost:9/rest/api/2/issue/X/comment"
    assert egress.allow("integration", local, method="POST")["error"] == "unattended_write_refused"
    with egress.system_write("test"):
        assert egress.allow("integration", local, method="POST") is None
        # Still not for mail, uploads, or a host that is not a writable integration.
        assert egress.allow("email", local, method="POST") is not None
        assert egress.allow("integration", local, method="POST", upload=True) is not None
        r = egress.allow("integration", "https://example.com/x", method="POST")
        assert r and r["error"] == "host_not_writable"
    assert egress.allow("integration", local, method="POST")["error"] == "unattended_write_refused"


def test_system_write_is_thread_local(monkeypatch):
    import threading

    from aiforge_core.net import egress
    monkeypatch.delenv("AIFORGE_UNATTENDED_WRITES", raising=False)
    monkeypatch.setattr(egress, "attended", lambda: False)
    out = {}
    with egress.system_write("test"):
        th = threading.Thread(target=lambda: out.setdefault(
            "r", egress.allow("integration", "http://localhost:9/x", method="POST")))
        th.start()
        th.join()
    assert out["r"]["error"] == "unattended_write_refused"


def test_trigger_writes_go_through_system_write(monkeypatch):
    from aiforge_core.net import egress
    from aiforge_core.triggers import http
    seen = {}
    monkeypatch.setattr(http, "transport", lambda m, u, **k: seen.setdefault(
        m, egress._system_write_active("integration")) or {"ok": True, "data": {}})
    http.request("POST", "http://localhost:9", "/x", headers={})
    http.request("GET", "http://localhost:9", "/y", headers={})
    assert seen == {"POST": True, "GET": False}
