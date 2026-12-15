"""Scanner: not-configured / disabled skip, per-source error isolation,
cursor + overlap window, the no-overlap lock, the periodic tick."""
from __future__ import annotations

import threading
import time

import pytest

from aiforge_core.actions import scanner, settings, store
from aiforge_core.actions.model import ActionItem, person
from aiforge_core.actions.sources import Source, register


class Fake(Source):
    name = "fake"
    default_settings = {"enabled": True, "things": []}
    calls: list = []
    ok = True
    is_configured = True
    gate: "threading.Event | None" = None

    def configured(self):
        return type(self).is_configured

    def identity(self):
        return {"ok": True, "ids": ["me"], "display": "Me"}

    def scan(self, since, cursor):
        type(self).calls.append((since, cursor, dict(self.me)))
        if type(self).gate is not None:
            type(self).gate.wait(5)
        if not type(self).ok:
            raise RuntimeError("boom")
        n = (cursor or {}).get("n", 0) + 1
        return [ActionItem(id=f"fake:{n}:comment", source="fake", kind="comment",
                           title=f"t{n}", author=person("A B"),
                           occurred_at=time.time())], {"n": n}


@pytest.fixture
def fake():
    cls = type("FakeSrc", (Fake,), {"calls": [], "ok": True, "is_configured": True,
                                    "gate": None, "name": "fake"})
    register(cls)
    # Only fakes: the real built-in sources (Jira, Confluence, Email) must not
    # be scanned here (they would read this box's integration config).
    from aiforge_core.actions import sources
    sources._load_builtin()
    for name in sources.BUILTIN:
        sources._REGISTRY.pop(name, None)
    return cls


def by_src(r) -> dict:
    """scan result rows keyed by source (assert on the sources a test cares about)."""
    return {x["source"]: x for x in r["results"]}


def make(name, **attrs):
    cls = type(f"S_{name}", (Fake,), {"calls": [], "ok": True, "is_configured": True,
                                      "gate": None, "name": name, **attrs})
    register(cls)
    return cls


def test_first_scan_uses_lookback_then_overlap(fake):
    t0 = time.time()
    r = scanner.scan_all()
    assert r["ok"] and by_src(r)["fake"]["count"] == 1
    since, cursor, me = fake.calls[0]
    assert cursor is None and me["ids"] == ["me"]
    assert abs(since - (t0 - 7 * 86400)) < 5
    scanner.scan_all()
    since2, cursor2, _ = fake.calls[1]
    assert cursor2 == {"n": 1}
    last_ok = store.source_meta("fake")["last_ok_at"]
    assert since2 == pytest.approx(last_ok - scanner.OVERLAP_S, abs=10)


def test_not_configured_and_disabled_are_never_scanned(fake):
    off = make("off", is_configured=False)
    scanner.scan_all()
    assert off.calls == []
    settings.put({"sources": {"fake": {"enabled": False}}})
    r = scanner.scan_all()
    res = by_src(r)
    assert res["fake"].get("skipped") == "disabled"
    assert res["off"].get("skipped") == "not_configured"
    assert len(fake.calls) == 1


def test_error_isolation_keeps_cursor_and_records_error(fake):
    bad = make("bad", ok=False)
    scanner.scan_all()
    r = scanner.scan_all()
    res = by_src(r)
    assert res["fake"]["ok"] and not res["bad"]["ok"] and "boom" in res["bad"]["error"]
    assert not r["ok"]
    assert store.source_meta("bad")["last_error"] == "boom"
    assert store.source_meta("bad")["last_ok_at"] is None
    assert bad.calls[1][1] is None                  # cursor unchanged
    assert store.list_items(source="fake")["total"] == 2
    st = scanner.status()["sources"]
    assert st["bad"]["connected"] is False and st["fake"]["connected"] is True


def test_two_scans_never_overlap(fake):
    fake.gate = threading.Event()
    t = threading.Thread(target=scanner.scan_all)
    t.start()
    for _ in range(200):
        if fake.calls:
            break
        time.sleep(0.01)
    assert scanner.busy()
    assert scanner.scan_all() == {"ok": False, "busy": True,
                                  "error": "a scan is already running"}
    assert scanner.tick() is None
    fake.gate.set()
    t.join(5)
    assert not scanner.busy() and len(fake.calls) == 1


def test_tick_respects_interval_and_off(fake, monkeypatch):
    assert scanner.tick()["ok"]                      # never scanned → due
    assert scanner.tick() is None                    # within interval
    store.patch_source("_all", last_scan_at=time.time() - 16 * 60)
    assert scanner.tick() is not None
    monkeypatch.setenv("AIFORGE_ACTIONS_SCAN_S", "0")
    store.patch_source("_all", last_scan_at=time.time() - 99 * 60)
    assert scanner.tick() is None
    assert scanner.next_scan_at() is None
    assert len(fake.calls) == 2


def test_scan_one_and_unknown(fake):
    other = make("other")
    r = scanner.scan_one("other")
    assert [x["source"] for x in r["results"]] == ["other"] and other.calls
    assert fake.calls == []
    with pytest.raises(KeyError):
        scanner.scan_one("nope")


def test_identity_lookup_failure_still_scans_and_warns(fake):
    # A connected source whose "who am I" endpoint fails must still load
    # items (the server-side queries use currentUser()); the reason shows.
    fake.identity = lambda self: {"ok": False}
    r = scanner.scan_all()
    assert by_src(r)["fake"]["ok"] and len(fake.calls) == 1
    f = scanner.status()["sources"]["fake"]
    assert f["connected"] and f["last_error"] == ""
    assert "without a user id" in f["identity_warning"]


def test_status_shape(fake):
    scanner.scan_all()
    st = scanner.status()
    f = st["sources"]["fake"]
    assert f["configured"] and f["enabled"] and f["connected"] and f["last_count"] == 1
    assert f["identity"]["display"] == "Me"
    assert st["interval_s"] == 900 and st["next_scan_at"] >= st["last_scan_at"]


def test_register_periodic(monkeypatch):
    from aiforge_core.runtime import periodic
    got = {}
    monkeypatch.setattr(periodic, "register", lambda name, fn, **kw: got.update(name=name, fn=fn, **kw))
    monkeypatch.setattr(periodic, "start", lambda: got.update(started=True))
    assert scanner.register_periodic()
    assert got["name"] == "actions-scan" and got["fn"] is scanner.tick
    assert got["every_s"] == 60 and got["started"]


def test_settings_merge_clamp_and_env(monkeypatch):
    s = settings.get()
    assert s["interval_s"] == 900 and s["only_involving_me"] is True
    assert s["sources"]["jira"] == {"enabled": True, "projects": []}
    settings.put({"interval_s": 5, "sources": {"jira": {"projects": "AF, OPS,AF"}}})
    settings.put({"sources": {"jira": {"enabled": False}}, "lookback_days": 999})
    s = settings.get()
    assert s["interval_s"] == 60 and s["lookback_days"] == 90
    assert s["sources"]["jira"] == {"enabled": False, "projects": ["AF", "OPS"]}
    settings.put({"interval_s": 0})
    assert settings.interval_s() == 0
    monkeypatch.setenv("AIFORGE_ACTIONS_SCAN_S", "1800")
    assert settings.interval_s() == 1800 and settings.interval_env_managed()
