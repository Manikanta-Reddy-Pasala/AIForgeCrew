"""Email source over a fake imaplib object: needs reply vs replied (Sent
folder), cc-only, mailing lists / no-reply, important by keyword / VIP / small
cc thread, UID cursor + UIDVALIDITY reset, charsets, threading, bounded and
read-only IMAP use. Plus email_send's in-thread reply headers."""
from __future__ import annotations

import re
import time
from email.utils import format_datetime
from datetime import datetime, timezone

import pytest

from aiforge_core.actions.sources import email as src_mod
from aiforge_core.actions.sources.email import EmailActionsSource, ImapClient
from aiforge_core.actions import sources as _sources

# Importing the module registers it; the other actions tests enumerate the
# registry, so keep it out until the coordinator lists it in BUILTIN.
if "email" not in _sources.BUILTIN:
    _sources.unregister("email")

ME = "mani@acme.io"
NOW = time.time()


def ago(minutes: float) -> float:
    return NOW - minutes * 60


def mail(mid, *, frm="Diego Ruiz <diego@vendor.com>", to=ME, cc="", subject="Contract",
         at=None, body="We need your yes/no.", refs="", irt="", extra="",
         ctype="text/plain; charset=utf-8", cte="") -> bytes:
    at = ago(30) if at is None else at
    h = [f"Message-ID: <{mid}>", f"From: {frm}", f"To: {to}"]
    if cc:
        h.append(f"Cc: {cc}")
    h += [f"Subject: {subject}",
          "Date: " + format_datetime(datetime.fromtimestamp(at, timezone.utc))]
    if refs:
        h.append("References: " + " ".join(f"<{r}>" for r in refs.split()))
    if irt:
        h.append(f"In-Reply-To: <{irt}>")
    if extra:
        h.append(extra)
    h.append("MIME-Version: 1.0")
    h.append(f"Content-Type: {ctype}")
    if cte:
        h.append(f"Content-Transfer-Encoding: {cte}")
    raw = "\r\n".join(h) + "\r\n\r\n" + body + "\r\n"
    return raw.encode("utf-8") if isinstance(raw, str) else raw


class FakeIMAP:
    """imaplib.IMAP4-shaped: folders of {uid: raw bytes}, UID SEARCH with
    ``UID a:*`` and ``SINCE``, UID FETCH, LIST, UIDVALIDITY response."""

    def __init__(self, folders=None, *, sent_name="Sent", sent_flag=True,
                 validity="100", broken=()):
        self.folders = {"INBOX": {}, sent_name: {}}
        for k, v in (folders or {}).items():
            self.folders[k] = dict(v)
        self.sent_name, self.sent_flag = sent_name, sent_flag
        self.validity = {k: validity for k in self.folders}
        self.broken = set(broken)
        self.selected = None
        self.readonly = []
        self.fetch_specs: list[str] = []
        self.searches: list[tuple] = []
        self.fetched: list[tuple] = []
        self.closed = self.logged_out = False

    def add(self, folder, uid, raw):
        self.folders.setdefault(folder, {})[uid] = raw
        self.validity.setdefault(folder, "100")

    def _name(self, q):
        return q[1:-1] if q.startswith('"') and q.endswith('"') else q

    def select(self, mailbox, readonly=False):
        name = self._name(mailbox)
        self.readonly.append(readonly)
        if name not in self.folders:
            return "NO", [b"no such folder"]
        self.selected = name
        return "OK", [str(len(self.folders[name])).encode()]

    def response(self, code):
        if code == "UIDVALIDITY" and self.selected:
            return code, [self.validity[self.selected].encode()]
        return code, [None]

    def list(self):
        lines = [b'(\\HasNoChildren) "/" "INBOX"']
        flag = b" \\Sent" if self.sent_flag else b""
        lines.append(b'(\\HasNoChildren' + flag + b') "/" "' + self.sent_name.encode() + b'"')
        for k in self.folders:
            if k not in ("INBOX", self.sent_name):
                lines.append(b'(\\HasNoChildren) "/" "' + k.encode() + b'"')
        return "OK", lines

    def uid(self, cmd, *args):
        box = self.folders[self.selected]
        if cmd == "SEARCH":
            self.searches.append((self.selected, args))
            lo = 1
            args = list(args)
            if args and args[0] == "UID":
                lo = int(args[1].split(":")[0])
                args = args[2:]
            since = None
            if args and args[0] == "SINCE":
                since = datetime.strptime(args[1], "%d-%b-%Y").replace(
                    tzinfo=timezone.utc).timestamp()
            hits = []
            for u, raw in sorted(box.items()):
                if since is not None:
                    m = re.search(rb"^Date: (.+?)\r$", raw, re.M)
                    from email.utils import parsedate_to_datetime
                    if m and parsedate_to_datetime(m.group(1).decode()).timestamp() < since:
                        continue
                if u >= lo:
                    hits.append(u)
            if not hits and box and lo > 1:
                hits = [max(box)]          # real servers: "n:*" always matches the last
            return "OK", [" ".join(str(h) for h in hits).encode()]
        if cmd == "FETCH":
            uid, spec = int(args[0]), args[1]
            self.fetch_specs.append(spec)
            self.fetched.append((self.selected, uid))
            if uid in self.broken:
                raise OSError("connection hiccup")
            raw = box[uid]
            m = re.search(r"<0\.(\d+)>", spec)
            if "HEADER" in spec:
                raw = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
            if m:
                raw = raw[:int(m.group(1))]
            return "OK", [(b"1 (UID %d BODY[] {%d}" % (uid, len(raw)), raw), b")"]
        raise AssertionError(cmd)

    def store(self, *a):
        raise AssertionError("the scan must never change flags")

    def close(self):
        self.closed = True

    def logout(self):
        self.logged_out = True


