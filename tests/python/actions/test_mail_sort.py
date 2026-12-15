"""Mail sorting (actions/mail_sort.py): detection, read-only preview, apply
over MOVE / UIDPLUS / neither, folder layout (delimiter, namespace, parent),
batches + bounds + COPYUID log, undo, auto-sort from the Email scan, Sent
never touched, egress gates, settings and routes."""
from __future__ import annotations

import email

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.actions import mail_sort, settings
from aiforge_core.net import egress
from tests.python.actions import mailfakes as mf
from tests.python.actions.mailfakes import FakeClient, FakeMailServer

HOSTS = {"jira": "jira.acme.io", "confluence": "wiki.acme.io"}


def ctx(**cfg):
    return mail_sort.Ctx(cfg, HOSTS)


def cls(raw, c=None):
    return mail_sort.classify(email.message_from_bytes(raw), c or ctx())[0]


def inbox(*raws):
    return FakeMailServer({"INBOX": list(raws)})


def mixed():
    return [mf.jira_cloud(1), mf.jira_server(2), mf.confluence_cloud(1),
            mf.confluence_server(2), mf.teams(1), mf.teams_display(2),
            mf.human_jira_key(), mf.human_teams(), mf.newsletter(),
            mf.atlassian_newsletter(), mf.atlassian_unknown(1)]


# ── detection ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,want", [
    (mf.jira_cloud(), "jira"),
    (mf.jira_server(), "jira"),
    (mf.confluence_cloud(), "confluence"),
    (mf.confluence_server(), "confluence"),
    (mf.teams(), "teams"),
    (mf.teams_display(), "teams"),
    (mf.human_jira_key(), None),
    (mf.human_teams(), None),
    (mf.newsletter(), None),
    (mf.atlassian_newsletter(), None),
])
def test_classify(raw, want):
    assert cls(raw) == want


def test_classify_needs_body_for_atlassian_sender_without_product():
    c = ctx()
    assert cls(mf.atlassian_unknown(), c) == "?"
    assert mail_sort.classify_body(
        "https://acme.atlassian.net/wiki/spaces/ENG/pages/1", c) == "confluence"
    assert mail_sort.classify_body("<a href=\"https://jira.acme.io/browse/AF-1\">", c) == "jira"
    assert mail_sort.classify_body("nothing here", c) is None
    # quoted-printable soft breaks / =3D are undone for the body peek
    assert "https://acme.atlassian.net/wiki/x" in mail_sort.raw_body_text(
        b'<a href=3D"https://acme.atlassian.net/wi=\r\nki/x">')


def test_classify_no_fingerprint_server_jira_by_sender_and_host():
    raw = mf.mail("x1@jira.acme.io", frm='"Build (JIRA)" <jira@acme.io>',
                  subject="[JIRA] Created: (OPS-9) thing")
    assert cls(raw) == "jira"
    # same sender name from an unrelated human domain, not automated → stays
    raw = mf.mail("x2@friend.org", frm="Jira Fan <jirafan@friend.org>", subject="hi")
    assert cls(raw) is None


def test_disabled_target_and_extra_rules():
    assert cls(mf.teams(), ctx(enabled_targets=["jira", "confluence"])) is None
    c = ctx(extra_rules={"jira": {"senders": ["bot@ci.acme.io"]},
                         "teams": {"subject_prefixes": ["[chat]"]},
                         "confluence": {"domains": ["wiki.example"]}})
    assert cls(mf.mail("e1@ci", frm="bot@ci.acme.io", subject="x"), c) == "jira"
    assert cls(mf.mail("e2@x", frm="a@b.io", subject="[Chat] hello"), c) == "teams"
    assert cls(mf.mail("e3@x", frm="n@mail.wiki.example", subject="x"), c) == "confluence"


# ── preview ────────────────────────────────────────────────────────────

