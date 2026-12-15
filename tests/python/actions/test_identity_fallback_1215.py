"""Actions identity (12-15): a Jira / Confluence that IS connected must not
show "could not resolve your account" with no reason.

* the real lookup error is kept and shown;
* a refused token fails the source with the server's own words;
* otherwise the scan goes on, with "me" built from the last good lookup, the
  integration's User field, names typed in Scan settings, or the other
  sources' identities — and a warning says which;
* Jira tries /rest/api/2/myself → /rest/api/3/myself → /rest/auth/1/session.
"""
from __future__ import annotations

import sqlite3
import time

import pytest

from aiforge_core.actions import scanner, settings, store
from aiforge_core.actions.model import ActionItem, person
from aiforge_core.actions.sources import Source, register


class Base(Source):
    name = "fake"
    label = "Fake"
    seen: list = []
    ident = None
    fb: dict = {}

    def configured(self):
        return True

    def identity(self):
        v = type(self).ident
        if isinstance(v, Exception):
            raise v
        return v or {"ok": False}

    def fallback_identity(self):
        return dict(type(self).fb)

    def scan(self, since, cursor):
        type(self).seen.append(dict(self.me))
        return [ActionItem(id="fake:1:comment", source="fake", kind="comment",
                           title="t", author=person("A B"),
                           occurred_at=time.time())], {}


def _mk(name, **attrs):
    cls = type(f"S_{name}", (Base,), {"name": name, "label": name.title(),
                                       "seen": [], "fb": {}, **attrs})
    register(cls)
    return cls


@pytest.fixture
def only_fakes():
    from aiforge_core.actions import sources
    sources._load_builtin()
    for name in sources.BUILTIN:
        sources._REGISTRY.pop(name, None)
    yield
    for name in [n for n in list(sources._REGISTRY) if n.startswith("f")]:
        sources._REGISTRY.pop(name, None)


def _st(name):
    return scanner.status()["sources"][name]


def test_refused_token_is_a_clear_source_error(only_fakes):
    a = _mk("fa", ident=RuntimeError("http 401: Unauthorized"))
    r = scanner.scan_one("fa")
    row = r["results"][0]
    assert not row["ok"] and "refused the saved token" in row["error"]
    assert "http 401" in row["error"] and a.seen == []
    assert "http 401" in _st("fa")["last_error"]


def test_other_lookup_error_scans_with_reason_shown(only_fakes):
    a = _mk("fb", ident=RuntimeError("http 404: Not Found"))
    assert scanner.scan_one("fb")["results"][0]["ok"] and len(a.seen) == 1
    st = _st("fb")
    assert st["connected"] and st["last_error"] == ""
    assert "http 404" in st["identity_warning"] and "Who am I" in st["identity_warning"]


def test_fallback_from_integration_user_field(only_fakes):
    a = _mk("fc", ident=RuntimeError("timed out"),
            fb={"ids": ["mani"], "names": ["mani"], "display": "mani"})
    scanner.scan_one("fc")
    assert a.seen[0]["ids"] == ["mani"]
    assert "matching mentions and replies as mani" in _st("fc")["identity_warning"]


def test_fallback_from_typed_names(only_fakes):
    settings.put({"my_handles": ["Mani P", "mani@corp.com", "Mani P"]})
    assert settings.get()["my_handles"] == ["Mani P", "mani@corp.com"]
    a = _mk("fd", ident=RuntimeError("boom"))
    scanner.scan_one("fd")
    me = a.seen[0]
    assert "Mani P" in me["names"] and me["emails"] == ["mani@corp.com"]


def test_fallback_borrows_other_sources_identity(only_fakes):
    _mk("fe", ident={"ok": True, "ids": ["acc-1"], "names": ["Mani P"],
                     "emails": ["m@x.io"], "display": "Mani P"})
    b = _mk("ff", ident=RuntimeError("http 500"))
    scanner.scan_all()
    assert "Mani P" in b.seen[0]["names"] and "m@x.io" in b.seen[0]["emails"]
    # the borrowed identity is NOT cached as ff's own lookup
    assert (store.source_meta("ff").get("identity_via") or "") != "lookup"


def test_stale_cache_kept_when_lookup_fails(only_fakes):
    a = _mk("fg", ident={"ok": True, "ids": ["acc-9"], "display": "Me"})
    scanner.scan_one("fg")
    store.patch_source("fg", identity_at=time.time() - scanner.IDENTITY_TTL_S - 5)
    a.ident = RuntimeError("http 502")
    scanner.scan_one("fg")
    assert a.seen[-1]["ids"] == ["acc-9"]
    assert _st("fg")["identity_warning"] == ""
    assert "http 502" in store.source_meta("fg")["identity_error"]


def test_nothing_known_still_scans(only_fakes):
    a = _mk("fh", ident=RuntimeError("weird"))
    assert scanner.scan_one("fh")["results"][0]["ok"] and a.seen == [{}]
    assert "cannot be told apart" in _st("fh")["identity_warning"]


def test_old_db_gets_new_source_columns(tmp_path, monkeypatch):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sources (name TEXT PRIMARY KEY, cursor TEXT, "
                "last_scan_at REAL, last_ok_at REAL, last_error TEXT NOT NULL "
                "DEFAULT '', last_count INTEGER NOT NULL DEFAULT 0, identity TEXT, "
                "identity_at REAL)")
    con.commit()
    con.close()
    monkeypatch.setenv("AIFORGE_ACTIONS_DB_PATH", str(db))
    store.patch_source("x", identity_warning="w", identity_via="fallback",
                       identity_error="e")
    m = store.source_meta("x")
    assert (m["identity_warning"], m["identity_via"], m["identity_error"]) == \
        ("w", "fallback", "e")


# ── Jira lookup endpoints ────────────────────────────────────────────────
def _jira_client(answers):
    from aiforge_core.actions.sources.jira import JiraClient
    c = JiraClient.__new__(JiraClient)
    calls = []

    def _get(path, params=None):
        calls.append(path)
        v = answers.get(path)
        if isinstance(v, Exception) or v is None:
            raise v or RuntimeError("http 404: Not Found")
        return v
    c._get = _get
    return c, calls


def test_jira_myself_falls_back_to_session_endpoint():
    c, calls = _jira_client({"/rest/auth/1/session": {"name": "mani"}})
    assert c.myself() == {"name": "mani"}
    assert calls == ["/rest/api/2/myself", "/rest/api/3/myself",
                     "/rest/auth/1/session"]


def test_jira_myself_stops_on_refused_token():
    c, calls = _jira_client({"/rest/api/2/myself": RuntimeError("http 401: no")})
    with pytest.raises(RuntimeError, match="http 401"):
        c.myself()
    assert calls == ["/rest/api/2/myself"]


def test_jira_fallback_identity_from_user_field():
    from aiforge_core.actions.sources.jira import JiraActionsSource

    class C:
        def conf_user(self):
            return "mani@corp.com"
    s = JiraActionsSource({}, {}, client=C())
    fb = s.fallback_identity()
    assert fb["emails"] == ["mani@corp.com"] and fb["names"] == []
