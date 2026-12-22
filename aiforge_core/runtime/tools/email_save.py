"""Putting mail INTO the user's own mailbox (IMAP APPEND): a copy of what was
sent, and drafts to finish in Outlook. SMTP only delivers; a mail program saves
its own copy, and so must we. Nothing here contacts anyone else.
"""
from __future__ import annotations

import contextlib
import imaplib
import os
import time
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import make_msgid, parseaddr

DRAFT_NAMES = ("drafts", "draft", "entwürfe", "brouillons", "borradores")
# These save what their SMTP server sends; a second copy would only double it.
_SAVES_ITSELF = ("gmail.com", "googlemail.com", "office365.com", "outlook.com")


def new_id(sender: str) -> str:
    """A Message-ID under the sender's domain (never this machine's name)."""
    return make_msgid(domain=parseaddr(sender)[1].rpartition("@")[2] or "localhost")


def find_folder(folders, flag: str, names) -> str:
    """The mailbox flagged ``flag``, else the first usual name at the top
    level (or right under INBOX), "" when there is none."""
    for flags, _d, name in folders:
        if flag in flags.split():
            return name
    for want in names:
        for _f, d, name in folders:
            if name.lower() in (want.lower(), f"inbox{d}{want}".lower() if d else ""):
                return name
    return ""


def sent_folder(folders) -> str:
    from aiforge_core.actions import settings
    from aiforge_core.actions.sources.email import SENT_NAMES
    chosen = str(settings.source("email").get("sent_folder") or "").strip()
    return chosen or find_folder(folders, "\\sent", SENT_NAMES)


def _append(pick, flags: str, msg: EmailMessage) -> str:
    """Save ``msg`` in the folder ``pick(folders)`` names, unless a mail with
    its Message-ID is there. Returns the folder; raises when not saved."""
    from aiforge_core.actions import mail_sort as ms
    from aiforge_core.net import egress

    from . import email_tool as et
    c = et._imap_conf()
    if not c["host"]:
        raise LookupError("no IMAP host set in Settings → Integrations → Email")
    refusal = egress.allow("email", c["host"], method="POST")
    if refusal is not None:
        raise PermissionError(refusal.get("hint") or refusal.get("error"))
    srv = et._imap_connect(c)
    try:
        if c["user"]:
            srv.login(c["user"], c["password"])
        folder = pick(ms.list_folders(srv))
        if not folder:
            raise LookupError("no such folder in the mailbox")
        mid = str(msg["Message-ID"] or "")
        if mid and ms._ok(srv.select(ms._q(folder), readonly=True)[0]):
            typ, data = srv.uid("SEARCH", "HEADER", "Message-ID", ms._q(mid))
            if ms._ok(typ) and data and data[0] and data[0].split():
                return folder
        typ, data = srv.append(ms._q(folder), flags, imaplib.Time2Internaldate(time.time()),
                               msg.as_bytes(policy=SMTP))
        if not ms._ok(typ):
            raise RuntimeError(f"the mail server refused it: {data!r}"[:200])
        return folder
    finally:
        with contextlib.suppress(Exception):
            srv.logout()


def save_sent(msg: EmailMessage, bcc: "list[str]", smtp_host: str) -> dict:
    """After a send: ``{"saved_to"}``, ``{"not_saved": why}``, or ``{}`` when
    there is nothing to do. Never raises: the mail is out either way."""
    from aiforge_core.net import egress

    from . import email_tool as et
    host = smtp_host.lower()
    if (os.environ.get("AIFORGE_EMAIL_SAVE_SENT") or "1").strip() == "0" \
            or not et._imap_conf()["host"] \
            or any(host == h or host.endswith("." + h) for h in _SAVES_ITSELF):
        return {}
    try:
        if bcc:                                 # only my own copy names them
            msg["Bcc"] = ", ".join(bcc)
        with egress.mailbox_write("copy of a sent email"):
            return {"saved_to": _append(sent_folder, "(\\Seen)", msg)}
    except Exception as exc:  # noqa: BLE001
        return {"not_saved": f"sent, but no copy in the Sent folder: {exc}"}


def email_draft(args: dict, _cwd: "str | None" = None) -> dict:
    """Save an email in the mailbox's Drafts folder; nothing is sent. Takes
    what email_send takes; ``to`` may be left open."""
    from . import email_tool as et
    if et._disabled():
        return {"ok": False, "error": et._EMAIL_DISABLED_AIFORGE_EMAIL}
    to, cc = et._as_list(args.get("to")), et._as_list(args.get("cc"))
    bcc = et._as_list(args.get("bcc"))
    if not (str(args.get("body") or "").strip() or args.get("html")):
        return {"ok": False, "error": "missing 'body'"}
    try:
        c = et._smtp_conf()
        c["from"] = et.sender_address(c) or et._imap_conf()["user"]
        msg = et._build_message(c, args, to, cc)
        if bcc:
            msg["Bcc"] = ", ".join(bcc)
        folder = _append(lambda f: find_folder(f, "\\drafts", DRAFT_NAMES),
                         "(\\Draft \\Seen)", msg)
        return {"ok": True, "sent": False, "saved_to": folder, "to": to, "cc": cc,
                "subject": str(args.get("subject") or "")}
    except Exception as exc:  # noqa: BLE001 — never raise into the agent loop
        from aiforge_core.net import tls
        return {"ok": False, "error": "draft not saved: " + tls.friendly_error(exc, "email")}


__all__ = ["email_draft", "find_folder", "new_id", "save_sent", "sent_folder"]
