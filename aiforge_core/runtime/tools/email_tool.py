"""Email tool — send (SMTP) / read (IMAP) messages for the agent.

Mirrors the Jira/Confluence integration tools: config comes from env, every
function returns ``{"ok": bool, ...}`` and NEVER raises into the agent loop, and
an unconfigured integration soft-fails with a clear, actionable error.

This talks to the operator's OWN mail provider (SMTP/IMAP), a deliberate,
config-gated integration — it is NOT arbitrary web egress, so it does NOT go
through the SSRF web-fetch lockdown (``guard_public_url``). It is gated purely
on config presence (unset host ⇒ disabled) plus a master kill switch
(``AIFORGE_EMAIL_DISABLE=1``). Credentials are never logged.

Config resolves like Jira/GitLab: the env var WINS, else the value persisted
from the Settings → Integrations "Email" panel (stored under key ``email`` in
``integrations.json``). This keeps offline/env-only deployments working while
letting the UI drive config with no secrets in the repo.

Config (env  ·  UI-store key):
  SMTP (send):
    AIFORGE_SMTP_HOST      · smtp_host      mail submission host (unset ⇒ send off)
    AIFORGE_SMTP_PORT      · smtp_port      default 587
    AIFORGE_SMTP_USER      · smtp_user      login user
    AIFORGE_SMTP_PASSWORD  · smtp_password  login password / app token
    AIFORGE_SMTP_FROM      · smtp_from      From address (default = SMTP_USER)
    AIFORGE_SMTP_STARTTLS  · smtp_starttls  "1" (default) STARTTLS · "0" ⇒ implicit SSL
    AIFORGE_SMTP_PLAIN     · smtp_plain     "1" ⇒ no encryption, no login: an internal
                                            relay (often port 25); wins over STARTTLS
  IMAP (read):
    AIFORGE_IMAP_HOST      · imap_host      mailbox host (unset ⇒ read off)
    AIFORGE_IMAP_PORT      · imap_port      default 993
    AIFORGE_IMAP_USER      · imap_user      login user (default = the SMTP login)
    AIFORGE_IMAP_PASSWORD  · imap_password  login password / app token
    AIFORGE_IMAP_SSL       · imap_ssl       "1" (default) ⇒ IMAP4_SSL · "0" ⇒ plain
  AIFORGE_EMAIL_SAVE_SENT=0  no copy of sent mail in the Sent folder (needs IMAP)
  AIFORGE_EMAIL_DISABLE=1    master kill switch — both tools report disabled
"""
from __future__ import annotations

import email as _email
import contextlib
import re
import os
import smtplib
from email.message import EmailMessage

from aiforge_core.net import mail_exit as _mail

from . import _http_integration as _http

_EMAIL_DISABLED_AIFORGE_EMAIL = 'email disabled (AIFORGE_EMAIL_DISABLE=1)'

_TIMEOUT_S = 30
_SNIPPET_CAP = 500

_truthy = _http.truthy


# ─────────────────────────── config ─────────────────────────────────

def _disabled() -> bool:
    return _truthy(os.environ.get("AIFORGE_EMAIL_DISABLE", ""))


def _stored() -> dict:
    """UI-persisted email settings (empty when the store/entry is absent)."""
    try:
        from aiforge_core.config import integrations
        return integrations.get("email")
    except Exception:  # noqa: BLE001
        return {}


def _str_conf(env_name: str, stored_val, default: str = "") -> str:
    """Env var WINS, else the stored value, else ``default``."""
    v = (os.environ.get(env_name) or "").strip()
    if v:
        return v
    if stored_val is not None and str(stored_val).strip():
        return str(stored_val).strip()
    return default


def _secret_conf(env_name: str, stored_val) -> str:
    """Password: env WINS (raw, unstripped), else stored value."""
    v = os.environ.get(env_name)
    if v:
        return v
    return stored_val if isinstance(stored_val, str) else ""


def _int_conf(env_name: str, stored_val, default: int) -> int:
    raw = (os.environ.get(env_name) or "").strip()
    if not raw and stored_val is not None:
        raw = str(stored_val).strip()
    try:
        return int(raw or default)
    except (ValueError, TypeError):
        return default


def _bool_conf(env_name: str, stored_val, default: bool) -> bool:
    """Env WINS when set (even to "0"), else the stored bool, else ``default``."""
    raw = os.environ.get(env_name)
    if raw is not None and raw != "":
        return _truthy(raw)
    if stored_val is not None:
        return bool(stored_val)
    return default


