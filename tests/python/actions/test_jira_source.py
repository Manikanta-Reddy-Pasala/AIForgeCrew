"""Jira source over a fake client: assigned, status change, comments,
mentions answered vs unanswered, bots, missing fields, JQL."""
from __future__ import annotations

import time

from aiforge_core.actions.sources.jira import JiraActionsSource
from tests.python.actions.fakes import (
    ARJUN, BOT, ME, PRIYA, FakeJira, ago, comment, history, issue,
)

COMMON = {"only_involving_me": True, "skip_bots": True, "retention_days": 30}


def src(issues=(), *, projects=("AF",), common=None, **kw):
    c = FakeJira(issues, **kw)
    s = JiraActionsSource({"enabled": True, "projects": list(projects)},
                          {**COMMON, **(common or {})}, client=c)
    s.me = s.identity()
    return s, c


def by_kind(items):
    out = {}
    for i in items:
        out.setdefault(i.kind, []).append(i)
    return out


def test_identity_from_myself():
    s, _ = src()
    assert s.me["ok"] and "acc-me" in s.me["ids"] and s.me["display"] == "Mani K"
    assert s.me["emails"] == ["mani.k@acme.io"]


def test_assigned_from_changelog_in_window():
    iss = issue("AF-519", summary="Scan comments", assignee=ME, reporter=PRIYA,
                histories=[history(1, PRIYA, 30, {"field": "assignee",
                                                  "to": "acc-me", "toString": "Mani K"})])
    s, _ = src([iss])
    items, cur = s.scan(ago(60), None)
    a = by_kind(items)["assigned"][0]
    assert a.id == "jira:AF-519:assigned" and a.section == "Assigned to you"
    assert a.title == "AF-519 · Scan comments"
    assert a.author["name"] == "Priya Raman" and a.url.endswith("/browse/AF-519")
    assert a.detail["where"] == "AF · To Do" and a.detail["relation"] == "assigned to you"
    assert abs(a.occurred_at - ago(30)) < 5
    assert cur == {"status": {"AF-519": "To Do"}}


def test_assignment_outside_window_or_to_someone_else_is_skipped():
    old = issue("AF-1", assignee=ME, histories=[history(
        1, PRIYA, 600, {"field": "assignee", "to": "acc-me"})])
    other = issue("AF-2", assignee=ARJUN, created_ago=5, histories=[])
    s, _ = src([old, other])
    assert "assigned" not in by_kind(s.scan(ago(60), None)[0])


def test_assigned_at_creation_without_changelog():
    s, _ = src([issue("AF-3", assignee=ME, reporter=ARJUN, created_ago=10)])
    a = by_kind(s.scan(ago(60), None)[0])["assigned"][0]
    assert a.author["name"] == "Arjun Mehta"


def test_status_change_on_reported_issue_from_changelog():
    iss = issue("AF-498", status="Done", reporter=ME, assignee=PRIYA, histories=[
        history(1, PRIYA, 20, {"field": "status", "fromString": "To Do",
                               "toString": "In Progress"}),
        history(2, PRIYA, 10, {"field": "status", "fromString": "In Progress",
                               "toString": "Done"})])
    s, _ = src([iss])
    sc = by_kind(s.scan(ago(60), None)[0])["status_change"]
    assert len(sc) == 1
    assert sc[0].detail["status_from"] == "In Progress"
    assert sc[0].detail["status_to"] == "Done"
    assert sc[0].detail["relation"] == "reported by you"
    assert sc[0].section == "Status changes"


def test_status_change_by_me_or_uninvolved_is_skipped():
    mine = issue("AF-5", reporter=ME, histories=[
        history(1, ME, 5, {"field": "status", "fromString": "A", "toString": "B"})])
    stranger = issue("AF-6", reporter=PRIYA, histories=[
        history(1, PRIYA, 5, {"field": "status", "fromString": "A", "toString": "B"})])
    s, _ = src([mine, stranger])
    assert "status_change" not in by_kind(s.scan(ago(60), None)[0])


def test_status_change_without_changelog_uses_previous_scan():
    s, _ = src([issue("OPS-80", status="Blocked", watching=True, reporter=PRIYA)])
    items, cur = s.scan(ago(60), {"status": {"OPS-80": "Open"}})
    sc = by_kind(items)["status_change"][0]
    assert (sc.detail["status_from"], sc.detail["status_to"]) == ("Open", "Blocked")
    assert sc.detail["relation"] == "you watch"
    assert cur["status"]["OPS-80"] == "Blocked"
    # Same status next time → nothing.
    assert "status_change" not in by_kind(s.scan(ago(60), cur)[0])