COMMON = {"flag_important_mail": True, "retention_days": 30, "lookback_days": 7}


def make(fake, cfg=None, common=None, me=(ME,)):
    s = EmailActionsSource({**EmailActionsSource.default_settings, **(cfg or {})},
                           {**COMMON, **(common or {})},
                           client=ImapClient(connect=lambda: fake))
    s.me = {"ok": True, "ids": list(me), "emails": list(me), "names": [],
            "display": "Mani"}
    return s


def kinds(items):
    out = {}
    for i in items:
        out.setdefault(i.kind, []).append(i)
    return out


SINCE = ago(7 * 24 * 60)


# ── needs reply ─────────────────────────────────────────────────────────

def test_direct_mail_needs_reply():
    f = FakeIMAP({"INBOX": {1: mail("a1@vendor.com", subject="Vendor contract renewal",
                                    at=ago(90))}})
    items, cur = make(f).scan(SINCE, None)
    (it,) = kinds(items)["needs_reply"]
    assert it.source == "email" and it.section == "Needs reply" and it.needs_reply
    assert it.id.startswith("email:") and it.id.endswith(":needs_reply")
    assert it.title == "Vendor contract renewal"
    assert it.author["name"] == "Diego Ruiz" and it.container == "INBOX"
    assert abs(it.waiting_since - ago(90)) < 2 and abs(it.occurred_at - ago(90)) < 2
    assert it.snippet == "We need your yes/no."
    d = it.detail
    assert d["message_id"] == "<a1@vendor.com>" and d["from"] == "diego@vendor.com"
    assert d["reply"] == {"to": "diego@vendor.com", "subject": "Re: Vendor contract renewal",
                          "in_reply_to": "<a1@vendor.com>", "references": ["<a1@vendor.com>"]}
    assert d["thread"][0]["target"] is True and d["thread"][0]["mine"] is False
    assert "last not from you" in d["where"]
    assert cur["folders"]["INBOX"] == {"uidvalidity": "100", "last_uid": 1}


def test_replied_in_sent_folder_same_scan():
    f = FakeIMAP({"INBOX": {1: mail("a1@vendor.com", at=ago(90))},
                  "Sent": {7: mail("r1@acme.io", frm=f"Mani <{ME}>", to="diego@vendor.com",
                                   subject="Re: Contract", at=ago(60),
                                   irt="a1@vendor.com", refs="a1@vendor.com")}})
    items, cur = make(f).scan(SINCE, None)
    (it,) = kinds(items)["needs_reply"] if "needs_reply" in kinds(items) else (None,)
    # never waited in the memo before the reply → no needs_reply item at all
    assert it is None or it.needs_reply is False
    assert cur["sent"]["folder"] == "Sent" and cur["sent"]["last_uid"] == 7
    # Sent is read headers-only
    assert any("HEADER" in s for s in f.fetch_specs)


