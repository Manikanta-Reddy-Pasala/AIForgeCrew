"""Test connection answering 404 (12-15): the result names the URL tried and
says it is not a token problem; a proxy in AIForge's environment is named."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aiforge_core.api.routes import integrations as r
from aiforge_core.config import integrations


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        raw = b"<html>Not Found</html>"
        self.send_response(404)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
              "JIRA_BASE_URL", "JIRA_TOKEN", "GITLAB_BASE_URL", "GITLAB_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.mark.parametrize("name,path", [("jira", "/rest/api/2/myself"),
                                       ("gitlab", "/api/v4/user")])
def test_404_names_url_and_not_token(base, name, path):
    integrations.set_(name, {"base_url": base + "/x", "token": "t"})
    out = getattr(r, f"integrations_{name}_test")()
    assert out["error"].startswith("http 404")
    assert out["url"] == base + "/x" + path
    assert "not a token problem" in out["hint"] and "Base URL path" in out["hint"]
    assert "proxy" not in out["hint"].split("Likely:")[1].split(";")[0]


def test_404_names_the_proxy(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://proxy.corp:3128")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    res = r._explain_404({"error": "http 404", "base_url": "https://jira.corp.com"}, "jira")
    assert "proxy.corp:3128" in res["hint"] and "NO_PROXY" in res["hint"]
    monkeypatch.setenv("no_proxy", "jira.corp.com")
    res = r._explain_404({"error": "http 404", "base_url": "https://jira.corp.com"}, "jira")
    assert "proxy.corp" not in res["hint"]


def test_other_errors_untouched():
    out = r._friendly({"ok": False, "error": "http 401"}, "jira")
    assert "url" not in out and "hint" not in out
