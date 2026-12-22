"""email_trash: keyword → the mailbox's own trash folder, approved, undoable,
never expunging; and the server-side search it shares with email_read."""
from __future__ import annotations

import imaplib
import socket
import threading

import pytest

from aiforge_core.net import egress
from aiforge_core.runtime.tools import email_search as es

from .mailfakes import FakeMailServer, mail


class _Client:
    def __init__(self, srv):
        self.srv = srv

    def conf(self):
        return {"host": "127.0.0.1"}

    def disabled(self):
        return False

    def open(self):
        return self.srv


@pytest.fixture
def box(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(egress, "attended", lambda: True)
    srv = FakeMailServer({"INBOX": [
        mail("1@x", frm="Shop <news@shop.example>", subject="Newsletter June"),
        mail("2@x", frm="Bob <bob@acme.io>", subject="Plan", body="see the newsletter draft"),
        mail("3@x", frm="Shop <news@shop.example>", subject="Your NEWSLETTER July"),
    ], "Deleted Items": []})
    srv.logout = lambda: ("BYE", [b""])
    return srv


def test_moves_only_subject_or_sender_matches_and_undoes(box):
    c = _Client(box)
    p = es.trash_preview({"query": "newsletter"}, client=c)
    assert (p["would_move"], p["to_folder"]) == (2, "Deleted Items")
    assert not box.writes
    out = es.email_trash({"query": "newsletter"}, client=c)
    assert out["ok"] and out["moved"] == 2
    assert box.subjects("INBOX") == ["Plan"]
    assert box.subjects("Deleted Items") == ["Newsletter June", "Your NEWSLETTER July"]
    back = es.email_trash({"undo": out["undo"]}, client=c)
    assert back["ok"] and back["restored"] == 2
    assert len(box.subjects("INBOX")) == 3


def test_in_body_uids_and_limit(box):
    c = _Client(box)
    out = es.email_trash({"query": "newsletter", "in_body": True, "limit": 1}, client=c)
    assert out["moved"] == 1 and out["matched"] == 3 and "2 more" in out["note"]
    assert es.email_trash({"uids": [1]}, client=c)["moved"] == 1
    assert box.subjects("INBOX") == ["Plan"]


@pytest.mark.parametrize("args", [{}, {"query": " "}, {"query": "a"}, {"query": '""'},
                                  {"uids": ["1:*"]}])
def test_nothing_moves_without_a_real_keyword(box, args):
    assert es.email_trash(args, client=_Client(box))["ok"] is False
    assert not box.writes


def test_refused_when_nobody_is_watching(box, monkeypatch):
    monkeypatch.setattr(egress, "attended", lambda: False)
    monkeypatch.delenv("AIFORGE_UNATTENDED_WRITES", raising=False)
    monkeypatch.setattr(egress, "host_allowed", lambda u: True)
    out = es.email_trash({"query": "newsletter"}, client=_Client(box))
    assert out["ok"] is False and not box.writes


def test_no_trash_folder_or_no_move_changes_nothing(box):
    box.caps = ("IMAP4REV1",)
    assert es.email_trash({"query": "newsletter"}, client=_Client(box))["error"] == "server_cannot_move"
    box.caps = ("IMAP4REV1", "MOVE")
    del box.boxes["Deleted Items"]
    assert es.email_trash({"query": "newsletter"}, client=_Client(box))["error"] == "no_trash_folder"
    assert not box.writes


def test_a_loose_server_match_is_not_moved(box, monkeypatch):
    monkeypatch.setattr(es, "search_uids", lambda *a, **k: [3, 2, 1])
    assert es.email_trash({"query": "newsletter"}, client=_Client(box))["moved"] == 2


def test_trash_folder_names():
    assert es.trash_folder([("", "/", "Work/Trash"), ("\\trash", "/", "Papierkorb")]) == "Papierkorb"
    assert es.trash_folder([("", ".", "INBOX.Trash")]) == "INBOX.Trash"
    assert es.trash_folder([("", "/", "Work/Trash")]) is None


def test_open_folder_quotes_spaces_and_knows_trash(box):
    assert es.open_folder(box, "deleted items") == "Deleted Items"
    assert es.open_folder(box, "Trash") == "Deleted Items"
    with pytest.raises(RuntimeError, match="folders: INBOX"):
        es.open_folder(box, "Nope")


def test_real_imaplib_sends_ascii_quoted_and_utf8_as_a_literal():
    ls = socket.create_server(("127.0.0.1", 0))
    seen: list[bytes] = []

    def run():
        c, _ = ls.accept()
        with c, c.makefile("rb") as f:
            c.sendall(b"* PREAUTH hi\r\n")
            for line in f:
                tag = line.split()[0]
                if line.rstrip().endswith(b"}"):
                    n = int(line.rstrip()[line.rindex(b"{") + 1:-1])
                    c.sendall(b"+ go\r\n")
                    line += f.read(n) + f.readline()
                seen.append(line)
                if b"SEARCH" in line:
                    c.sendall(b"* SEARCH 4 9\r\n")
                elif b"CAPABILITY" in line:
                    c.sendall(b"* CAPABILITY IMAP4rev1\r\n")
                elif b"EXAMINE" in line:
                    c.sendall(b"* 9 EXISTS\r\n")
                c.sendall(tag + b" OK [READ-ONLY] done\r\n")
    threading.Thread(target=run, daemon=True).start()
    m = imaplib.IMAP4("127.0.0.1", ls.getsockname()[1], timeout=5)
    assert es.open_folder(m, "Deleted Items") == "Deleted Items"
    assert es.search_uids(m, 'subject:"a \\ b" subject:größe') == [9, 4]
    m.shutdown()
    ls.close()
    wire = b"".join(seen)
    assert b'EXAMINE "Deleted Items"' in wire
    assert b'UID SEARCH SUBJECT "a \\\\ b"' in wire
    assert b"UID SEARCH CHARSET UTF-8 SUBJECT {7}\r\n" + "größe".encode() in wire