def test_reply_on_a_later_scan_reemits_without_needs_reply():
    f = FakeIMAP({"INBOX": {1: mail("a1@vendor.com", at=ago(90))}})
    s = make(f)
    items, cur = s.scan(SINCE, None)
    first = kinds(items)["needs_reply"][0]
    assert first.needs_reply
    f.add("Sent", 3, mail("r1@acme.io", frm=ME, to="diego@vendor.com",
                          subject="Re: Contract", at=ago(10), irt="a1@vendor.com",
                          refs="a1@vendor.com"))
    items2, cur2 = s.scan(SINCE, cur)
    (again,) = kinds(items2)["needs_reply"]
    assert again.id == first.id and again.needs_reply is False
    assert again.waiting_since is None
    assert [m["mine"] for m in again.detail["thread"]] == [False, True]
    assert "last from you" in again.detail["where"]
    # INBOX was not re-fetched (UID cursor)
    assert ("INBOX", 1) not in f.fetched[1:]


def test_new_message_after_my_reply_waits_again():
    f = FakeIMAP({"INBOX": {1: mail("a1@x.com", at=ago(300)),
                            2: mail("a2@x.com", subject="Re: Contract", at=ago(20),
                                    refs="a1@x.com r1@acme.io", irt="r1@acme.io",
                                    body="Thanks - one more question?")},
                  "Sent": {5: mail("r1@acme.io", frm=ME, to="diego@vendor.com",
                                   subject="Re: Contract", at=ago(200),
                                   refs="a1@x.com", irt="a1@x.com")}})
    items, _ = make(f).scan(SINCE, None)
    (it,) = kinds(items)["needs_reply"]
    assert it.needs_reply and abs(it.waiting_since - ago(20)) < 2
    assert it.detail["message_count"] == 3
    assert it.detail["reply"]["references"] == ["<a1@x.com>", "<r1@acme.io>", "<a2@x.com>"]


def test_cc_only_is_not_waiting():
    f = FakeIMAP({"INBOX": {1: mail("c1@x.com", to="lead@acme.io, a@acme.io", cc=ME,
                                    subject="Sprint notes")}})
    items, _ = make(f, common={"flag_important_mail": False}).scan(SINCE, None)
    assert items == []


def test_mailing_list_and_noreply_are_skipped():
    f = FakeIMAP({"INBOX": {
        1: mail("l1@x.com", to=ME, subject="Weekly digest",
                extra="List-Id: all-eng <all-eng.acme.io>"),
        2: mail("n1@x.com", frm="GitHub <noreply@github.com>", to=ME, subject="PR merged"),
        3: mail("b1@x.com", to=ME, subject="Hello", extra="Precedence: bulk"),
        4: mail("s1@x.com", to=ME, subject="Out of office", extra="Auto-Submitted: auto-replied"),
    }})
    items, _ = make(f).scan(SINCE, None)
    assert items == []


# ── important ───────────────────────────────────────────────────────────

def test_important_by_keyword_on_a_list_mail():
    f = FakeIMAP({"INBOX": {1: mail("k1@x.com", frm="Ravi Kumar <ravi@acme.io>",
                                    to="all-eng@acme.io",
                                    subject="[Security] Mandatory token rotation by 12-20",
                                    extra="List-Id: all-eng <all-eng.acme.io>")}})
    items, _ = make(f).scan(SINCE, None)
    (it,) = items
    assert it.kind == "important" and it.section == "Important updates"
    assert not it.needs_reply and it.detail["reason"] == "keyword: security"
    assert "all-eng" in it.detail["where"] and it.ai_summary is None