def _smtp_conf() -> dict:
    s = _stored()
    user = _str_conf("AIFORGE_SMTP_USER", s.get("smtp_user"))
    host, port = _mail.split_host(_str_conf("AIFORGE_SMTP_HOST", s.get("smtp_host")))
    return {
        "host": host,
        "port": _int_conf("AIFORGE_SMTP_PORT", s.get("smtp_port"), port or 587),
        "user": user,
        "password": _secret_conf("AIFORGE_SMTP_PASSWORD", s.get("smtp_password")),
        "from": _str_conf("AIFORGE_SMTP_FROM", s.get("smtp_from")) or user,
        "starttls": _bool_conf("AIFORGE_SMTP_STARTTLS", s.get("smtp_starttls"), True),
        "plain": _bool_conf("AIFORGE_SMTP_PLAIN", s.get("smtp_plain"), False),
    }


def _imap_conf() -> dict:
    s = _stored()
    host, port = _mail.split_host(_str_conf("AIFORGE_IMAP_HOST", s.get("imap_host")))
    ssl = _bool_conf("AIFORGE_IMAP_SSL", s.get("imap_ssl"), True)
    user = _str_conf("AIFORGE_IMAP_USER", s.get("imap_user"))
    password = _secret_conf("AIFORGE_IMAP_PASSWORD", s.get("imap_password"))
    # No IMAP username: the SMTP login (one mailbox, one account) — over TLS
    # only. Never a leftover IMAP password with the SMTP username.
    if host and ssl and not user:
        smtp = _smtp_conf()
        user, password = smtp["user"], smtp["password"]
    return {
        "host": host,
        "port": _int_conf("AIFORGE_IMAP_PORT", s.get("imap_port"), port or 993),
        "user": user,
        "password": password,
        "ssl": ssl,
    }


def _as_list(v) -> list[str]:
    """Coerce a str/list address field into a clean list of addresses."""
    if not v:
        return []
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return [s.strip() for s in str(v).split(",") if s.strip()]


# ─────────────────────────── send (SMTP) ────────────────────────────

_OWN: "dict[tuple, str]" = {}       # (imap host, user) -> address in Sent


def _mailbox_address() -> str:
    """My address as the mailbox's Sent folder shows it, "" when unknown. A
    corporate login (``DOMAIN\\user``) does not say what the address is."""
    c = _imap_conf()
    if not c["host"] or not c["user"]:
        return ""
    key = (c["host"], c["user"])
    if key not in _OWN:
        try:
            from .email_search import sent_from
            srv = _imap_connect(c)
            try:
                srv.login(c["user"], c["password"])
                found = sent_from(srv)
            finally:
                with contextlib.suppress(Exception):
                    srv.logout()
        except Exception:  # noqa: BLE001 — the caller says what to fill in
            return ""
        if not found:
            return ""
        _OWN[key] = found
    return _OWN[key]


def sender_address(c: "dict | None" = None) -> str:
    """The address mail goes out from: From, else the login when it is an
    address, else :func:`_mailbox_address`, else the bare login (some servers
    complete it)."""
    c = c or _smtp_conf()
    if c["from"] and (c["from"] != c["user"] or "@" in c["from"]):
        return c["from"]
    return _mailbox_address() or c["user"]


