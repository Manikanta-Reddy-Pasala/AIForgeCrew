"""Sent mail and drafts land in the mailbox's own folders (IMAP APPEND)."""
from __future__ import annotations

import email

import pytest

from aiforge_core.actions import reply
from aiforge_core.runtime.tools import email_save, tool_policy
from aiforge_core.runtime.tools import email_tool as et
from tests.python.actions.test_reply import _email_item
from tests.python.runtime.tools.test_email_sender import OWN, exchange, mailbox  # noqa: F401


@pytest.fixture(autouse=True)
def _own_store(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AIFORGE_ACTIONS_DB_PATH", str(tmp_path / "actions.db"))
    monkeypatch.delenv("AIFORGE_EMAIL_SAVE_SENT", raising=False)


def send(**kw):
    return et.email_send({"to": "bob@acme.io", "subject": "hi", "body": "Grüße", **kw})


def newest(srv, folder):
    box = srv.boxes[folder]["msgs"]
    m = box[max(box)]
    return email.message_from_bytes(m["raw"]), m["flags"]


def test_the_sent_copy_is_the_mail_that_went_out(exchange, mailbox):  # noqa: F811
    out = send(bcc="boss@acme.io")
    assert out["ok"] and out["saved_to"] == "Sent Items" and "not_saved" not in out
    copy, flags = newest(mailbox, "Sent Items")
    went = email.message_from_bytes(exchange[0])
    assert copy["Message-ID"] and copy["Message-ID"] == went["Message-ID"]
    assert copy["From"] == OWN and copy["Date"] and "\\Seen" in flags
    assert copy.get_payload(decode=True).decode().strip() == "Grüße"
    assert went["Bcc"] is None and copy["Bcc"] == "boss@acme.io"


def test_a_copy_that_fails_does_not_fail_the_send(exchange, mailbox, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mailbox, "append", lambda *a: ("NO", [b"over quota"]))
    out = send()
    assert out["ok"] and len(exchange) == 1
    assert "over quota" in out["not_saved"] and "saved_to" not in out


def test_a_refused_send_saves_nothing(exchange, mailbox, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AIFORGE_SMTP_FROM", "team@acme.io")
    assert not send()["ok"] and not mailbox.writes


def test_no_second_copy(exchange, mailbox, monkeypatch):  # noqa: F811
    msg = et._build_message({"from": OWN}, {"body": "x"}, ["b@acme.io"], [])
    for _ in range(2):
        assert email_save.save_sent(msg, [], "smtp.acme.io") == {"saved_to": "Sent Items"}
    assert mailbox.writes == [("APPEND", "Sent Items")]
    assert email_save.save_sent(msg, [], "smtp.gmail.com") == {}
    monkeypatch.setenv("AIFORGE_EMAIL_SAVE_SENT", "0")
    assert email_save.save_sent(msg, [], "smtp.acme.io") == {}


def test_draft_is_saved_and_not_sent(exchange, mailbox):  # noqa: F811
    mailbox._box("Drafts")
    out = email_save.email_draft({"subject": "hi", "body": "later"})
    assert out["ok"] and out["saved_to"] == "Drafts" and out["sent"] is False
    msg, flags = newest(mailbox, "Drafts")
    assert "\\Draft" in flags and msg["To"] is None and not exchange
    assert not email_save.email_draft({"to": "b@acme.io"})["ok"]


def test_draft_without_a_folder_or_imap_says_why(exchange, mailbox, monkeypatch):  # noqa: F811
    assert "no such folder" in email_save.email_draft({"body": "x"})["error"]
    monkeypatch.delenv("AIFORGE_IMAP_HOST")
    assert "IMAP" in email_save.email_draft({"body": "x"})["error"]


def test_reply_draft_keeps_the_thread_and_the_item_open(exchange, mailbox):  # noqa: F811
    from aiforge_core.actions import store
    mailbox._box("Drafts")
    it = _email_item()
    out = reply.save_draft(it.id, "Will do.")
    assert out["ok"] and out["saved_to"] == "Drafts"
    msg, _ = newest(mailbox, "Drafts")
    assert msg["To"] == "priya@x.io" and msg["In-Reply-To"] == "<m2@x.io>"
    assert store.get(it.id)["state"] != "done" and not exchange


def test_folder_choice():
    f = [("", "/", "Projects/Drafts"), ("", "/", "INBOX/Drafts"), ("\\drafts", "/", "Entwurf")]
    assert email_save.find_folder(f, "\\drafts", email_save.DRAFT_NAMES) == "Entwurf"
    assert email_save.find_folder(f[:2], "\\drafts", email_save.DRAFT_NAMES) == "INBOX/Drafts"
    assert email_save.find_folder(f[:1], "\\drafts", email_save.DRAFT_NAMES) == ""


def test_chat_has_the_tool_and_unwatched_runs_may_not_write(monkeypatch):
    from aiforge_core.runtime import chat_agent
    assert "email_draft" in chat_agent.TOOLS
    assert tool_policy.decide("email_draft", {})["policy"] == tool_policy.ALLOW
    monkeypatch.setattr(et, "_stored", dict)
    monkeypatch.setenv("AIFORGE_IMAP_HOST", "imap.acme.io")
    monkeypatch.setattr(et, "_imap_connect", lambda c: pytest.fail("connected"))
    monkeypatch.setattr(et, "sender_address", lambda c: OWN)
    monkeypatch.setattr("aiforge_core.net.egress.attended", lambda: False)
    monkeypatch.delenv("AIFORGE_UNATTENDED_WRITES", raising=False)
    out = email_save.email_draft({"body": "x"})
    assert not out["ok"] and "no human attached" in out["error"]
