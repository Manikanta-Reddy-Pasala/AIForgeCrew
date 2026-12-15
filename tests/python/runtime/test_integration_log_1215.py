"""Connection log (12-15): every integration request is logged with URL,
status, auth KIND, proxy and TLS mode — never the token — to the logger and
to $AIFORGE_CONFIG_DIR/logs/integrations.log, served by /api/integrations/log."""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.runtime.tools import _http_integration as h
from aiforge_core.runtime.tools import integration_log as il


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/gone"):
            raw = b"<html>Proxy: no such host</html>"
            self.send_response(404)
        elif self.path.startswith("/old"):
            self.send_response(302)
            self.send_header("Location", "/new")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        else:
            raw = json.dumps({"name": "m"}).encode()
            self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AIFORGE_INTEGRATION_LOG", raising=False)
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(k, raising=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


HDR = {"Authorization": "Bearer SUPERSECRETTOKEN", "Accept": "application/json"}


def test_success_and_404_are_logged_without_the_token(base, caplog):
    caplog.set_level(logging.INFO, logger="aiforge.integrations")
    assert h.http_request("GET", base + "/rest/api/2/myself?jql=a", headers=HDR)["ok"]
    r = h.http_request("GET", base + "/gone/rest/api/2/myself", headers=HDR)
    assert r["error"] == "http 404"
    rows = il.tail()
    assert [x["status"] for x in rows] == [404, 200]
    bad = rows[0]
    assert not bad["ok"] and bad["auth"] == "Bearer" and bad["proxy"] == "none"
    assert bad["tls"] == "plain-http" and "Proxy: no such host" in bad["body"]
    raw = il.path().read_text() + caplog.text
    assert "SUPERSECRETTOKEN" not in raw
    assert "/gone/rest/api/2/myself" in caplog.text


def test_redirect_and_transport_error(base):
    h.http_request("GET", base + "/old", headers=HDR)
    assert il.tail()[0]["redirected_to"].endswith("/new")
    h.http_request("GET", "http://127.0.0.1:9/x", headers=HDR, timeout=2)
    e = il.tail()[0]
    assert not e["ok"] and e["status"] is None and e["error"]


def test_query_secrets_masked():
    assert il.safe_url("https://h/x?private_token=abc&q=1") == "https://h/x?private_token=***&q=1"
    assert il.auth_kind({"PRIVATE-TOKEN": "x"}) == "PRIVATE-TOKEN"


def test_proxy_named(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://proxy.corp:3128")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    assert il.proxy_for("https://jira.corp.com/x") == "http://proxy.corp:3128"


def test_route_and_clear(base):
    from aiforge_core.api.routes.integrations import router
    app = FastAPI()
    app.include_router(router)
    c = TestClient(app)
    h.http_request("GET", base + "/gone", headers=HDR)
    got = c.get("/api/integrations/log").json()
    assert got["entries"][0]["status"] == 404 and got["path"].endswith("integrations.log")
    assert c.delete("/api/integrations/log").json()["ok"]
    assert c.get("/api/integrations/log").json()["entries"] == []


def test_file_off(base, monkeypatch):
    monkeypatch.setenv("AIFORGE_INTEGRATION_LOG", "0")
    h.http_request("GET", base + "/x", headers=HDR)
    assert il.tail() == []


def test_shared_host_labelled_by_base_url(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("JIRA_BASE_URL", "https://h.corp/jira")
    monkeypatch.setenv("CONFLUENCE_BASE_URL", "https://h.corp/wiki")
    assert il.integration_of("https://h.corp/wiki/rest/api/user/current") == "confluence"
    assert il.integration_of("https://h.corp/jira/rest/api/2/myself") == "jira"
