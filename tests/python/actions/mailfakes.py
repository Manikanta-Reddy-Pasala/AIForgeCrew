"""A fake IMAP server (imaplib.IMAP4-shaped) for the mail sorting tests:
capability variants (MOVE / UIDPLUS / neither), hierarchy delimiter,
NAMESPACE prefix, LIST / CREATE, EXAMINE vs SELECT, UID SEARCH (ALL, SINCE,
HEADER Message-ID), multi-UID FETCH (FLAGS, HEADER, TEXT partial), UID MOVE /
COPY (+COPYUID with UIDPLUS) / STORE / EXPUNGE. A bare EXPUNGE or a write in
an EXAMINEd folder fails the test. Nothing here reaches a network."""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime


def mail(mid, *, frm, subject, to="mani@acme.io", at=None, extra=(), body="Hello",
         ctype="text/plain; charset=utf-8") -> bytes:
    at = time.time() - 3600 if at is None else at
    h = [f"Message-ID: <{mid}>", f"From: {frm}", f"To: {to}", f"Subject: {subject}",
         "Date: " + format_datetime(datetime.fromtimestamp(at, timezone.utc)),
         *extra, "MIME-Version: 1.0", f"Content-Type: {ctype}"]
    return ("\r\n".join(h) + "\r\n\r\n" + body + "\r\n").encode("utf-8")


def _expand(s: str) -> "list[int]":
    out = []
    for part in s.split(","):
        if ":" in part:
            a, b = (int(x) for x in part.split(":"))
            out.extend(range(min(a, b), max(a, b) + 1))
        else:
            out.append(int(part))
    return out


