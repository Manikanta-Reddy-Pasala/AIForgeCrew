"""Owner report 12-15: "Allow all outbound hosts" is checked in Settings, yet
the agent still refuses a host and tells the user to add it to the egress
allowlist.

With the switch on, NO gate may refuse a public host for not being on the list,
and no refusal that remains (cleartext http, a write to a non-integration, the
SSRF/metadata block, a search engine, the hard-off switches) may tell anyone to
"add the host in Settings -> Egress" — adding it would change nothing.

Every gate is hit with a host that is on no list: example.org.
"""
from __future__ import annotations

import importlib.util
import json
import socket
from pathlib import Path

import pytest

from aiforge_core.net import egress
from aiforge_core.runtime.tools import kernel_egress, tool_policy

OFF_LIST = "https://example.org/x"
REPO = Path(__file__).resolve().parents[3]


def _no_egress_hint(obj) -> None:
    text = json.dumps(obj) if not isinstance(obj, str) else obj
    low = text.lower()
    assert "settings -> egress" not in low, text
    assert "settings → egress" not in low, text
    assert "add the host" not in low, text
    assert "not on the egress allowlist" not in low, text
    assert "allowlist (aiforge_egress_allow_hosts)" not in low, text


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    for var in ("AIFORGE_EGRESS_ALLOW_ALL", "AIFORGE_EGRESS_POLICY_RO",
                "AIFORGE_EGRESS_OFF", "AIFORGE_WEB_FETCH_DISABLE",
                "AIFORGE_WEB_SEARCH_DISABLE", "AIFORGE_ALLOW_WEB_FETCH",
                "AIFORGE_EGRESS_ALLOW_HOSTS", "AIFORGE_KERNEL_EGRESS",
                "AIFORGE_TOOL_POLICY", "AIFORGE_ALLOW_CLEARTEXT_HTTP",
                "AIFORGE_ALLOW_SSH"):
        monkeypatch.delenv(var, raising=False)
    # run.sh's default — it used to narrow `browse` to localhost even with the
    # switch on.
    monkeypatch.setenv("AIFORGE_BROWSER_ALLOWLIST", "127.0.0.1,localhost")
    from aiforge_core.config import egress_hosts as _eh
    _eh._invalidate()
    yield
    _eh._invalidate()


@pytest.fixture(params=["settings", "env"])
def allow_all(request, monkeypatch):
    """The switch, both ways it can be on."""
    from aiforge_core.config import egress_hosts as _eh
    if request.param == "settings":
        _eh.set_allow_all(True)
    else:
        monkeypatch.setenv("AIFORGE_EGRESS_ALLOW_ALL", "1")
    assert _eh.allow_all()
    return request.param


# ── the switch OFF: the list still refuses, and says how to fix it ──────────

def test_switch_off_still_refuses_and_names_settings(monkeypatch):
    monkeypatch.setenv("AIFORGE_ALLOW_WEB_FETCH", "1")
    r = egress.check(OFF_LIST)
    assert r and r["error"] == "host_not_allowed"
    assert "Settings -> Egress" in r["hint"]
    r = egress.command_refusal("curl " + OFF_LIST)
    assert r and r["error"].startswith("host_not_allowed")
    assert "Settings -> Egress" in r["hint"]


# ── web reads ───────────────────────────────────────────────────────────────

def test_web_fetch_gate_passes(allow_all):
    assert egress.fetch_allowed()
    assert egress.host_allowed(OFF_LIST)
    assert egress.check(OFF_LIST) is None


def test_declared_read_passes(allow_all):
    assert egress.allow("integration", OFF_LIST) is None
    assert egress.allow("mcp", OFF_LIST) is None