def test_new_comment_on_my_issue():
    iss = issue("AF-505", assignee=ME, reporter=PRIYA, comments=[
        comment(1, PRIYA, 600, "old"), comment(2, ARJUN, 5, "Repro attached")])
    s, _ = src([iss])
    cm = by_kind(s.scan(ago(60), None)[0])["comment"]
    assert [c.id for c in cm] == ["jira:AF-505#2:comment"]
    assert not cm[0].needs_reply and cm[0].snippet == "Repro attached"
    assert cm[0].detail["thread"][-1]["target"] is True


def test_comment_on_issue_not_mine_is_skipped_unless_all():
    iss = issue("AF-7", assignee=PRIYA, reporter=ARJUN,
                comments=[comment(1, PRIYA, 5, "hi")])
    s, _ = src([iss])
    assert not s.scan(ago(60), None)[0]
    s2, _ = src([iss], common={"only_involving_me": False})
    assert by_kind(s2.scan(ago(60), None)[0])["comment"]


def test_unanswered_mention_needs_reply():
    iss = issue("AF-512", assignee=PRIYA, comments=[
        comment(1, ARJUN, 30, "[~accountid:acc-me] backfill old DCs?")])
    s, _ = src([iss])
    m = by_kind(s.scan(ago(60), None)[0])["mention"][0]
    assert m.id == "jira:AF-512#1:mention" and m.needs_reply
    assert m.waiting_since == m.occurred_at and m.detail["mentioned"] is True
    assert m.snippet.startswith("@Mani K backfill")


def test_answered_mention_and_old_mention_reemitted_answered():
    iss = issue("AF-512", comments=[
        comment(1, ARJUN, 60 * 24 * 3, "@Mani backfill?"),
        comment(2, ME, 5, "only new ones")])
    s, _ = src([iss])
    items = s.scan(ago(60), None)[0]
    m = by_kind(items)["mention"][0]
    assert m.id == "jira:AF-512#1:mention"     # older than the window, re-emitted
    assert not m.needs_reply and m.waiting_since is None


def test_second_mention_after_answer_waits_first_does_not():
    iss = issue("AF-9", comments=[
        comment(1, ARJUN, 50, "@Mani K one?"), comment(2, ME, 40, "yes"),
        comment(3, PRIYA, 10, "[~mani.k] two?")])
    s, _ = src([iss])
    ms = {m.id: m.needs_reply for m in by_kind(s.scan(ago(60), None)[0])["mention"]}
    assert ms == {"jira:AF-9#1:mention": False, "jira:AF-9#3:mention": True}


def test_bots_skipped_and_missing_fields_tolerated():
    iss = issue("AF-10", assignee=ME, reporter=ME, comments=[
        comment(1, BOT, 5, "@Mani build failed")])
    broken = {"key": "AF-11", "fields": {"summary": None, "status": None,
                                         "comment": "garbage", "project": None}}
    s, _ = src([iss, broken, {"no": "key"}, "nonsense"])
    items = s.scan(ago(60), None)[0]
    assert all(i.author["name"] != "Automation for Jira" for i in items)
    s2, _ = src([iss], common={"skip_bots": False})
    assert by_kind(s2.scan(ago(60), None)[0])["mention"]


def test_long_comment_list_is_fetched_in_full():
    iss = issue("AF-12", assignee=ME, comments=[comment(1, PRIYA, 500, "x")],
                comment_total=2)
    s, _ = src([iss], all_comments={"AF-12": [
        comment(1, PRIYA, 500, "x"), comment(2, PRIYA, 5, "@Mani see this")]})
    assert by_kind(s.scan(ago(60), None)[0])["mention"][0].id == "jira:AF-12#2:mention"


def test_jql_scope_window_and_involvement():
    s, c = src([], projects=("AF", "OPS"))
    s.scan(time.time() - 17 * 60 + 5, None)
    q = c.jql[0]
    assert q.startswith('project in ("AF", "OPS") AND updated >= -17m')
    assert "assignee = currentUser()" in q and "watcher = currentUser()" in q
    assert 'comment ~ "\\"Mani K\\""' in q
    assert q.endswith("ORDER BY updated DESC")
    s2, c2 = src([], projects=(), common={"only_involving_me": False})
    s2.scan(time.time() - 60 + 5, None)
    assert c2.jql[0] == "updated >= -1m ORDER BY updated DESC"