def test_preview_counts_and_read_only():
    srv = inbox(*mixed())
    r = mail_sort.preview(client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert r["ok"] and r["scanned"] == 11
    t = r["targets"]
    assert (t["jira"]["count"], t["confluence"]["count"], t["teams"]["count"]) == (2, 3, 2)
    assert t["jira"]["folder"] == "Jira" and t["teams"]["folder"] == "Teams"
    assert any("Standalone DC" in s["subject"] for s in t["jira"]["samples"])
    assert r["capabilities"] == {"move": True, "uidplus": True} and r["mode"] == "move"
    assert r["total"] == 7
    assert srv.writes == [] and srv.creates == []
    assert all(ro for _n, ro in srv.selects)
    assert len(srv.boxes["INBOX"]["msgs"]) == 11


def test_preview_samples_capped_at_10():
    srv = inbox(*[mf.jira_cloud(i) for i in range(25)])
    r = mail_sort.preview(client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert r["targets"]["jira"]["count"] == 25 and len(r["targets"]["jira"]["samples"]) == 10


# ── apply: move modes ──────────────────────────────────────────────────

def test_apply_requires_confirm():
    srv = inbox(mf.jira_cloud())
    assert mail_sort.apply(client=FakeClient(srv), cfg={})["error"] == "confirm_required"
    assert srv.log == []


def test_apply_move_creates_folders_and_logs_copyuid():
    srv = inbox(*mixed())
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert r["ok"] and r["mode"] == "move" and r["errors"] == []
    assert r["moved"] == {"jira": 2, "confluence": 3, "teams": 2}
    assert sorted(srv.creates) == ["Confluence", "Jira", "Teams"]
    assert len(srv.boxes["Jira"]["msgs"]) == 2 and len(srv.boxes["Teams"]["msgs"]) == 2
    left = srv.subjects("INBOX")
    assert len(left) == 4 and any("AF-512 backfill" in s for s in left)
    assert not any(w[0] in ("STORE", "UID EXPUNGE", "COPY") for w in srv.writes)
    run = mail_sort.get_run(r["run_id"])
    assert len(run["moves"]) == 7
    assert all(m["new_uid"] for m in run["moves"])
    assert {m["to_folder"] for m in run["moves"]} == {"Jira", "Confluence", "Teams"}
    assert mail_sort.runs()[0]["run_id"] == r["run_id"]


def test_apply_uidplus_only_expunges_exactly_the_copied_uids():
    srv = FakeMailServer(caps=("IMAP4REV1", "UIDPLUS"))
    keep_deleted = srv.add("INBOX", mf.human_jira_key(), flags=("\\Deleted",))
    srv.add("INBOX", mf.jira_cloud(1))
    pre_deleted_jira = srv.add("INBOX", mf.jira_cloud(2), flags=("\\Deleted",))
    srv.add("INBOX", mf.confluence_cloud(1))
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert r["mode"] == "copy+expunge" and r["moved"]["jira"] == 1
    assert r["moved"]["confluence"] == 1
    inbox_ = srv.boxes["INBOX"]["msgs"]
    assert keep_deleted in inbox_ and pre_deleted_jira in inbox_      # untouched
    expunges = [e for e in srv.log if e[0] == "UID EXPUNGE"]
    assert len(expunges) == 2 and all(keep_deleted not in mail_sort._expand(e[2][0])
                                      for e in expunges)
    assert all(m["new_uid"] for m in mail_sort.get_run(r["run_id"])["moves"])


def test_apply_copy_only_leaves_originals_and_undo_refuses():
    srv = inbox(mf.jira_cloud(1), mf.teams(1))
    srv.caps = ("IMAP4REV1",)
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert r["mode"] == "copy-only" and "originals" in r["note"]
    assert len(srv.boxes["INBOX"]["msgs"]) == 2 and len(srv.boxes["Jira"]["msgs"]) == 1
    assert not any(w[0] in ("STORE", "UID EXPUNGE") for w in srv.writes)
    run = mail_sort.get_run(r["run_id"])
    assert all(m["new_uid"] is None for m in run["moves"])         # no COPYUID
    assert mail_sort.undo(r["run_id"], confirm=True,
                          client=FakeClient(srv))["error"] == "copy_only_run"


# ── folder layout ─────────────────────────────────────────────────────

def test_dot_delimiter_with_inbox_namespace():
    srv = FakeMailServer({"INBOX": [mf.jira_cloud(), mf.confluence_cloud()]},
                         delim=".", prefix="INBOX.", sent_name="INBOX.Sent")
    p = mail_sort.preview(client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert p["targets"]["jira"]["folder"] == "INBOX.Jira"
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert r["ok"] and sorted(srv.creates) == ["INBOX.Confluence", "INBOX.Jira"]
    assert r["target_folders"]["jira"] == "INBOX.Jira"


def test_slash_delimiter_with_parent_and_existing_folder():
    srv = FakeMailServer({"INBOX": [mf.jira_cloud(), mf.teams()],
                          "Notifications/jira": []})
    cfg = {"parent": "Notifications"}
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg=cfg, hosts=HOSTS)
    assert r["ok"] and srv.creates == ["Notifications/Teams"]      # Jira existed
    assert len(srv.boxes["Notifications/jira"]["msgs"]) == 1


def test_custom_folder_names_from_request():
    srv = inbox(mf.jira_cloud())
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={}, hosts=HOSTS,
                        folder_names={"jira": "Work/Jira mail", "teams": "INBOX"})
    assert srv.creates == ["Work/Jira mail"] and r["moved"]["jira"] == 1


def test_resolve_folder():
    rf = mail_sort.resolve_folder
    assert rf("Jira", parent="", delim="/", prefix="", existing=[]) == "Jira"
    assert rf("Jira", parent="INBOX", delim=".", prefix="", existing=[]) == "INBOX.Jira"
    assert rf("Jira", parent="", delim=".", prefix="INBOX.", existing=["INBOX.jira"]) == "INBOX.jira"


# ── batches, bounds, errors ────────────────────────────────────────────

def test_batches_and_max_per_run():
    srv = inbox(*[mf.jira_cloud(i) for i in range(450)])
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={"max_per_run": 5000},
                        hosts=HOSTS)
    moves = [e for e in srv.log if e[0] == "UID MOVE"]
    assert r["moved"]["jira"] == 450 and len(moves) == 3
    fetches = [e for e in srv.log if e[0] == "UID FETCH"]
    assert len(fetches) == 3                                         # headers in batches

    srv = inbox(*[mf.jira_cloud(i) for i in range(450)])
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={"max_per_run": 300},
                        hosts=HOSTS)
    assert r["moved"]["jira"] == 300 and r["more"] is True
    assert len(srv.boxes["INBOX"]["msgs"]) == 150