def test_keyword_needs_a_word_match_and_flag_off_disables():
    f = FakeIMAP({"INBOX": {1: mail("k1@x.com", to="team@acme.io",
                                    subject="Insecurity of the week")}})
    assert make(f).scan(SINCE, None)[0] == []
    f2 = FakeIMAP({"INBOX": {1: mail("k2@x.com", to="team@acme.io", subject="Invoice 42")}})
    assert make(f2, common={"flag_important_mail": False}).scan(SINCE, None)[0] == []
    assert make(f2).scan(SINCE, None)[0][0].detail["reason"] == "keyword: invoice"


def test_important_by_vip_domain_and_custom_keywords():
    f = FakeIMAP({"INBOX": {1: mail("v1@x.com", frm="CEO <ceo@board.acme.io>",
                                    to="team@acme.io", subject="Thoughts"),
                            2: mail("v2@x.com", to="team@acme.io", subject="Kickoff",
                                    frm="pm@else.com")}})
    items, _ = make(f, {"vip_senders": ["@acme.io"], "keywords": ["kickoff"]}).scan(SINCE, None)
    why = sorted(i.detail["reason"] for i in items)
    assert why == ["VIP sender", "keyword: kickoff"]


def test_cc_on_small_thread_is_important_but_big_cc_is_not():
    small = FakeIMAP({"INBOX": {1: mail("c1@x.com", to="lead@acme.io", cc=ME,
                                        subject="Design call")}})
    (it,) = make(small).scan(SINCE, None)[0]
    assert it.kind == "important" and "Cc" in it.detail["reason"]
    many = ", ".join(f"p{i}@acme.io" for i in range(8))
    big = FakeIMAP({"INBOX": {1: mail("c2@x.com", to=many, cc=ME, subject="Design call")}})
    assert make(big).scan(SINCE, None)[0] == []


def test_waiting_thread_is_not_also_important():
    f = FakeIMAP({"INBOX": {1: mail("a1@x.com", subject="Approval needed")}})
    items, _ = make(f).scan(SINCE, None)
    assert [i.kind for i in items] == ["needs_reply"]


# ── cursor ──────────────────────────────────────────────────────────────

def test_uid_cursor_fetches_only_new_mail():
    f = FakeIMAP({"INBOX": {1: mail("a1@x.com", subject="One")}})
    s = make(f)
    _, cur = s.scan(SINCE, None)
    items, cur2 = s.scan(SINCE, cur)
    assert items == [] and cur2["folders"]["INBOX"]["last_uid"] == 1
    assert f.searches[-2][1][:2] == ("UID", "2:*")
    assert f.fetched.count(("INBOX", 1)) == 1
    f.add("INBOX", 2, mail("b1@x.com", subject="Two"))
    items3, cur3 = s.scan(SINCE, cur2)
    assert [i.title for i in items3] == ["Two"] and cur3["folders"]["INBOX"]["last_uid"] == 2


def test_uidvalidity_change_rescans_folder():
    f = FakeIMAP({"INBOX": {1: mail("a1@x.com", subject="One")}})
    s = make(f)
    _, cur = s.scan(SINCE, None)
    f.validity["INBOX"] = "999"
    items, cur2 = s.scan(SINCE, cur)
    assert [i.title for i in items] == ["One"]          # re-read, same stable id
    assert cur2["folders"]["INBOX"] == {"uidvalidity": "999", "last_uid": 1}
    assert f.searches[-2][1][0] == "SINCE"


def test_search_is_server_side_since_and_reads_are_peek_readonly():
    old = mail("o1@x.com", subject="Old", at=ago(20 * 24 * 60))
    f = FakeIMAP({"INBOX": {1: old, 2: mail("n1@x.com", subject="New")}})
    items, _ = make(f).scan(SINCE, None)
    assert [i.title for i in items] == ["New"]
    assert ("INBOX", 1) not in f.fetched
    assert all("BODY.PEEK" in s for s in f.fetch_specs)
    assert all(f.readonly) and f.closed and f.logged_out


def test_max_messages_keeps_newest_and_broken_message_is_skipped():
    box = {u: mail(f"m{u}@x.com", subject=f"S{u}", at=ago(100 - u)) for u in range(1, 8)}
    f = FakeIMAP({"INBOX": box}, broken={6})
    items, cur = make(f, {"max_messages": 3}).scan(SINCE, None)
    assert sorted(i.title for i in items) == ["S5", "S7"]
    assert cur["folders"]["INBOX"]["last_uid"] == 7