def _unq(q: str) -> str:
    if q.startswith('"') and q.endswith('"'):
        return q[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return q


class FakeMailServer:
    def __init__(self, folders=None, *, caps=("IMAP4REV1", "MOVE", "UIDPLUS"),
                 delim="/", prefix="", sent_name="Sent", sent_flag=True):
        self.caps = tuple(caps)
        self.capabilities = ("IMAP4REV1",)        # pre-login, like Dovecot
        self.delim, self.prefix = delim, prefix
        self.sent_name, self.sent_flag = sent_name, sent_flag
        self.boxes: dict[str, dict] = {}
        self._box("INBOX")
        self._box(sent_name)
        for name, msgs in (folders or {}).items():
            self._box(name)
            for raw in msgs:
                self.add(name, raw)
        self.selected = None
        self.readonly = True
        self.log: list[tuple] = []           # every command
        self.writes: list[tuple] = []        # mailbox-changing commands
        self.creates: list[str] = []
        self.selects: list[tuple[str, bool]] = []
        self._codes: dict[str, list] = {}

    # ── setup helpers ──
    def _box(self, name):
        return self.boxes.setdefault(name, {"validity": 1000 + len(self.boxes),
                                            "next": 1, "msgs": {}})

    def add(self, folder, raw, flags=()):
        b = self._box(folder)
        uid = b["next"]
        b["next"] += 1
        b["msgs"][uid] = {"raw": raw, "flags": set(flags)}
        return uid

    def subjects(self, folder) -> "list[str]":
        out = []
        for m in self.boxes.get(folder, {"msgs": {}})["msgs"].values():
            s = re.search(rb"^Subject: (.*?)\r$", m["raw"], re.M)
            out.append(s.group(1).decode() if s else "")
        return sorted(out)

    # ── imaplib surface ──
    def capability(self):
        return "OK", [" ".join(self.caps).encode()]

    def namespace(self):
        if not self.prefix:
            return "OK", [b'(("" "' + self.delim.encode() + b'")) NIL NIL']
        return "OK", [('(("%s" "%s")) NIL NIL' % (self.prefix, self.delim)).encode()]

    def list(self, *a):
        lines = []
        for name in self.boxes:
            flags = "\\HasNoChildren"
            if name == self.sent_name and self.sent_flag:
                flags += " \\Sent"
            lines.append(f'({flags}) "{self.delim}" "{name}"'.encode())
        return "OK", lines

    def create(self, q):
        name = _unq(q)
        self.log.append(("CREATE", name))
        if name in self.boxes:
            return "NO", [b"[ALREADYEXISTS] exists"]
        if self.prefix and not name.startswith(self.prefix) and name != "INBOX":
            return "NO", [b"[CANNOT] outside the personal namespace"]
        self.creates.append(name)
        self.writes.append(("CREATE", name))
        self._box(name)
        return "OK", [b"created"]

    def append(self, q, flags, when, raw):
        name = _unq(q)
        if name not in self.boxes:
            return "NO", [b"[TRYCREATE] no such mailbox"]
        self.writes.append(("APPEND", name))
        self.add(name, raw, flags.strip("()").split())
        return "OK", [b"APPEND completed"]

    def subscribe(self, q):
        return "OK", [b""]

    def select(self, q, readonly=False):
        name = _unq(q)
        self.selects.append((name, readonly))
        self.log.append(("EXAMINE" if readonly else "SELECT", name))
        if name not in self.boxes:
            return "NO", [b"no such mailbox"]
        self.selected, self.readonly = name, readonly
        return "OK", [str(len(self.boxes[name]["msgs"])).encode()]

    def response(self, code):
        return code, self._codes.pop(code, [None])

    def _write(self, what):
        assert self.selected and not self.readonly, f"{what} in an EXAMINEd folder"
        self.writes.append((what, self.selected))

    def uid(self, cmd, *args):
        cmd = cmd.upper()
        self.log.append(("UID " + cmd, self.selected, args))
        box = self.boxes[self.selected]
        msgs = box["msgs"]
        if cmd == "SEARCH":
            a = list(args)
            if a == ["ALL"]:
                hits = sorted(msgs)
            elif a[0] == "SINCE":
                since = datetime.strptime(a[1], "%d-%b-%Y").replace(
                    tzinfo=timezone.utc).timestamp()
                hits = []
                for u, m in sorted(msgs.items()):
                    d = re.search(rb"^Date: (.+?)\r$", m["raw"], re.M)
                    if d and parsedate_to_datetime(d.group(1).decode()).timestamp() >= since:
                        hits.append(u)
            elif a[0] == "HEADER" and a[1].lower() == "message-id":
                want = _unq(a[2]).encode()
                hits = [u for u, m in sorted(msgs.items())
                        if re.search(rb"^Message-ID: " + re.escape(want) + rb"\r$",
                                     m["raw"], re.M | re.I)]
            elif a[0] in ("SUBJECT", "FROM", "TEXT"):
                want = _unq(a[1]).lower().encode()
                hits = []
                for u, m in sorted(msgs.items()):
                    f = re.search(rb"^" + a[0].encode() + rb": (.*?)\r$", m["raw"], re.M | re.I)
                    if want in (m["raw"].lower() if a[0] == "TEXT" else
                                f.group(1).lower() if f else b""):
                        hits.append(u)
            else:
                raise AssertionError(a)
            return "OK", [" ".join(map(str, hits)).encode()]
        if cmd == "FETCH":
            spec = args[1]
            assert "PEEK" in spec, "fetch must never mark mail read"
            out = []
            for u in _expand(args[0]):
                if u not in msgs:
                    continue
                raw = msgs[u]["raw"]
                head, _, body = raw.partition(b"\r\n\r\n")
                part = (head + b"\r\n\r\n" if "HEADER" in spec
                        else body if "TEXT" in spec else raw)
                m = re.search(r"<0\.(\d+)>", spec)
                if m:
                    part = part[:int(m.group(1))]
                flags = " ".join(sorted(msgs[u]["flags"])).encode()
                out.append((b"%d (UID %d FLAGS (%s) BODY[] {%d}" % (u, u, flags, len(part)),
                            part))
                out.append(b")")
            return "OK", out
        if cmd in ("MOVE", "COPY"):
            if cmd == "MOVE" and "MOVE" not in self.caps:
                return "BAD", [b"unknown command"]
            if cmd == "MOVE":
                self._write("MOVE")
            dest = _unq(args[1])
            if dest not in self.boxes:
                return "NO", [b"[TRYCREATE] no such mailbox"]
            src, dst = [], []
            for u in _expand(args[0]):
                if u not in msgs:
                    continue
                nu = self.add(dest, msgs[u]["raw"], msgs[u]["flags"])
                src.append(u)
                dst.append(nu)
                if cmd == "MOVE":
                    del msgs[u]
            if cmd == "COPY":
                self.writes.append(("COPY", self.selected))
            if "UIDPLUS" in self.caps and src:
                d = self.boxes[dest]
                self._codes["COPYUID"] = [("%d %s %s" % (
                    d["validity"], ",".join(map(str, src)), ",".join(map(str, dst)))).encode()]
            return "OK", [None]
        if cmd == "STORE":
            self._write("STORE")
            op, flag = args[1], args[2].strip("()")
            for u in _expand(args[0]):
                if u in msgs:
                    (msgs[u]["flags"].add if op.startswith("+")
                     else msgs[u]["flags"].discard)(flag)
            return "OK", [None]
        if cmd == "EXPUNGE":
            assert "UIDPLUS" in self.caps, "UID EXPUNGE needs UIDPLUS"
            self._write("UID EXPUNGE")
            for u in _expand(args[0]):
                if u in msgs and "\\Deleted" in msgs[u]["flags"]:
                    del msgs[u]
            return "OK", [None]
        raise AssertionError(cmd)

    def expunge(self):
        raise AssertionError("a bare EXPUNGE could remove other deleted mail")

    def store(self, *a):
        raise AssertionError("sequence-number STORE is never used")

    def close(self):
        self.log.append(("CLOSE",))

    def logout(self):
        self.log.append(("LOGOUT",))


class FakeClient:
    """Stands in for ``ImapClient``: config host + the fake server."""

    def __init__(self, srv, host="127.0.0.1"):
        self.srv, self.host = srv, host

    def conf(self):
        return {"host": self.host}

    @staticmethod
    def disabled():
        import os
        return str(os.environ.get("AIFORGE_EMAIL_DISABLE", "")).lower() in ("1", "true", "yes", "on")

    def open(self):
        return self.srv


# ── real-looking notification headers ──────────────────────────────────

def jira_cloud(n=1, key="AF-512"):
    return mail(f"JIRA.10042.1765800300000.{n}.1765800300456@Atlassian.JIRA",
                frm='"Priya Raman (Jira)" <jira@acme.atlassian.net>',
                subject=f"[JIRA] ({key}) Standalone DC should reduce stock #{n}",
                extra=["X-JIRA-FingerPrint: 3f1c2b0a9d8e7f6a5b4c3d2e1f0a9b8c",
                       "Auto-Submitted: auto-generated",
                       "In-Reply-To: <JIRA.10042.1765800300000@Atlassian.JIRA>"])


def jira_server(n=1):
    return mail(f"JIRA.123456.1600000000000.{n}.1600000001000@jira.acme.io",
                frm='"Arjun Mehta (JIRA)" <jira@acme.io>',
                subject=f"[JIRA] Commented: (OPS-7) Disk full on build agent {n}",
                extra=["In-Reply-To: <JIRA.123456.1600000000000@jira.acme.io>",
                       "References: <JIRA.123456.1600000000000@jira.acme.io>"])


def confluence_cloud(n=1):
    return mail(f"{n}.f00d@acme.atlassian.net",
                frm='"Priya Raman (Confluence)" <confluence@acme.atlassian.net>',
                subject=f"[Confluence] Priya Raman edited Payments retry design v{n}",
                extra=["Auto-Submitted: auto-generated", "Precedence: bulk",
                       "X-Atlassian-Content-Type: page"])


def confluence_server(n=1):
    return mail(f"1876543.{n}.1600000000000.JavaMail.confluence@wiki.acme.io",
                frm='"Arjun Mehta (Confluence)" <confluence@acme.io>',
                subject=f"[Confluence] ENG > Release checklist {n}")


def atlassian_unknown(n=1):
    """An Atlassian notification sender whose product only the body says."""
    return mail(f"note.{n}@acme.atlassian.net", frm='"Atlassian" <noreply@acme.atlassian.net>',
                subject=f"Weekly activity {n}",
                body="See https://acme.atlassian.net/wiki/spaces/ENG/pages/123/Release for details")


def teams(n=1):
    return mail(f"teams.{n}@email.teams.microsoft.com",
                frm='"Microsoft Teams" <noreply@email.teams.microsoft.com>',
                subject=f"Priya Raman sent you a message {n}",
                extra=["X-MS-Exchange-Organization-AuthAs: Anonymous",
                       "X-Microsoft-Teams-Notification: missedActivity"])


def teams_display(n=1):
    return mail(f"teams-d.{n}@microsoft.com",
                frm='"Arjun Mehta in Microsoft Teams" <no-reply@microsoft.com>',
                subject="You have 3 new messages in Payments squad")


def human_jira_key():
    return mail("h1@vendor.com", frm="Diego Ruiz <diego@vendor.com>",
                subject="Re: AF-512 backfill - can we close it in Jira/Confluence?",
                body="See https://acme.atlassian.net/browse/AF-512 please")


def human_teams():
    return mail("h2@acme.io", frm="Arjun Mehta <arjun@acme.io>",
                subject="Teams offsite: everyone missed messages, new activity in Teams?",
                body="Let's talk in Microsoft Teams tomorrow.")


def newsletter():
    return mail("nl1@news.vendor.com", frm='"DevTools Weekly" <news@news.vendor.com>',
                subject="This week: Jira tips, Confluence tricks and Microsoft Teams bots",
                extra=["List-Id: <weekly.news.vendor.com>",
                       "List-Unsubscribe: <https://news.vendor.com/u>", "Precedence: bulk"])


def atlassian_newsletter():
    return mail("nl2@am.atlassian.com", frm='"Atlassian" <info@am.atlassian.com>',
                subject="What's new in Jira and Confluence",
                extra=["List-Id: <newsletter.am.atlassian.com>",
                       "List-Unsubscribe: <https://am.atlassian.com/u>"])