def test_one_failing_batch_is_isolated(monkeypatch):
    srv = inbox(*[mf.jira_cloud(i) for i in range(250)], mf.teams(1))
    real = srv.uid
    calls = {"n": 0}

    def flaky(cmd, *a):
        if cmd == "MOVE" and a[1] == "\"Jira\"":
            calls["n"] += 1
            if calls["n"] == 1:
                return "NO", [b"server busy"]
        return real(cmd, *a)
    srv.uid = flaky
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert r["ok"] and len(r["errors"]) == 1 and "MOVE refused" in r["errors"][0]
    assert r["moved"]["jira"] == 50 and r["moved"]["teams"] == 1


# ── undo ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("caps", [("IMAP4REV1", "MOVE", "UIDPLUS"), ("IMAP4REV1", "UIDPLUS")])
def test_undo_restores(caps):
    srv = FakeMailServer({"INBOX": mixed()}, caps=caps)
    before = srv.subjects("INBOX")
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert len(srv.boxes["INBOX"]["msgs"]) == 4
    assert mail_sort.undo(r["run_id"], client=FakeClient(srv))["error"] == "confirm_required"
    u = mail_sort.undo(r["run_id"], confirm=True, client=FakeClient(srv))
    assert u["ok"] and u["restored"] == 7 and u["missing"] == 0
    assert srv.subjects("INBOX") == before
    assert all(not b["msgs"] for n, b in srv.boxes.items() if n in ("Jira", "Confluence", "Teams"))
    assert any(e[0] == "UID SEARCH" and e[2][0] == "HEADER" for e in srv.log)
    assert mail_sort.get_run(r["run_id"])["undone"] is True
    assert mail_sort.undo(r["run_id"], confirm=True,
                          client=FakeClient(srv))["error"] == "already_undone"
    assert mail_sort.undo("ms-nope", confirm=True)["error"] == "unknown_run"