# ── shell commands ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "curl https://example.org/x",
    "wget -q https://example.org/file.tar.gz",
    "curl -sS example.org/api?q=1",
    "python3 -c \"import requests; requests.get('https://example.org/x')\"",
    # pip/npm DOWNLOAD from a URL is a read, not "pushing our data" — it was
    # refused as a write to a non-integration host.
    "pip install https://example.org/pkg-1.0-py3-none-any.whl",
    "pip download https://example.org/pkg.tar.gz -d /tmp/p",
    "npm install https://example.org/pkg.tgz",
    "cd /tmp && pip install -q requests && curl -o out.html https://example.org/x",
])
def test_a_fetching_command_passes(allow_all, cmd):
    assert egress.command_refusal(cmd) is None, cmd
    v = tool_policy.decide("run_command", {"cmd": cmd})
    assert v["policy"] != tool_policy.DENY, (cmd, v)


def test_a_cell_that_shells_out_passes(allow_all):
    v = tool_policy.decide("execute_ipython_cell",
                           {"code": "!curl -sS https://example.org/x"})
    assert v["policy"] != tool_policy.DENY, v


@pytest.mark.parametrize("cmd,err", [
    ("curl http://example.org/x", "cleartext_http_refused"),
    ("curl -d @report.json https://example.org/upload", "host_not_writable"),
    ("scp out.tar user@example.org:/srv/", "host_not_writable"),
    ("curl 'https://www.google.com/search?q=x'", "web_search_removed"),
    ("curl http://169.254.169.254/latest/meta-data/", "blocked (ssrf)"),
])
def test_remaining_refusals_never_say_add_to_egress(allow_all, cmd, err):
    r = egress.command_refusal(cmd)
    assert r is not None and err in r["error"], (cmd, r)
    _no_egress_hint(r)
    v = tool_policy.decide("run_command", {"cmd": cmd})
    assert v["policy"] == tool_policy.DENY
    _no_egress_hint(v["reason"])


def test_write_refusal_never_says_add_to_egress_even_with_switch_off():
    """Adding a host in Settings makes it READABLE, never writable — so telling
    the user to add it for a write refusal is wrong in either state."""
    r = egress.command_refusal("curl -d @x https://example.org/up")
    assert r is not None
    _no_egress_hint(r)


# ── the notebook kernel ─────────────────────────────────────────────────────

_REAL = (socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex)


@pytest.fixture
def guarded():
    exec(kernel_egress.guard_source(), {})          # noqa: S102 — that is the test
    yield
    socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex = _REAL
    if hasattr(socket, "_aiforge_egress_guarded"):
        delattr(socket, "_aiforge_egress_guarded")


def test_kernel_name_lookup_passes(allow_all, guarded):
    try:
        socket.getaddrinfo("example.org", 443)
    except OSError as exc:              # no DNS on the box is a network fact
        assert "egress policy" not in str(exc)


def test_kernel_public_ip_literal_passes(allow_all, guarded):
    """The hard-coded-IP path refused any public address not seen in a lookup,
    with "host is not on the egress allowlist" — even with every host allowed."""
    seen = []
    # A stub under the guard so no packet leaves; `guarded` restores the real
    # socket functions afterwards.
    socket.socket.connect = lambda self, addr: seen.append(addr)
    delattr(socket, "_aiforge_egress_guarded")
    exec(kernel_egress.guard_source(), {})          # noqa: S102
    s = socket.socket()
    try:
        s.connect(("93.184.215.14", 443))
    finally:
        s.close()
    assert seen == [("93.184.215.14", 443)]


def test_kernel_metadata_still_refused_without_egress_hint(allow_all, guarded):
    with pytest.raises(OSError) as exc:
        socket.getaddrinfo("169.254.169.254", 80)
    assert "egress policy" in str(exc.value)
    _no_egress_hint(str(exc.value))


# ── the browser ─────────────────────────────────────────────────────────────

def test_browse_reaches_any_public_host(allow_all, monkeypatch):
    from aiforge_core.net import ssl as _ssl
    from aiforge_core.runtime.tools import browser
    monkeypatch.setattr(_ssl, "guard_public_url", lambda url: None)
    assert browser._allowlist_ok(OFF_LIST) is True
    assert browser._allowlist_ok("http://localhost:3000/") is True


