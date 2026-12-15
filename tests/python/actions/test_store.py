"""Store: user state survives rescans, needs_reply follows the source,
filters, counts, snooze/undo, prune."""
from __future__ import annotations

import time

import pytest

from aiforge_core.actions import store
from aiforge_core.actions.model import ActionItem, person


def it(native, kind="comment", *, source="jira", section="New comments",
       at=None, needs_reply=False, title="T", **kw):
    return ActionItem(id=f"{source}:{native}:{kind}", source=source, kind=kind,
                      section=section, title=title, author=person("Priya Raman"),
                      occurred_at=at if at is not None else time.time() - 60,
                      needs_reply=needs_reply,
                      waiting_since=(at or time.time() - 60) if needs_reply else None,
                      **kw)


def test_state_survives_rescan_and_content_refreshes():
    a = it("AF-1#1", at=1000.0, title="old")
    assert store.upsert([a])["inserted"] == 1
    store.set_state(a.id, "done")
    a.title = "new title"
    r = store.upsert([a])
    assert r == {"inserted": 0, "updated": 1, "resurfaced": 0}
    got = store.get(a.id)
    assert got["state"] == "done" and got["title"] == "new title"
    assert got["author"] == {"name": "Priya Raman", "initials": "PR"}


def test_newer_event_resurfaces_seen_or_done_but_not_snoozed():
    a, b = it("AF-1", "status_change", at=1000.0), it("AF-2", "status_change", at=1000.0)
    store.upsert([a, b])
    store.set_state(a.id, "seen")
    store.set_state(b.id, "snooze", until=time.time() + 3600)
    a.occurred_at = b.occurred_at = 5000.0
    assert store.upsert([a, b])["resurfaced"] == 1
    assert store.get(a.id)["state"] == "new"
    assert store.get(b.id)["state"] == "snoozed"


def test_answered_item_drops_needs_reply():
    a = it("AF-1#2", "mention", needs_reply=True, detail={"mentioned": True})
    store.upsert([a])
    assert store.list_items(needs_reply=True)["total"] == 1
    a.needs_reply, a.waiting_since = False, None
    store.upsert([a])
    assert store.list_items(needs_reply=True)["total"] == 0
    assert store.get(a.id)["waiting_since"] is None


def test_list_filters_order_and_search():
    now = time.time()
    store.upsert([
        it("A#1", at=now - 300, title="alpha"),
        it("A#2", "assigned", section="Assigned to you", at=now - 100, title="beta"),
        it("P1", "new_page", source="confluence", section="New pages", at=now - 200,
           title="Gamma page", snippet="mentions retry cap"),
        it("W#1", "mention", at=now - 50, needs_reply=True),
        it("W#2", "mention", at=now - 5000, needs_reply=True),
    ])
    assert [x["title"] for x in store.list_items(source="jira", kind="comment")["items"]] == ["alpha"]
    assert store.list_items(section="Assigned to you")["total"] == 1
    assert store.list_items(q="RETRY")["items"][0]["title"] == "Gamma page"
    assert store.list_items(since=now - 150)["total"] == 2
    newest = [x["id"] for x in store.list_items()["items"]]
    assert newest[0] == "jira:W#1:mention"
    waiting = store.list_items(needs_reply=True)["items"]
    assert [x["id"] for x in waiting] == ["jira:W#2:mention", "jira:W#1:mention"]
    assert waiting[0]["waiting_s"] >= 4999
    assert store.list_items(limit=2, offset=1)["total"] == 5


def test_done_hidden_unless_included_and_snooze_expiry():
    a, b = it("X#1"), it("X#2")
    store.upsert([a, b])
    store.set_state(a.id, "done")
    store.set_state(b.id, "snooze", until=time.time() + 60)
    assert store.list_items()["total"] == 0
    assert store.list_items(include_done=True)["total"] == 2
    con = store._connect()
    con.execute("UPDATE items SET snoozed_until=? WHERE id=?", (time.time() - 1, b.id))
    con.commit()
    con.close()
    got = store.list_items()["items"]
    assert [x["id"] for x in got] == [b.id] and got[0]["state"] == "new"


def test_undo_and_bad_actions():
    a = it("U#1")
    store.upsert([a])
    store.set_state(a.id, "seen")
    store.set_state(a.id, "done")
    assert store.set_state(a.id, "undo")["state"] == "seen"
    with pytest.raises(ValueError):
        store.set_state(a.id, "snooze", until=time.time() - 5)
    with pytest.raises(ValueError):
        store.set_state(a.id, "explode")
    assert store.set_state("nope", "done") is None


def test_counts_per_tab_and_section():
    now = time.time()
    store.upsert([
        it("C#1"), it("C#2", "assigned", section="Assigned to you"),
        it("M#1", "mention", needs_reply=True, detail={"mentioned": True}),
        it("E1", "needs_reply", source="email", section="Needs reply", needs_reply=True),
        it("OLD", at=now - 3 * 86400),
    ])
    store.set_state("jira:C#1:comment", "seen")
    c = store.counts()
    assert c["waiting"] == {"total": 2, "unread": 2}
    assert c["jira"] == {"total": 4, "unread": 3}
    assert c["email"]["total"] == 1 and c["confluence"]["total"] == 0
    assert c["all"]["total"] == 5
    assert c["all_today"]["total"] <= 4
    assert c["sections"]["jira"]["New comments"] == 3
    assert c["sections"]["waiting"] == {"Mentions": 1, "Direct to you": 1}


def test_mark_seen_by_source_section():
    store.upsert([it("S#1"), it("S#2", "assigned", section="Assigned to you"),
                  it("S3", "new_page", source="confluence", section="New pages")])
    assert store.mark_seen(source="jira", section="New comments") == 1
    assert store.mark_seen(source="jira") == 1
    assert store.get("confluence:S3:new_page")["state"] == "new"


def test_prune_keeps_open_waits():
    now = time.time()
    old = now - 40 * 86400
    store.upsert([it("O#1", at=old), it("O#2", "mention", at=old, needs_reply=True),
                  it("O#3", at=now)])
    assert store.prune(30, now=now) == 1
    assert store.get("jira:O#2:mention") is not None
    store.set_state("jira:O#2:mention", "done")
    assert store.prune(30, now=now) == 1


def test_source_meta_roundtrip():
    assert store.source_meta("jira")["cursor"] is None
    store.patch_source("jira", cursor={"status": {"AF-1": "Done"}}, last_error="x",
                       identity={"display": "Mani"}, identity_at=1.0)
    m = store.source_meta("jira")
    assert m["cursor"] == {"status": {"AF-1": "Done"}} and m["last_error"] == "x"
    assert m["identity"] == {"display": "Mani"}
    with pytest.raises(ValueError):
        store.patch_source("jira", bogus=1)