def test_deadline_stops_and_resumes(monkeypatch):
    box = {u: mail(f"m{u}@x.com", subject=f"S{u}") for u in range(1, 4)}
    f = FakeIMAP({"INBOX": box})
    monkeypatch.setattr(src_mod, "SCAN_DEADLINE_S", -1.0)
    items, cur = make(f).scan(SINCE, None)
    assert items == [] and cur["folders"]["INBOX"]["last_uid"] == 0


# ── threading / decoding / folders ──────────────────────────────────────

def test_threading_by_references_and_subject_fallback():
    f = FakeIMAP({"INBOX": {
        1: mail("root@x.com", subject="Plan", at=ago(50), to="team@acme.io"),
        2: mail("r2@x.com", subject="Re: Plan", at=ago(40), refs="root@x.com",
                irt="root@x.com", frm="Ann <ann@x.com>", to="team@acme.io"),
        3: mail("r3@x.com", subject="RE: Re: Plan", at=ago(30), frm="Bob <bob@x.com>"),
    }})
    items, cur = make(f).scan(SINCE, None)
    (it,) = items
    assert it.detail["message_count"] == 3 and it.title == "Plan"
    assert [m["who"] for m in it.detail["thread"]] == ["Diego Ruiz", "Ann", "Bob"]
    assert it.detail["thread_id"] == "<root@x.com>"
    assert len(cur["threads"]) == 1


def test_thread_continues_across_scans_by_references():
    f = FakeIMAP({"INBOX": {1: mail("root@x.com", subject="Plan", to="team@acme.io")}})
    s = make(f)
    _, cur = s.scan(SINCE, None)
    f.add("INBOX", 2, mail("r2@x.com", subject="Re: Plan", refs="root@x.com",
                           irt="root@x.com", at=ago(5)))
    items, cur2 = s.scan(SINCE, cur)
    (it,) = items
    assert it.needs_reply and it.detail["message_count"] == 2 and len(cur2["threads"]) == 1


def test_encoded_headers_and_charsets():
    body_qp = "Gr=FC=DFe aus M=FCnchen"
    f = FakeIMAP({"INBOX": {
        1: mail("e1@x.com", frm="=?UTF-8?B?SsO8cmdlbiBNw7xsbGVy?= <jm@x.de>",
                subject="=?iso-8859-1?Q?Angebot_f=FCr_Q1?=", body=body_qp,
                ctype="text/plain; charset=iso-8859-1", cte="quoted-printable"),
        2: mail("h1@x.com", subject="Html only", body="<html><style>p{}</style><p>Hi&nbsp;"
                "<b>there</b></p><script>x()</script></html>",
                ctype="text/html; charset=utf-8"),
    }})
    items = {i.title: i for i in make(f).scan(SINCE, None)[0]}
    a = items["Angebot für Q1"]
    assert a.author["name"] == "Jürgen Müller" and a.snippet == "Grüße aus München"
    assert items["Html only"].snippet == "Hi there"


def test_quoted_history_is_trimmed_from_snippet():
    body = "Sounds good.\r\n\r\nOn Mon, Dec 1, Mani wrote:\r\n> old text\r\n> more"
    f = FakeIMAP({"INBOX": {1: mail("q1@x.com", body=body)}})
    assert make(f).scan(SINCE, None)[0][0].snippet == "Sounds good."


def test_sent_folder_detection_and_override():
    s = make(FakeIMAP())
    assert s._sent_folder(FakeIMAP(sent_name="Gesendet"), None) == "Gesendet"
    assert s._sent_folder(FakeIMAP(sent_name="Sent Items", sent_flag=False), None) == "Sent Items"
    assert s._sent_folder(FakeIMAP(sent_name="Other", sent_flag=False), None) == ""
    s2 = make(FakeIMAP(), {"sent_folder": "Mine/Out"})
    assert s2._sent_folder(FakeIMAP(), None) == "Mine/Out"


def test_missing_folder_raises_for_the_scanner():
    f = FakeIMAP()
    with pytest.raises(RuntimeError):
        make(f, {"folders": ["Nope"]}).scan(SINCE, None)