def _smtp_reply(exc: Exception) -> str:
    """The server's own words from an smtplib error."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "; ".join(f"{a}: {code} {_words(m)}" for a, (code, m) in exc.recipients.items())
    if isinstance(exc, smtplib.SMTPResponseException):
        return f"{exc.smtp_code} {_words(exc.smtp_error)}"
    return ""


def _words(m) -> str:
    return m.decode("utf-8", "replace") if isinstance(m, bytes) else str(m)


def _sender_refused(exc: Exception) -> bool:
    return bool(re.search(r"\b5\.7\.60\b|\b5\.1\.7\b|send ?as", _smtp_reply(exc), re.I))


def _send_error(exc: Exception, sender: str) -> str:
    """What the mail server said, and what to change."""
    said = _smtp_reply(exc)
    if not said:
        from aiforge_core.net import tls as _net_tls
        return _net_tls.friendly_error(exc, "email")
    if _sender_refused(exc):
        tip = (f"this login may not send as {sender}: set the From address in Settings → "
               "Integrations → Email to the mailbox's own address")
    elif re.search(r"\b5\.7\.5[47]\b|relay|not authenticated", said, re.I):
        tip = ("the server only sends for logged-in users here: set the SMTP username and "
               "password, usually with port 587 and STARTTLS")
    else:
        return f"the mail server refused it: {said}"
    return f"the mail server refused it: {said} — {tip}"


def _build_message(c: dict, args: dict, to: list, cc: list) -> EmailMessage:
    from email.utils import formatdate

    from .email_save import new_id
    msg = EmailMessage()
    msg["From"] = c["from"]
    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = str(args.get("subject") or "")
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = new_id(c["from"])       # the same on my own saved copy
    in_reply_to, references = _thread_headers(args)
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    body = str(args.get("body") or "")
    msg.set_content(body)
    html = args.get("html") or _markdown_html(body)
    if html:
        msg.add_alternative(str(html), subtype="html")
    return msg


_MSG_ID = re.compile(r"<[^<>\s]+>")


def _msg_ids(v) -> list[str]:
    """Message-IDs from a str (space/comma separated) or list; bare ids get
    their angle brackets. Anything with a line break is dropped (header
    injection)."""
    if not v:
        return []
    raw = v if isinstance(v, (list, tuple)) else [v]
    out: list[str] = []
    for x in raw:
        s = str(x or "")
        if "\r" in s or "\n" in s:
            continue
        found = _MSG_ID.findall(s)
        if not found:
            found = [f"<{t}>" for t in re.split(r"[\s,]+", s.strip()) if t]
        for mid in found:
            if mid not in out:
                out.append(mid)
    return out


def _thread_headers(args: dict) -> "tuple[str, str]":
    """``(In-Reply-To, References)`` header values for a reply in a thread
    (both "" when ``in_reply_to``/``references`` are not given).
    References defaults to the In-Reply-To id and always ends with it."""
    irt = _msg_ids(args.get("in_reply_to"))
    refs = _msg_ids(args.get("references"))
    parent = irt[-1] if irt else ""
    if parent and parent not in refs:
        refs.append(parent)
    return parent, " ".join(refs)


# Signs a body is Markdown. A lone "- " line or a quoted "> " reply is plain
# mail: it takes two different signs, or one strong one (heading, fence, bold,
# code, link), before an HTML part is added.
_MD_STRONG = re.compile(r"^\s{0,3}#{1,6}\s|^\s{0,3}```|\*\*[^*\n]+\*\*|`[^`\n]+`"
                        r"|\[[^\]\n]+\]\(https?://", re.M)
_MD_LIST = re.compile(r"(^\s{0,3}([-*+]|\d+[.)])\s.*\n){2,}", re.M)
_IMG = re.compile(r"<img\b[^>]*>|!\[[^\]]*\]\([^)]*\)", re.I)


def _markdown_html(body: str) -> str:
    """The HTML part for a Markdown body — the agent writes Markdown, and a
    text/plain mail showed the reader raw `**`, `#` and `- `. The plain part
    stays as written for clients that prefer text. "" for plain prose. Images
    are never embedded (a remote image in mail is a tracking pixel) — code that
    merely SHOWS an image tag is left alone."""
    if not body or not (_MD_STRONG.search(body) or _MD_LIST.search(body + "\n")):
        return ""
    import html as _html

    from aiforge_core.runtime.tools.confluence_format import md_to_storage
    code: list[str] = []

    def _keep(m: re.Match) -> str:
        code.append(m.group(0))
        return f"\uE100{len(code) - 1}\uE101"
    masked = _IMG.sub("", re.sub(r"```.*?```|`[^`\n]+`", _keep, body, flags=re.S))
    out = md_to_storage(re.sub(r"\uE100(\d+)\uE101", lambda m: code[int(m.group(1))], masked))
    # md_to_storage leaves ``` fences (raw) for Confluence's code macro; mail wants <pre>.
    out = re.sub(r"```[^\n]*\n(.*?)```",
                 lambda m: f"<pre><code>{_html.escape(m.group(1).rstrip())}</code></pre>",
                 out, flags=re.S)
    return ('<div style="font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;'
            f'font-size:14px;line-height:1.5">{out}</div>')


def _tls(c: dict):
    """A certificate-verifying TLS context for the mail host. The stdlib mail
    clients default to an UNVERIFIED context, which sent the mailbox password
    to whoever answered. Same trust rules as every other https call (custom CA
    bundle, pinned internal hosts)."""
    import ssl

    from aiforge_core.net import ssl as _net_ssl
    # scope "email": the Email card's "Don't verify TLS certificate" (or the
    # global switch) returns an UNVERIFIED context — see net.tls.
    return (_net_ssl.context_for(f"https://{c['host']}:{c['port']}", "email")
            or ssl.create_default_context())


def _smtp_open(c: dict):
    """A connected SMTP session, logged in when a user is set: STARTTLS,
    implicit SSL, or — for an internal relay (``plain``) — no encryption."""
    if c.get("plain"):
        # The password would cross the network readable: never send it.
        if c["user"]:
            raise ValueError("'No encryption' is for a relay without login: clear the "
                             "SMTP username (keep the From address), or use STARTTLS")
        if not c["from"]:
            raise ValueError("set the From address: a relay without login has no "
                             "username to take it from")
        return _mail.smtp(c["host"], c["port"], timeout=_TIMEOUT_S)
    srv = _mail.smtp(c["host"], c["port"], timeout=_TIMEOUT_S,
                     context=None if c["starttls"] else _tls(c))
    try:
        if c["starttls"]:
            srv.ehlo()
            try:
                srv.starttls(context=_tls(c))
            except smtplib.SMTPNotSupportedError as exc:
                raise OSError(f"{c['host']}:{c['port']} does not offer STARTTLS — for an "
                              "internal relay without login, turn on 'No encryption' in "
                              "the Email settings") from exc
            srv.ehlo()
        if c["user"]:
            srv.login(c["user"], c["password"])
    except BaseException:
        with contextlib.suppress(Exception):
            srv.close()
        raise
    return srv


def _deliver(c: dict, msg: EmailMessage, rcpt: list) -> dict:
    """Send ``msg``; the recipients the server refused (when it took others)."""
    srv = _smtp_open(c)
    try:
        # bcc kept out of the headers, still delivered
        return srv.send_message(msg, to_addrs=rcpt) or {}
    finally:
        with contextlib.suppress(Exception):
            srv.quit()


def email_send(args: dict, _cwd: str | None = None) -> dict:
    """Send an email via SMTP. ``args``: ``to`` (str|list, required),
    ``subject``, ``body`` (plain text or Markdown — Markdown also goes out as
    formatted HTML); optional ``html`` (wins), ``cc``, ``bcc``;
    ``in_reply_to`` (parent Message-ID) / ``references`` (str|list) send it
    as a reply in that thread."""
    if _disabled():
        return {"ok": False, "error": _EMAIL_DISABLED_AIFORGE_EMAIL}
    c = _smtp_conf()
    if not c["host"]:
        return {"ok": False,
                "error": "email not configured (set AIFORGE_SMTP_HOST/USER/PASSWORD)"}
    # Mail is the one channel that reaches a person who never asked for it, so
    # it is its own egress class AND always a write: an unattended run cannot
    # send unless the operator opted in.
    from aiforge_core.net import egress as _egress
    to = _as_list(args.get("to"))
    cc, bcc = _as_list(args.get("cc")), _as_list(args.get("bcc"))
    # recipients: a user-confirmed reply (egress.confirmed_email_send) only
    # covers the thread's own participants.
    refusal = _egress.allow("email", c["host"], method="POST",
                            recipients=to + cc + bcc)
    if refusal is not None:
        return refusal
    if not to:
        return {"ok": False, "error": "missing 'to'"}
    typed = c["from"] if c["from"] != c["user"] else ""
    c["from"] = sender_address(c)
    try:
        msg = _build_message(c, args, to, cc)
        try:
            refused = _deliver(c, msg, to + cc + bcc)
        except smtplib.SMTPException as exc:
            # The login looks like an address but is not the mailbox's: nothing
            # was sent, so try the real one. A From the user typed is kept.
            own = _mailbox_address() if not typed and _sender_refused(exc) else ""
            if not own or own == c["from"]:
                raise
            c["from"] = own
            msg.replace_header("From", own)
            refused = _deliver(c, msg, to + cc + bcc)
        out = {"ok": True, "to": to, "cc": cc,
               "subject": str(args.get("subject") or "")}
        if msg["In-Reply-To"]:
            out["in_reply_to"] = str(msg["In-Reply-To"])
        if c["from"] != (typed or c["user"]):
            out["from"] = c["from"]
        if refused:
            out["not_delivered_to"] = sorted(refused)
    except Exception as exc:  # noqa: BLE001 — never raise into the agent loop
        return {"ok": False, "error": _send_error(exc, c["from"])}
    from .email_save import save_sent
    return {**out, **save_sent(msg, bcc, c["host"])}


# ─────────────────────────── read (IMAP) ────────────────────────────

def _decode_header(val) -> str:
    if not val:
        return ""
    try:
        from email.header import decode_header, make_header
        return str(make_header(decode_header(str(val))))
    except Exception:  # noqa: BLE001
        return str(val)


def _to_text(payload: bytes, part) -> str:
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, AttributeError):
        return payload.decode("utf-8", errors="replace")


def _is_readable_text_part(part) -> bool:
    """A plain-text body part — not a multipart wrapper, not an attachment."""
    if part.get_content_maintype() == "multipart":
        return False
    if "attachment" in str(part.get("Content-Disposition") or "").lower():
        return False
    return part.get_content_type() == "text/plain"


def _multipart_snippet(m) -> str:
    for part in m.walk():
        payload = (part.get_payload(decode=True)
                   if _is_readable_text_part(part) else None)
        if payload:
            return _to_text(payload, part).strip()[:_SNIPPET_CAP]
    return ""


def _single_part_snippet(m) -> str:
    payload = m.get_payload(decode=True)
    if payload:
        return _to_text(payload, m).strip()[:_SNIPPET_CAP]
    return str(m.get_payload() or "")[:_SNIPPET_CAP]


def _body_snippet(m) -> str:
    """First ~500 chars of the plain-text body; attachments soft-skipped."""
    try:
        return (_multipart_snippet(m) if m.is_multipart()
                else _single_part_snippet(m))
    except Exception:  # noqa: BLE001
        return ""


def _first_bytes(msg_data) -> bytes:
    for part in msg_data or []:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(
                part[1], (bytes, bytearray)):
            return bytes(part[1])
    return b""


def _imap_connect(c: dict):
    # Egress: reading mail is an outbound connection with a credential on it,
    # and it was the one email path the policy never saw — AIFORGE_EGRESS_OFF
    # closed send() and left read/search pulling message bodies into context.
    from aiforge_core.net import egress as _egress
    _ref = _egress.allow("email", str(c.get("host") or ""))
    if _ref is not None:
        raise OSError(f"egress refused IMAP: {_ref.get('error')}")
    return _mail.imap(c["host"], c["port"], timeout=_TIMEOUT_S,
                      context=_tls(c) if c["ssl"] else None)


_READ_LIMIT_MAX = 50
_FETCH_BYTES = 128 * 1024


def _read_limit(args: dict) -> int:
    try:
        return min(_READ_LIMIT_MAX, max(1, int(args.get("limit", 10) or 10)))
    except (TypeError, ValueError):
        return 10


def _message_row(num, m) -> dict:
    return {"uid": num.decode() if isinstance(num, bytes) else str(num),
            "from": _decode_header(m.get("From", "")),
            "to": _decode_header(m.get("To", "")),
            "subject": _decode_header(m.get("Subject", "")),
            "date": m.get("Date", ""),
            "snippet": _body_snippet(m)}


def _fetch_message(srv, uid):
    """The parsed message, or None when it cannot be read. Only its first part
    is downloaded: enough for the snippet, not the attachments."""
    try:
        _typ, msg_data = srv.uid("FETCH", str(uid), f"(UID BODY.PEEK[]<0.{_FETCH_BYTES}>)")
    except Exception:  # noqa: BLE001 — skip an unreadable message
        return None
    raw = _first_bytes(msg_data)
    return _email.message_from_bytes(raw) if raw else None


def _collect_messages(srv, folder: str, *, unseen: bool, query: str,
                      limit: int) -> dict:
    """Newest-first messages matching ``query``, searched by the server."""
    from . import email_search as _search
    # Read-only + BODY.PEEK: reading must not mark the mailbox as read.
    opened = _search.open_folder(srv, folder)
    uids = _search.search_uids(srv, query, unseen=unseen)
    rows = ((u, _fetch_message(srv, u)) for u in uids[:limit])
    return {"folder": opened, "matched": len(uids),
            "messages": [_message_row(u, m) for u, m in rows if m is not None]}


def email_read(args: dict, _cwd: str | None = None) -> dict:
    """Fetch recent/matching emails via IMAP. ``args``: optional ``folder``
    (default INBOX), ``limit`` (default 10), ``query``/``search`` (every word
    must be in the subject, sender or text; "a phrase", from:, subject:, to:,
    body: work too), ``unseen_only`` (bool). Newest first; ``matched`` = how
    many there are in all."""
    if _disabled():
        return {"ok": False, "error": _EMAIL_DISABLED_AIFORGE_EMAIL}
    c = _imap_conf()
    if not c["host"]:
        return {"ok": False,
                "error": "email not configured (set AIFORGE_IMAP_HOST/USER/PASSWORD)"}
    try:
        srv = _imap_connect(c)
        try:
            if c["user"]:
                srv.login(c["user"], c["password"])
            found = _collect_messages(
                srv, str(args.get("folder") or "INBOX"),
                unseen=_truthy(args.get("unseen_only")),
                query=str(args.get("query") or args.get("search") or "")
                .strip(),
                limit=_read_limit(args))
            with contextlib.suppress(Exception):
                srv.close()
            return {"ok": True, **found}
        finally:
            with contextlib.suppress(Exception):
                srv.logout()
    except Exception as exc:  # noqa: BLE001 — never raise into the agent loop
        return {"ok": False, "error": str(exc)}


# email_search is a thin alias — email_read already accepts ``query``.
def email_search(args: dict, cwd: str | None = None) -> dict:
    """Alias of :func:`email_read` (kept for a natural verb the model may emit)."""
    return email_read(args, cwd)


# ─────────────────────────── connectivity test ──────────────────────

def _smtp_probe(c: dict) -> None:
    """Connect, log in when a user is set, and ask the server whether it takes
    mail from me — a login that works does not mean sending does. Nothing is
    sent: the message is dropped before its text. Raises on failure."""
    from email.utils import parseaddr
    sender = parseaddr(sender_address(c))[1]
    srv = _smtp_open(c)
    try:
        if not sender:
            return
        code, said = srv.mail(sender)
        if code >= 500 and c["from"] == c["user"] and _mailbox_address():
            sender = _mailbox_address()      # what email_send falls back to
            srv.rset()
            code, said = srv.mail(sender)
        if code >= 400:
            raise ValueError(_send_error(smtplib.SMTPSenderRefused(code, said, sender), sender))
        code, said = srv.rcpt(sender)
        if code >= 500:
            raise ValueError(_send_error(
                smtplib.SMTPRecipientsRefused({sender: (code, said)}), sender))
        srv.rset()
    finally:
        with contextlib.suppress(Exception):
            srv.quit()


def _imap_probe(c: dict) -> None:
    srv = _imap_connect(c)
    try:
        if c["user"]:
            srv.login(c["user"], c["password"])
    finally:
        with contextlib.suppress(Exception):
            srv.logout()


def _probe_side(c: dict, probe) -> dict | None:
    """``{ok, host, …}`` for a configured side; None when it isn't configured."""
    if not c["host"]:
        return None
    try:
        probe(c)
    except Exception as exc:  # noqa: BLE001
        from aiforge_core.net import tls as _tls
        return {"ok": False, "host": c["host"],
                "error": _tls.friendly_error(exc, "email")}
    return {"ok": True, "host": c["host"], "port": c["port"], "user": c["user"]}


def email_test() -> dict:
    """Connectivity + auth check for the Settings UI. Connects (and logs in,
    when a user is set) to whichever of SMTP/IMAP is configured. Returns
    ``{"ok": bool, "smtp": {...}, "imap": {...}}`` — ``ok`` is true when every
    *configured* side connected. Never raises."""
    if _disabled():
        return {"ok": False, "error": _EMAIL_DISABLED_AIFORGE_EMAIL}
    smtp_c, imap_c = _smtp_conf(), _imap_conf()
    if not smtp_c["host"] and not imap_c["host"]:
        return {"ok": False, "error": "email_not_configured",
                "hint": "set an SMTP host"}
    sides = {"smtp": _probe_side(smtp_c, _smtp_probe),
             "imap": _probe_side(imap_c, _imap_probe)}
    errors = [v["error"] for v in sides.values()
              if isinstance(v, dict) and v.get("error")]
    result: dict = {"ok": not errors, **sides}
    if errors:
        result["error"] = "; ".join(errors)
    return result


__all__ = ["email_send", "email_read", "email_search", "email_test", "sender_address"]
