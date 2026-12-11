"""An agent-definition webhook carrying its secret header skips the API
token (the route then checks that secret); without it the token applies."""
from aiforge_core.agent_defs.deploy import SECRET_HEADER
from aiforge_core.api._bind_security import _agent_webhook_exempt


def test_exempt_only_with_header_on_exact_run_path():
    h = {SECRET_HEADER: "s3cret"}
    assert _agent_webhook_exempt("/api/agent-defs/add-function/run", h)
    assert not _agent_webhook_exempt("/api/agent-defs/add-function/run", {})
    assert not _agent_webhook_exempt("/api/agent-defs/add-function/run", {SECRET_HEADER: "  "})
    assert not _agent_webhook_exempt("/api/agent-defs/add-function/eval", h)
    assert not _agent_webhook_exempt("/api/agent-defs/a/../tickets/run", h)
    assert not _agent_webhook_exempt("/api/agent-defs/runs/x/events", h)
    assert not _agent_webhook_exempt("/api/tickets", h)


def test_middleware_lets_header_through_to_the_route(monkeypatch):
    from fastapi.testclient import TestClient
    from aiforge_core.api import api as api_mod
    monkeypatch.setenv("AIFORGE_API_TOKEN", "tok")
    monkeypatch.setenv("AIFORGE_TRUST_LOOPBACK", "0")
    c = TestClient(api_mod.app)
    # no token, no header -> the token middleware refuses
    r = c.post("/api/agent-defs/nope/run", json={})
    assert r.status_code == 401
    # no token, header present -> reaches the route (unknown agent / bad secret,
    # never 401 from the middleware)
    r = c.post("/api/agent-defs/nope/run", json={}, headers={SECRET_HEADER: "x"})
    assert r.status_code != 401
