"""Shared fixtures: a real SQLite ticket store in a temp dir, an in-memory
integrations store, tracker credentials in the env, and the fake trackers wired
into the trigger HTTP seam (so nothing can reach a real tracker)."""
from __future__ import annotations

import pytest

from tests.python.triggers import fakes


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AIFORGE_TICKET_FILES_DIR", str(tmp_path / "ticket-files"))
    monkeypatch.delenv("AIFORGE_TRIGGERS", raising=False)
    monkeypatch.delenv("AIFORGE_JIRA_CLOUD", raising=False)
    for var in ("JIRA_BASE_URL", "JIRA_TOKEN", "JIRA_USER", "GITLAB_BASE_URL",
                "GITLAB_TOKEN", "GITLAB_OAUTH", "GITHUB_TOKEN", "GH_TOKEN",
                "GITHUB_API_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("JIRA_BASE_URL", fakes.JIRA)
    monkeypatch.setenv("JIRA_TOKEN", "jira-token")
    monkeypatch.setenv("GITLAB_BASE_URL", fakes.GITLAB)
    monkeypatch.setenv("GITLAB_TOKEN", "gl-token")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    monkeypatch.setenv("GITHUB_API_URL", fakes.GITHUB)

    # Integrations store in memory (no file, no egress cache refresh).
    from aiforge_core.config import integrations
    rows: dict = {}

    def _set(name, cfg):
        cur = rows.setdefault(name, {})
        cur.update({k: v for k, v in cfg.items() if v is not None})
        return cur
    monkeypatch.setattr(integrations, "get", lambda name: dict(rows.get(name) or {}))
    monkeypatch.setattr(integrations, "set_", _set)
    monkeypatch.setattr(integrations, "load_all", lambda: dict(rows))

    # Real ticket store on a temp SQLite db.
    from aiforge_core.tickets import backend_factory
    from aiforge_core.tickets.backends.sqlite_backend import SqliteBackend
    be = SqliteBackend(str(tmp_path / "tickets.db"))
    be.ensure_schema()
    monkeypatch.setattr(backend_factory, "_BACKEND", be)

    # Trust answers are cached per process; every test starts clean.
    from aiforge_core.triggers import trust
    trust.clear()

    # Webhook work runs inline.
    from aiforge_core.triggers import service
    monkeypatch.setattr(service, "_spawn", lambda fn, name: fn())
    yield rows
    backend_factory.reset_backend_for_tests()


@pytest.fixture
def wire(monkeypatch):
    """``wire(fake, ...)`` routes the trigger HTTP seam to the fakes by base
    URL; any other URL fails the test. Attachment downloads on a fake's host
    return a few bytes; any other host is refused like the real helper does."""
    import urllib.parse

    from aiforge_core.triggers import http

    def _wire(*fs):
        def transport(method, url, *, headers, body=None, context=None, timeout=20):
            for f in fs:
                if url.startswith(f.base):
                    return f(method, url, headers=headers, body=body)
            raise AssertionError(f"unexpected HTTP {method} {url}")

        def get_bytes(url, *, headers, context=None, allow_host=None, cap=0):
            host = urllib.parse.urlsplit(url).hostname
            if allow_host and host != allow_host:
                return {"ok": False, "error": "host_not_allowed"}
            return {"ok": True, "bytes": b"PNGDATA"}
        monkeypatch.setattr(http, "transport", transport)
        monkeypatch.setattr(http, "bytes_transport", get_bytes)
        return fs[0] if len(fs) == 1 else fs
    return _wire