# ── Sent / system folders ──────────────────────────────────────────────

def test_sent_and_target_folders_are_never_sorted():
    srv = FakeMailServer({"INBOX": [mf.jira_cloud(1)], "Sent": [mf.jira_cloud(2)],
                          "Jira": [mf.jira_cloud(3)]})
    r = mail_sort.apply(["INBOX", "Sent", "Jira"], confirm=True, client=FakeClient(srv),
                        cfg={}, hosts=HOSTS)
    assert r["moved"]["jira"] == 1
    assert len(srv.boxes["Sent"]["msgs"]) == 1
    assert not any(n in ("Sent",) for n, _ro in srv.selects)
    assert sum("skipped" in e for e in r["errors"]) == 2


# ── egress / switches ─────────────────────────────────────────────────

def test_email_disabled_and_egress_off(monkeypatch):
    srv = inbox(mf.jira_cloud())
    monkeypatch.setenv("AIFORGE_EMAIL_DISABLE", "1")
    assert mail_sort.preview(client=FakeClient(srv), cfg={})["error"] == "email_disabled"
    assert mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={})["error"] == "email_disabled"
    monkeypatch.delenv("AIFORGE_EMAIL_DISABLE")
    monkeypatch.setenv("AIFORGE_EGRESS_OFF", "1")
    assert mail_sort.apply(confirm=True, client=FakeClient(srv),
                           cfg={})["error"] == "email_egress_disabled"
    assert srv.log == []


def test_unattended_mailbox_write_allowed_but_not_a_send(monkeypatch):
    monkeypatch.delenv("AIFORGE_UNATTENDED_WRITES", raising=False)
    host = "127.0.0.1"
    assert egress.allow("email", host, method="POST")["error"] == "unattended_write_refused"
    with egress.mailbox_write("test"):
        assert egress.allow("email", host, method="POST") is None
        ref = egress.allow("email", host, method="POST", recipients=["x@acme.io"])
        assert ref["error"] == "unattended_write_refused"
        assert egress.allow("integration", "https://jira.example", method="POST") is not None
    srv = inbox(mf.jira_cloud())
    r = mail_sort.apply(confirm=True, client=FakeClient(srv), cfg={}, hosts=HOSTS)
    assert r["ok"] and r["moved"]["jira"] == 1


# ── auto-sort from the Email source ────────────────────────────────────

def _email_scan(srv, monkeypatch, *, auto):
    from aiforge_core.actions.sources.email import EmailActionsSource, ImapClient
    monkeypatch.setenv("AIFORGE_IMAP_HOST", "127.0.0.1")
    settings.put({"mail_sort": {"auto_sort_mail": auto}})
    common = settings.get()
    s = EmailActionsSource({**EmailActionsSource.default_settings}, common,
                           client=ImapClient(connect=lambda: srv))
    s.me = {"ok": True, "ids": ["mani@acme.io"], "emails": ["mani@acme.io"],
            "names": [], "display": "Mani"}
    import time as _t
    return s.scan(_t.time() - 7 * 86400, None)


