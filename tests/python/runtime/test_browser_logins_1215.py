"""Saved browser logins (12-15): opt-in, 0600 in the security folder,
filtered to the named sites, merged across runs, forgotten on demand and when
switched off; the browse tool loads them into a new context and saves after
a page action."""
from __future__ import annotations

import json
import os
import stat

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.runtime.tools import browser_logins as bl


@pytest.fixture(autouse=True)
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AIFORGE_BROWSER_KEEP_LOGINS", raising=False)
    return tmp_path


def _cookie(domain, name="sid", value="v"):
    return {"name": name, "value": value, "domain": domain, "path": "/",
            "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax"}


class Ctx:
    def __init__(self, state):
        self.state = state

    def storage_state(self):
        return self.state


def test_off_by_default_and_saves_nothing():
    assert bl.settings() == {"keep_logins": False, "sites": []}
    assert bl.save_from(Ctx({"cookies": [_cookie("a.io")], "origins": []})) is False
    assert bl.load_state() is None and bl.saved_sites() == []


def test_save_merge_load_and_file_mode():
    bl.save_settings(keep_logins=True)
    bl.save_from(Ctx({"cookies": [_cookie("jira.corp.com")], "origins": []}))
    bl.save_from(Ctx({"cookies": [_cookie(".portal.io", value="2")],
                      "origins": [{"origin": "https://portal.io", "localStorage": []}]}))
    st = bl.load_state()
    assert {c["domain"] for c in st["cookies"]} == {"jira.corp.com", ".portal.io"}
    assert st["origins"][0]["origin"] == "https://portal.io"
    p = bl._dir() / bl._STATE
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert bl.saved_sites() == ["jira.corp.com", "portal.io"]


def test_site_filter_on_save_load_and_prune():
    bl.save_settings(keep_logins=True)
    bl.save_from(Ctx({"cookies": [_cookie("jira.corp.com"), _cookie("evil.io")], "origins": []}))
    bl.save_settings(sites=["https://corp.com/x", "corp.com"])
    assert bl.settings()["sites"] == ["corp.com"]
    assert bl.saved_sites() == ["jira.corp.com"]          # pruned on save
    bl.save_from(Ctx({"cookies": [_cookie("notcorp.com")], "origins": []}))
    assert bl.saved_sites() == ["jira.corp.com"]          # not a subdomain


def test_forget_and_turning_off_forgets():
    bl.save_settings(keep_logins=True)
    bl.save_from(Ctx({"cookies": [_cookie("a.io"), _cookie("b.io")], "origins": []}))
    assert bl.forget() == 2 and bl.saved_sites() == []
    bl.save_from(Ctx({"cookies": [_cookie("a.io")], "origins": []}))
    bl.save_settings(keep_logins=False)
    assert bl.saved_sites() == [] and not bl.enabled()


def test_env_wins(monkeypatch):
    bl.save_settings(keep_logins=True)
    monkeypatch.setenv("AIFORGE_BROWSER_KEEP_LOGINS", "0")
    assert not bl.enabled() and bl.status()["env_managed"]


def test_routes():
    from aiforge_core.api.routes.runtime_tls import router
    app = FastAPI()
    app.include_router(router)
    c = TestClient(app)
    assert c.get("/api/runtime/browser-logins").json()["keep_logins"] is False
    r = c.put("/api/runtime/browser-logins", json={"keep_logins": True, "sites": ["a.io"]}).json()
    assert r["ok"] and r["enabled"] and r["sites"] == ["a.io"]
    bl.save_from(Ctx({"cookies": [_cookie("a.io")], "origins": []}))
    r = c.post("/api/runtime/browser-logins/forget").json()
    assert r["forgotten"] == 1 and r["saved_sites"] == []


def test_browse_loads_and_saves(monkeypatch):
    """The browse tool passes saved state to new_context and saves after goto."""
    from aiforge_core.runtime.tools import browser as br
    bl.save_settings(keep_logins=True)
    bl.save_from(Ctx({"cookies": [_cookie("a.io")], "origins": []}))
    seen = {}

    class Page:
        def on(self, *a, **k):
            pass

    class FakeCtx(Ctx):
        def new_page(self):
            return Page()

        def close(self):
            pass

    class Browser:
        def new_context(self, **kw):
            seen["kw"] = kw
            return FakeCtx({"cookies": [_cookie("b.io")], "origins": []})

    class Proxy:
        port, username, password = 1, "u", "p"

        def stop(self):
            pass

    monkeypatch.setattr(br, "_pw_handle", object())
    monkeypatch.setattr(br, "_browser", Browser())
    monkeypatch.setattr(br, "_start_proxy", lambda run_id: Proxy())
    monkeypatch.setattr(br, "_playwright_available", lambda: True)
    monkeypatch.setattr(br, "_allowlist_ok", lambda url: True)
    monkeypatch.setitem(br._BROWSE_COMMANDS, "goto",
                        (("url",), "missing_url", lambda page, args: {"ok": True}))
    monkeypatch.setattr(br, "_teardown_globals", lambda: None)
    assert br.browse("goto", url="https://b.io", _run_id="t-logins")["ok"]
    assert [c["domain"] for c in seen["kw"]["storage_state"]["cookies"]] == ["a.io"]
    assert bl.saved_sites() == ["a.io", "b.io"]
    br.destroy_context("t-logins")
