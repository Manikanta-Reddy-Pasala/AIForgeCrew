"""Keyword rules: mail whose subject or sender has a keyword goes to the
folder the user chose, on "Sort" and by itself after a scan."""
from __future__ import annotations

import email

import pytest

from aiforge_core.actions import mail_sort, settings
from tests.python.actions import mailfakes as mf
from tests.python.actions.mailfakes import FakeClient, FakeMailServer
from tests.python.actions.test_mail_sort import HOSTS, _email_scan


def rule(folder, *keywords, source="any"):
    return {"keywords": list(keywords), "folder": folder, "source": source}


def where(raw, *rules, **cfg):
    c = mail_sort.Ctx({"keyword_rules": list(rules), **cfg}, HOSTS)
    msg = email.message_from_bytes(raw)
    return mail_sort.route(msg, mail_sort.classify(msg, c)[0], c)[0]


def bill(n=1, subject="Invoice June", frm="Bob <bob@acme.io>"):
    return mf.mail(f"b{n}@x", frm=frm, subject=subject)


@pytest.mark.parametrize("keyword,subject,hit", [
    ("invoice", "Your INVOICE for June", True),
    ("invoice", "Invoices for June", False),
    ("invoice*", "Invoices for June", True),
    ("PO", "Weekly report", False),
    ("PO", "PO-1234 approved", True),
    ("purchase order", "New purchase  order", True),
    ("[ops]", "[OPS] disk full", True),
    ("bob@acme.io", "hello", True),
    ("a.c", "abc", False),
])
def test_keyword_matching(keyword, subject, hit):
    assert where(bill(subject=subject), rule("X", keyword)) == ("kw:X" if hit else None)


def test_rule_wins_over_the_product_folder_and_can_be_limited_to_it():
    assert where(mf.jira_cloud(), rule("X", "jira")) == "kw:X"
    assert where(mf.jira_cloud(), rule("X", "jira", source="teams")) == "jira"
    r = rule("Jira/AF", "jira", source="jira")
    assert where(mf.jira_cloud(), r) == "kw:Jira/AF"
    assert where(bill(subject="about jira"), r) is None
    # Jira mail itself is not sorted, the rule about it still works
    assert where(mf.jira_cloud(), r, enabled_targets=[]) == "kw:Jira/AF"
    assert where(mf.jira_cloud(), rule("X", "zzz", source="jira"), enabled_targets=[]) is None


def test_bad_rules_are_dropped():
    got = mail_sort.normalise({"keyword_rules": [
        rule("A", "", "x", "--"), rule("", "invoice"), rule("INBOX", "invoice"),
        rule("a\r\nb", "invoice"), "x", rule("Bills", "invoice", source="nope"),
        rule("bills", "receipt")]})["keyword_rules"]
    assert got == [rule("Bills", "invoice"), rule("Bills", "receipt")]
    assert mail_sort.normalise({"keyword_rules": "x"})["keyword_rules"] == []


def test_preview_apply_undo():
    srv = FakeMailServer({"INBOX": [bill(1), bill(2, "lunch"), mf.jira_cloud(1),
                                    mf.atlassian_unknown(1)]})
    cfg = {"keyword_rules": [rule("Finance", "invoice")]}
    p = mail_sort.preview(client=FakeClient(srv), cfg=cfg, hosts=HOSTS)
    assert list(p["targets"])[0] == "kw:Finance" and p["total"] == 3
    assert p["targets"]["kw:Finance"]["samples"][0]["reason"] == "your keyword: Invoice"
    assert not srv.writes
    r = mail_sort.apply(client=FakeClient(srv), cfg=cfg, hosts=HOSTS, confirm=True,
                        targets=["kw:Finance"])
    assert r["moved"] == {"kw:Finance": 1, "jira": 0, "confluence": 0, "teams": 0}
    assert srv.subjects("Finance") == ["Invoice June"]
    assert mail_sort.undo(r["run_id"], confirm=True, client=FakeClient(srv))["restored"] == 1
    assert srv.subjects("Finance") == [] and len(srv.boxes["INBOX"]["msgs"]) == 4


def test_folder_names_on_the_server():
    have = [("", ".", "INBOX"), ("", ".", "Finance"), ("", ".", "Deleted Items")]
    def f(name, parent=""):
        return mail_sort._rule_folder(name, parent=parent, delim=".", prefix="", folders=have)
    assert f("finance", "Sorted") == "Finance"
    assert f("Trash") == "Deleted Items"
    assert f("Jira/OPS") == "Jira.OPS"
    assert f("New", "Sorted") == "Sorted.New"


@pytest.mark.parametrize("auto", [True, False])
def test_scan_moves_by_itself_and_keeps_the_item(monkeypatch, auto):
    settings.put({"mail_sort": {"keyword_rules": [rule("Finance", "invoice")]}})
    srv = FakeMailServer({"INBOX": [
        mf.mail("q@x", frm="Bob <bob@acme.io>", subject="Invoice", body="Mani, can you pay this?")]})
    items, _ = _email_scan(srv, monkeypatch, auto=auto)
    assert len(items) == 1
    assert srv.subjects("Finance") == (["Invoice"] if auto else [])


def test_mail_put_back_is_not_moved_again(monkeypatch):
    settings.put({"mail_sort": {"keyword_rules": [rule("Finance", "invoice")]}})
    srv = FakeMailServer({"INBOX": [bill()]})
    _email_scan(srv, monkeypatch, auto=True)
    run = mail_sort.runs()[0]["run_id"]
    assert mail_sort.undo(run, confirm=True, client=FakeClient(srv))["ok"]
    _email_scan(srv, monkeypatch, auto=True)
    assert srv.subjects("INBOX") == ["Invoice June"]