def test_email_scan_skips_notifications_and_auto_sort_off(monkeypatch):
    srv = inbox(mf.jira_cloud(1), mf.teams(1), mf.human_jira_key())
    items, _cur = _email_scan(srv, monkeypatch, auto=False)
    assert [i.title for i in items] == ["AF-512 backfill - can we close it in Jira/Confluence?"]
    assert srv.writes == [] and len(srv.boxes["INBOX"]["msgs"]) == 3


def test_email_scan_auto_sort_on(monkeypatch):
    srv = inbox(mf.jira_cloud(1), mf.teams(1), mf.human_jira_key())
    srv.boxes["Sent"]["msgs"][1] = {"raw": mf.jira_cloud(9), "flags": set()}
    items, cur = _email_scan(srv, monkeypatch, auto=True)
    assert len(items) == 1
    assert len(srv.boxes["INBOX"]["msgs"]) == 1
    assert len(srv.boxes["Jira"]["msgs"]) == 1 and len(srv.boxes["Teams"]["msgs"]) == 1
    assert len(srv.boxes["Sent"]["msgs"]) == 1
    assert ("Sent", False) not in srv.selects
    assert mail_sort.runs()[0]["reason"] == "auto"
    assert cur["folders"]["INBOX"]["last_uid"] == 3


# ── settings + routes ─────────────────────────────────────────────────

def test_settings_merge():
    s = settings.get()["mail_sort"]
    assert s["folder_names"] == {"jira": "Jira", "confluence": "Confluence", "teams": "Teams"}
    assert s["auto_sort_mail"] is False and s["max_per_run"] == 5000
    settings.put({"mail_sort": {"folder_names": {"teams": "Chat"}}})
    settings.put({"mail_sort": {"auto_sort_mail": True, "folder_names": {"jira": "Tickets"}}})
    s = settings.get()["mail_sort"]
    assert s["folder_names"] == {"jira": "Tickets", "confluence": "Confluence", "teams": "Chat"}
    assert s["auto_sort_mail"] is True
    settings.put({"mail_sort": {"folder_names": {"jira": "bad\r\nname"}}})
    assert settings.get()["mail_sort"]["folder_names"]["jira"] == "Jira"


@pytest.fixture
def api(monkeypatch):
    from aiforge_core.api.routes import actions as routes
    srv = inbox(*mixed())
    monkeypatch.setattr(mail_sort, "_client", lambda client=None: client or FakeClient(srv))
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app), srv


def test_routes(api):
    c, srv = api
    p = c.post("/api/actions/mail-sort/preview", json={}).json()
    assert p["ok"] and set(p["targets"]) == {"jira", "confluence", "teams"}
    assert p["targets"]["teams"]["count"] == 2 and p["capabilities"]["move"] is True
    assert c.post("/api/actions/mail-sort/apply", json={}).json()["error"] == "confirm_required"
    assert srv.writes == []
    r = c.post("/api/actions/mail-sort/apply",
               json={"confirm": True, "targets": ["jira", "teams"]}).json()
    assert r["moved"] == {"jira": 2, "confluence": 0, "teams": 2} and r["mode"] == "move"
    runs = c.get("/api/actions/mail-sort/runs").json()["runs"]
    assert runs[0]["run_id"] == r["run_id"] and runs[0]["count"] == 4
    url = f"/api/actions/mail-sort/runs/{r['run_id']}/undo"
    assert c.post(url, json={}).json()["error"] == "confirm_required"
    assert c.post("/api/actions/mail-sort/runs/ms-x/undo",
                  json={"confirm": True}).status_code == 404
    u = c.post(url, json={"confirm": True}).json()
    assert u["ok"] and u["restored"] == 4
    s = c.get("/api/actions/settings").json()
    assert s["mail_sort"]["folder_names"]["teams"] == "Teams"