def test_no_identity_never_waits():
    f = FakeIMAP({"INBOX": {1: mail("a1@x.com")}})
    s = make(f, me=())
    assert kinds(s.scan(SINCE, None)[0]).get("needs_reply") is None


def test_identity_and_configured(monkeypatch):
    monkeypatch.setenv("AIFORGE_IMAP_HOST", "imap.acme.io")
    monkeypatch.setenv("AIFORGE_IMAP_USER", "Mani@Acme.io")
    monkeypatch.setenv("AIFORGE_SMTP_FROM", "Mani K <mani@acme.io>")
    monkeypatch.delenv("AIFORGE_SMTP_USER", raising=False)
    monkeypatch.delenv("AIFORGE_EMAIL_DISABLE", raising=False)
    s = EmailActionsSource({"aliases": ["mk@acme.io", "junk"]}, {})
    me = s.identity()
    assert me["ok"] and me["emails"] == ["mani@acme.io", "mk@acme.io"]
    assert me["display"] == "Mani K" and s.configured()
    assert s.scope() == "IMAP · INBOX"
    monkeypatch.setenv("AIFORGE_EMAIL_DISABLE", "1")
    assert not s.configured()


def test_settings_declare_list_keys():
    from aiforge_core.actions import settings, sources
    sources.register(EmailActionsSource)
    got = settings.put({"sources": {"email": {"folders": "INBOX, Projects/AIForge",
                                              "vip_senders": "boss@acme.io"}}})
    e = got["sources"]["email"]
    assert e["folders"] == ["INBOX", "Projects/AIForge"]
    assert e["vip_senders"] == ["boss@acme.io"] and "invoice" in e["keywords"]


# ── email_send in-thread reply ─────────────────────────────────────────

class _SMTP:
    last = None

    def __init__(self, *a, **k):
        _SMTP.last = self

    def ehlo(self, *a):
        pass

    def starttls(self, *a, **k):
        pass

    def login(self, *a):
        pass

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.sent = msg

    def quit(self):
        pass


@pytest.fixture
def smtp(monkeypatch):
    monkeypatch.setenv("AIFORGE_SMTP_HOST", "smtp.internal")
    monkeypatch.setenv("AIFORGE_SMTP_USER", "bot@company.com")
    monkeypatch.setenv("AIFORGE_SMTP_PASSWORD", "x")
    monkeypatch.delenv("AIFORGE_SMTP_STARTTLS", raising=False)
    monkeypatch.delenv("AIFORGE_EMAIL_DISABLE", raising=False)
    monkeypatch.setattr("smtplib.SMTP", _SMTP)


def test_send_reply_sets_thread_headers(smtp):
    from aiforge_core.runtime.tools import email_tool as et
    out = et.email_send({"to": "diego@vendor.com", "subject": "Re: Contract", "body": "Yes.",
                         "in_reply_to": "<a2@x.com>",
                         "references": ["<a1@x.com>", "<r1@acme.io>"]})
    assert out["ok"] and out["in_reply_to"] == "<a2@x.com>"
    m = _SMTP.last.sent
    assert m["In-Reply-To"] == "<a2@x.com>"
    assert m["References"] == "<a1@x.com> <r1@acme.io> <a2@x.com>"


def test_send_reply_bare_id_and_injection_dropped(smtp):
    from aiforge_core.runtime.tools import email_tool as et
    et.email_send({"to": "a@b.com", "subject": "s", "body": "b", "in_reply_to": "abc@x.com"})
    assert _SMTP.last.sent["References"] == "<abc@x.com>"
    out = et.email_send({"to": "a@b.com", "subject": "s", "body": "b",
                         "in_reply_to": "<x@y>\r\nBcc: evil@z.com"})
    assert out["ok"] and _SMTP.last.sent["In-Reply-To"] is None and "in_reply_to" not in out


def test_send_without_thread_args_is_unchanged(smtp):
    from aiforge_core.runtime.tools import email_tool as et
    out = et.email_send({"to": "a@b.com", "subject": "s", "body": "b"})
    assert set(out) == {"ok", "to", "cc", "subject"}
    assert _SMTP.last.sent["In-Reply-To"] is None and _SMTP.last.sent["References"] is None