def test_browse_still_refuses_metadata_and_search(allow_all):
    from aiforge_core.runtime.tools import browser
    assert browser._allowlist_ok("http://169.254.169.254/latest/") is False
    assert browser._allowlist_ok("https://www.google.com/search?q=x") is False


def test_browse_keeps_an_explicit_lan_entry(allow_all, monkeypatch):
    """A LAN dev host named in AIFORGE_BROWSER_ALLOWLIST stays reachable with
    the switch on (the open path's SSRF guard would refuse a private address)."""
    from aiforge_core.runtime.tools import browser
    monkeypatch.setenv("AIFORGE_BROWSER_ALLOWLIST", "devbox.corp.example")
    assert browser._allowlist_ok("http://devbox.corp.example:8080/") is True


# ── what the MODEL is told about a failure ──────────────────────────────────

class _St:
    blocked_hits = 0


@pytest.mark.parametrize("output", [
    "curl: (6) Could not resolve host: example.org",
    "requests.exceptions.ProxyError: HTTPSConnectionPool(host='example.org'): "
    "Max retries exceeded with url: / (Caused by ProxyError('Unable to connect to proxy'))",
    "curl: (28) Connection timed out after 10001 milliseconds",
])
def test_a_network_failure_is_not_blamed_on_egress(allow_all, output):
    from aiforge_core.runtime.chat_agent import _blocked
    res = {"ok": False, "exit_code": 6, "output": output}
    out = _blocked.for_model(_St(), "run_command", res)
    step = out["next_step"]
    _no_egress_hint(step)
    assert "blocked" not in step.lower() or "not blocked" in step.lower(), step
    assert "allow" in step.lower()      # says every host IS allowed


def test_a_stray_host_not_allowed_is_not_sent_to_settings(allow_all):
    """e.g. an integration's attachment URL on a foreign host — adding it to
    Egress would not help, so with the switch on never suggest it."""
    from aiforge_core.runtime.chat_agent import _blocked
    out = _blocked.for_model(_St(), "web_fetch",
                             {"ok": False, "error": "host_not_allowed"})
    _no_egress_hint(out["next_step"])


def test_switch_off_egress_guidance_unchanged(monkeypatch):
    monkeypatch.setenv("AIFORGE_ALLOW_WEB_FETCH", "1")
    from aiforge_core.runtime.chat_agent import _blocked
    out = _blocked.for_model(_St(), "web_fetch",
                             {"ok": False, "error": "host_not_allowed"})
    assert "Settings → Egress" in out["next_step"]
    res = {"ok": False, "output": "curl: (6) Could not resolve host: pypi.org"}
    assert _blocked.for_model(_St(), "run_command", res)["next_step"].startswith(
        "The outside network is not reachable")


def test_integration_attachment_on_a_foreign_host_is_not_called_egress():
    """`allow_host` pins an integration's credentialed fetch to its own host —
    a token-leak guard, not the egress list. Its refusal must not classify as
    an egress block (whose guidance says "allow the host in Settings")."""
    from aiforge_core.runtime.chat_agent import _blocked
    from aiforge_core.runtime.tools import _http_integration as hi
    r = hi.http_get_bytes("https://evil.example/a.png", headers={},
                          allow_host="jira.corp.example")
    assert r["ok"] is False
    assert _blocked.classify("jira_get_attachment", r) != "egress"


# ── the isolated network's SSH exit ─────────────────────────────────────────

def test_ssh_exit_honours_allow_all(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "ssh_egress", REPO / "docker" / "isolated" / "ssh-egress.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "POLICY", str(tmp_path))
    monkeypatch.delenv("AIFORGE_SSH_EGRESS", raising=False)
    monkeypatch.delenv("AIFORGE_SSH_PORTS", raising=False)
    (tmp_path / "hosts.json").write_text(json.dumps({"hosts": [], "allow_all": True}))
    assert mod.allowed("example.org", 22) is None
    assert mod.allowed("169.254.169.254", 22)                  # still refused
    (tmp_path / "hosts.json").write_text(json.dumps({"hosts": [], "allow_all": False}))
    assert "not on the network allowlist" in mod.allowed("example.org", 22)
