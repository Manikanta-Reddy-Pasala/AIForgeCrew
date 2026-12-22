"""Email source for the Actions inbox (IMAP only).

Reads through the SAME mailbox config the ``email_read`` tool uses
(:mod:`aiforge_core.runtime.tools.email_tool`: env wins, else the Settings →
Integrations "Email" panel; SSL vs plain, verified TLS, egress policy,
socket timeout), so there is one mail configuration and one way to reach it.

Per scan, for each watched folder (default ``INBOX``):

* ``UID SEARCH`` server-side: ``UID <last+1>:* SINCE <date>`` (or just
  ``SINCE`` on the first scan / after a UIDVALIDITY change);
* each message read with ``BODY.PEEK[]<0.N>`` (never marks it read; bounded
  bytes) → headers + a short text snippet (text/plain, else stripped HTML).

The Sent folder (``sent_folder`` setting, else IMAP SPECIAL-USE ``\\Sent``,
else a common name) is read the same way, headers only, to learn which
threads I answered.

Threads are keyed by their root Message-ID (first of References, else
In-Reply-To, else the message's own id; a "Re:" with neither falls back to its
normalised subject). Because the UID cursor only fetches NEW mail, the cursor
also keeps a small memo of recent threads (message ids, the last few
messages, whether it waited on me), so a reply I send later — or a new
message in an old thread — re-evaluates the thread and re-emits its item.

Items:

* ``needs_reply`` (section "Needs reply") — :func:`unanswered.needs_reply`
  over the thread, where an incoming message counts as "to me" only when I am
  in To (not only Cc), it is not a mailing list / bulk / auto-submitted /
  no-reply mail. Re-emitted with ``needs_reply=False`` once a reply of mine
  shows up in the Sent folder.
  Being tagged ("@Your Name") by a person counts as "to me" wherever my address
  is, and sets ``detail.mentioned``.
* ``important`` (section "Important updates") — when ``flag_important_mail``
  is on and the thread does not wait on me: a tag in automated mail, a VIP sender/domain, a subject
  keyword, or me in Cc on a small thread. :func:`ai_classify` is the hook an
  AI pass can use later (no-op now).

Bounded: ``max_messages`` per folder per scan (newest first), ``SNIPPET_BYTES``
per message, a whole-scan deadline, the IMAP socket timeout. One unreadable
message is skipped, never fatal.
"""
from __future__ import annotations

import email as _email
import hashlib
import html as _html
import logging
import re
import time
from email.header import decode_header, make_header
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

from aiforge_core.actions.model import ActionItem, item_id, person
from aiforge_core.actions.sources import Source, register
from aiforge_core.actions.unanswered import Me, needs_reply

log = logging.getLogger("aiforge.actions.email")

SNIPPET_BYTES = 64 * 1024          # bytes fetched per message (partial fetch)
HEADER_BYTES = 16 * 1024
_SNIPPET = 280
_THREAD_TEXT = 2000          # per message; the AI summary reads this
_OLD_TEXT = 600              # kept of all but a thread's newest messages
_NEWEST = 2
SCAN_DEADLINE_S = 150.0
MEMO_THREADS = 300
MEMO_MSGS = 8
MEMO_IDS = 40
DEFAULT_MAX_MESSAGES = 300

DEFAULT_KEYWORDS = ["security", "deadline", "approval", "invoice", "outage",
                    "action required"]
SENT_NAMES = ("Sent", "Sent Items", "Sent Messages", "Sent Mail",
              "[Gmail]/Sent Mail", "[Google Mail]/Sent Mail", "INBOX.Sent",
              "INBOX/Sent")

_NOREPLY = re.compile(r"(^|[._+-])(no-?reply|do-?not-?reply|donotreply|mailer-daemon|"
                      r"postmaster|bounces?|notifications?|alerts?)([._+-]|@)",
                      re.IGNORECASE)
_SUBJ_PREFIX = re.compile(r"^\s*((re|fw|fwd|aw|wg|sv|antw)\s*(\[\d+\])?\s*:\s*)+",
                          re.IGNORECASE)
_MSG_ID = re.compile(r"<[^<>\s]+>")
_UID_RE = re.compile(rb"UID\s+(\d+)")
_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.+)$')


# ─────────────────────────── small parsers ──────────────────────────

def _dec(val) -> str:
    """A header value with RFC 2047 words decoded (any charset)."""
    if val is None:
        return ""
    try:
        return str(make_header(decode_header(str(val)))).strip()
    except Exception:  # noqa: BLE001
        return str(val).strip()


def _addrs(*vals) -> "list[tuple[str, str]]":
    """``[(name, addr_lower)]`` for address headers, names decoded."""
    out = []
    for name, addr in getaddresses([str(v) for v in vals if v]):
        addr = (addr or "").strip().lower()
        if addr and "@" in addr:
            out.append((_dec(name), addr))
    return out


def _ids(val) -> "list[str]":
    return _MSG_ID.findall(str(val or ""))


def _ts(raw) -> "float | None":
    try:
        dt = parsedate_to_datetime(str(raw))
        return dt.timestamp() if dt else None
    except Exception:  # noqa: BLE001
        return None


def norm_subject(s: str) -> str:
    s = _SUBJ_PREFIX.sub("", str(s or ""))
    return re.sub(r"\s+", " ", s).strip().lower()


def _clean_subject(s: str) -> str:
    return re.sub(r"\s+", " ", _SUBJ_PREFIX.sub("", str(s or ""))).strip()


def _strip_html(h: str) -> str:
    h = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", h)
    h = re.sub(r"(?s)<[^>]+>", " ", h)
    return _html.unescape(h)


def _part_text(part) -> str:
    payload = part.get_payload(decode=True)
    if not payload:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, TypeError):
        return payload.decode("utf-8", errors="replace")


def _trim_quoted(text: str) -> str:
    """Drop the quoted history of a reply ("> …", "On … wrote:")."""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(">"):
            continue
        if re.match(r"^(on\s.+wrote:|-{2,}\s*original message\s*-{2,}|from:\s.+)$",
                    s, re.IGNORECASE) and out:
            break
        out.append(line)
    return "\n".join(out)


def body_snippet(m, cap: int = _SNIPPET) -> str:
    """Short text of a message: text/plain first, else stripped HTML."""
    plain = html = ""
    try:
        parts = m.walk() if m.is_multipart() else [m]
        for part in parts:
            if part.get_content_maintype() == "multipart":
                continue
            if "attachment" in str(part.get("Content-Disposition") or "").lower():
                continue
            ct = part.get_content_type()
            if ct == "text/plain" and not plain:
                plain = _part_text(part)
            elif ct == "text/html" and not html:
                html = _part_text(part)
            if plain:
                break
    except Exception:  # noqa: BLE001 — a truncated / odd MIME tree
        pass
    text = plain or (_strip_html(html) if html else "")
    text = _trim_quoted(text)
    return re.sub(r"\s+", " ", text).strip()[:cap]


_MAILTO_TAG = re.compile(r"""(?is)<a\b[^>]*href\s*=\s*["']?mailto:([^"'>?\s]+)[^>]*>\s*"""
                         r"((?:<[^>]+>\s*)*@.*?)</a>")


def new_text(m) -> str:
    """The message's own text (quoted history dropped), Outlook's tag links
    kept as ``@Name<mailto:address>`` in plain and HTML mail alike."""
    plain = html = ""
    try:
        for part in m.walk():
            if part.get_filename():
                continue
            if part.get_content_type() == "text/plain" and not plain:
                plain = _part_text(part)
            elif part.get_content_type() == "text/html" and not html:
                html = _part_text(part)
    except Exception:  # noqa: BLE001 — a truncated / odd MIME tree
        pass
    if html:
        html = _strip_html(_MAILTO_TAG.sub(r" \2&lt;mailto:\1&gt; ", html))
    return "\n".join(_trim_quoted(t) for t in (plain, html) if t)


def tag_re(addrs) -> "re.Pattern | None":
    """Finds "@me" for my addresses: an Outlook tag link, or the name spelled
    in a first.last@ address."""
    alts = []
    for a in addrs:
        alts.append(r"@[^@<>\n]{1,80}<mailto:" + re.escape(a) + ">")
        first, _, last = a.split("@")[0].partition(".")
        if len(first) > 1 and len(last) > 1 and (first + last).isalpha():
            f, n = re.escape(first), re.escape(last)
            alts += [rf"@{f}[ .]{n}\b", rf"@{n}, ?{f}\b",
                     rf"@{f}\b(?![.@<-])(?!(?-i: [A-Z]))"]
    return re.compile("|".join(alts), re.I) if alts else None


def is_automated(m, from_addr: str) -> bool:
    """Mailing list, bulk, auto-submitted, or a no-reply sender."""
    if m.get("List-Id") or m.get("List-Unsubscribe"):
        return True
    if str(m.get("Precedence") or "").strip().lower() in ("bulk", "list", "junk"):
        return True
    auto = str(m.get("Auto-Submitted") or "").strip().lower()
    if auto and auto != "no":
        return True
    return bool(from_addr and _NOREPLY.search(from_addr))


def _quote_mailbox(name: str) -> str:
    if "\r" in name or "\n" in name:
        raise ValueError("folder name contains a line break")
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _fetch_bytes(data) -> "tuple[bytes, int | None]":
    """The literal of a FETCH response and the UID it reports (if any)."""
    for part in data or []:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(
                part[1], (bytes, bytearray)):
            m = _UID_RE.search(part[0] if isinstance(part[0], bytes) else b"")
            return bytes(part[1]), int(m.group(1)) if m else None
    return b"", None


def _thread_hash(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:16]


def ai_classify(item: ActionItem) -> ActionItem:
    """Hook for an AI pass (summary / importance). No-op for now: a later
    change fills ``item.ai_summary`` here."""
    return item


# ─────────────────────────── IMAP client ────────────────────────────

class ImapClient:
    """The scan's mailbox connection, built from the email tool's config.
    Tests pass ``connect=lambda: fake_imaplib_object``."""

    def __init__(self, connect=None):
        self._connect = connect

    @staticmethod
    def conf() -> dict:
        from aiforge_core.runtime.tools import email_tool
        return email_tool._imap_conf()

    @staticmethod
    def disabled() -> bool:
        from aiforge_core.runtime.tools import email_tool
        return email_tool._disabled()

    def open(self):
        if self._connect is not None:
            return self._connect()
        from aiforge_core.runtime.tools import email_tool
        c = email_tool._imap_conf()
        srv = email_tool._imap_connect(c)
        if c["user"]:
            srv.login(c["user"], c["password"])
        return srv


# ─────────────────────────── the source ─────────────────────────────

@register
class EmailActionsSource(Source):
    name = "email"
    label = "Email"
    default_settings = {
        "enabled": True,
        "folders": ["INBOX"],
        "sent_folder": "",             # "" = auto-detect
        "aliases": [],                 # extra addresses that are me
        "vip_senders": [],             # "boss@acme.io" or "acme.io" / "@acme.io"
        "keywords": list(DEFAULT_KEYWORDS),
        "max_messages": DEFAULT_MAX_MESSAGES,
        "small_thread_max": 5,         # cc-on-a-small-thread: recipients ≤ this
    }

    def __init__(self, cfg=None, common=None, client=None):
        super().__init__(cfg, common)
        self._client = client
        self._deadline = 0.0
        self._sort_ctx = None
        self._me, self._tag_re = None, None

    @property
    def client(self) -> ImapClient:
        if self._client is None:
            self._client = ImapClient()
        return self._client

    # ── contract ────────────────────────────────────────────────────────
    def configured(self) -> bool:
        try:
            return (not self.client.disabled()) and bool(self.client.conf().get("host"))
        except Exception:  # noqa: BLE001
            return False

    def not_configured_reason(self) -> str:
        """Why :meth:`configured` is False, in words the page can show."""
        try:
            from aiforge_core.runtime.tools import email_tool
            if email_tool._disabled():
                return "email is switched off on this install (AIFORGE_EMAIL_DISABLE)"
            smtp = email_tool._smtp_conf().get("host")
            if smtp and not self.client.conf().get("host"):
                return ("only SMTP (sending) is set — reading mail needs the IMAP "
                        "host in Settings → Integrations → Email")
        except Exception:  # noqa: BLE001
            pass
        return "no IMAP host set in Settings → Integrations → Email"

    def _folders(self) -> "list[str]":
        f = self.cfg.get("folders")
        if isinstance(f, str):
            f = f.split(",")
        out = [str(x).strip() for x in (f or []) if str(x).strip()]
        return out or ["INBOX"]

    def scope(self) -> str:
        return "IMAP · " + ", ".join(self._folders())

    def identity(self) -> dict:
        emails: list[str] = []
        names: list[str] = []
        cands = []
        try:
            from aiforge_core.runtime.tools import email_tool
            imap, smtp = email_tool._imap_conf(), email_tool._smtp_conf()
            cands = [imap.get("user"), smtp.get("from"), smtp.get("user")]
            # The login may be no address, or not the one mail comes to.
            cands.append(email_tool._mailbox_address())
        except Exception:  # noqa: BLE001
            pass
        al = self.cfg.get("aliases")
        if isinstance(al, str):
            al = al.split(",")
        cands += list(al or [])
        for c in cands:
            name, addr = parseaddr(str(c or ""))
            addr = addr.strip().lower()
            if addr and "@" in addr and addr not in emails:
                emails.append(addr)
            if name and name not in names:
                names.append(_dec(name))
        display = names[0] if names else (emails[0].split("@")[0] if emails else "")
        return {"ok": bool(emails), "ids": list(emails), "names": names,
                "emails": emails, "display": display}

    # ── scan ────────────────────────────────────────────────────────────
    def scan(self, since: float, cursor) -> "tuple[list[ActionItem], dict]":
        now = time.time()
        self._deadline = now + SCAN_DEADLINE_S
        cur = dict(cursor) if isinstance(cursor, dict) else {}
        fcur = dict(cur.get("folders") or {}) if isinstance(cur.get("folders"), dict) else {}
        memo: dict = dict(cur.get("threads") or {}) if isinstance(cur.get("threads"), dict) else {}
        me = Me(self.me)
        my_addrs = {a.lower() for a in (self.me.get("emails") or [])}
        touched: set[str] = set()
        # Jira / Confluence / Teams notification mail (actions/mail_sort.py)
        # never becomes an item; with auto_sort_mail on it is moved to its
        # folder after the scan.
        self._sort_ctx = self._mail_sort_ctx()
        self._me, self._tag_re = me, tag_re(sorted(my_addrs))
        picks: dict[str, list[dict]] = {}
        srv = self.client.open()
        try:
            for folder in self._folders():
                msgs, fcur[folder] = self._read_folder(srv, folder, since, fcur.get(folder),
                                                       headers_only=False)
                for m in msgs:
                    if m.get("sort"):
                        picks.setdefault(folder, []).append(
                            {"uid": m["uid"], "target": m["sort"],
                             "message_id": m["message_id"],
                             "subject": (m["subject"] or "(no subject)")[:200]})
                    if m.get("notice"):
                        continue        # mail a keyword rule moves can still need a reply
                    if m["from"] in my_addrs:
                        m["mine"] = True
                    touched.add(self._merge(memo, m, folder))
            sent = self._sent_folder(srv, cur.get("sent"))
            if sent:
                scur = cur.get("sent") if isinstance(cur.get("sent"), dict) else {}
                if scur.get("folder") != sent:
                    scur = {}
                msgs, newc = self._read_folder(srv, sent, since, scur, headers_only=True)
                for m in msgs:
                    m["mine"] = True
                    key = self._match_thread(memo, m)
                    if key:
                        touched.add(self._merge(memo, m, sent, key=key))
                cur["sent"] = {"folder": sent, **newc}
            else:
                cur.pop("sent", None)
            if picks and self._sort_ctx is not None and self._sort_ctx[1].get("auto_sort_mail"):
                from aiforge_core.actions import mail_sort
                res = mail_sort.auto_sort(srv, picks, client=self.client,
                                          cfg=self._sort_ctx[1])
                if res.get("errors") or res.get("error"):
                    log.info("actions/email: auto-sort: %s",
                             res.get("errors") or res.get("error"))
        finally:
            for op in ("close", "logout"):
                try:
                    getattr(srv, op)()
                except Exception:  # noqa: BLE001
                    pass
        items: list[ActionItem] = []
        for key in touched:
            try:
                items.extend(self._thread_items(key, memo[key], me, my_addrs))
            except Exception as exc:  # noqa: BLE001 — one odd thread never kills a scan
                log.warning("actions/email: skipped thread %s: %s", key, exc)
        memo = self._prune_memo(memo, now)
        return items, {"folders": fcur, "sent": cur.get("sent"), "threads": memo}

    # ── IMAP reads ──────────────────────────────────────────────────────
    def _max(self) -> int:
        try:
            return max(1, min(2000, int(self.cfg.get("max_messages") or DEFAULT_MAX_MESSAGES)))
        except (TypeError, ValueError):
            return DEFAULT_MAX_MESSAGES

    @staticmethod
    def _uidvalidity(srv, folder: str) -> str:
        try:
            typ, data = srv.response("UIDVALIDITY")
            if data and data[0]:
                v = data[0]
                return (v.decode() if isinstance(v, bytes) else str(v)).strip()
        except Exception:  # noqa: BLE001
            pass
        try:
            typ, data = srv.status(_quote_mailbox(folder), "(UIDVALIDITY)")
            m = re.search(rb"UIDVALIDITY\s+(\d+)", data[0] if data and isinstance(
                data[0], bytes) else str(data[0] if data else "").encode())
            return m.group(1).decode() if m else ""
        except Exception:  # noqa: BLE001
            return ""

    def _read_folder(self, srv, folder: str, since: float, fc,
                     *, headers_only: bool) -> "tuple[list[dict], dict]":
        """New messages of ``folder`` (oldest first) and its new cursor."""
        fc = fc if isinstance(fc, dict) else {}
        typ, _ = srv.select(_quote_mailbox(folder), readonly=True)
        if str(typ).upper() != "OK":
            raise RuntimeError(f"cannot open mail folder {folder!r}")
        validity = self._uidvalidity(srv, folder)
        last = 0
        if fc.get("uidvalidity") and str(fc.get("uidvalidity")) == validity:
            try:
                last = int(fc.get("last_uid") or 0)
            except (TypeError, ValueError):
                last = 0
        date = time.strftime("%d-%b-%Y", time.gmtime(max(0.0, since) - 86400))
        crit = (["UID", f"{last + 1}:*"] if last else []) + ["SINCE", date]
        typ, data = srv.uid("SEARCH", *crit)
        if str(typ).upper() != "OK":
            raise RuntimeError(f"IMAP search failed in {folder!r}")
        uids = sorted({int(x) for x in (data[0].split() if data and data[0] else [])
                       if x.isdigit() and int(x) > last})
        uids = uids[-self._max():]
        out: list[dict] = []
        new_last = last
        for uid in uids:
            if time.time() > self._deadline:
                log.info("actions/email: scan deadline hit in %s at uid %s", folder, uid)
                break
            new_last = max(new_last, uid)
            try:
                m = self._fetch(srv, uid, headers_only)
                if m is not None:
                    m["uid"] = uid
                    out.append(m)
            except Exception as exc:  # noqa: BLE001 — skip one broken message
                log.warning("actions/email: skipped uid %s in %s: %s", uid, folder, exc)
        return out, {"uidvalidity": validity, "last_uid": new_last}

    def _fetch(self, srv, uid: int, headers_only: bool) -> "dict | None":
        spec = (f"(BODY.PEEK[HEADER]<0.{HEADER_BYTES}>)" if headers_only
                else f"(BODY.PEEK[]<0.{SNIPPET_BYTES}>)")
        typ, data = srv.uid("FETCH", str(uid), spec)
        if str(typ).upper() != "OK":
            return None
        raw, _ = _fetch_bytes(data)
        if not raw:
            return None
        msg = _email.message_from_bytes(raw)
        return self._parse(msg, headers_only)

    def _parse(self, msg, headers_only: bool) -> dict:
        frm = _addrs(msg.get("From"))
        from_name, from_addr = frm[0] if frm else ("", "")
        mid = (_ids(msg.get("Message-ID")) or [""])[0]
        irt = _ids(msg.get("In-Reply-To"))
        refs = _ids(msg.get("References"))
        subj = _dec(msg.get("Subject"))
        sort, notice = self._sort_target(msg, headers_only)
        return {
            "message_id": mid,
            "in_reply_to": irt[-1] if irt else "",
            "references": refs,
            "from": from_addr, "from_name": from_name or from_addr,
            "to": [a for _, a in _addrs(*(msg.get_all("To") or []))],
            "cc": [a for _, a in _addrs(*(msg.get_all("Cc") or []))],
            "subject": subj,
            "at": _ts(msg.get("Date")) or time.time(),
            "automated": is_automated(msg, from_addr),
            "list_id": _dec(msg.get("List-Id"))[:120],
            "text": "" if headers_only else body_snippet(msg, _THREAD_TEXT),
            "mine": False,
            "mentioned": not headers_only and self._tagged(msg, subj),
            "sort": sort, "notice": notice,
        }

    def _tagged(self, msg, subject: str) -> bool:
        """Am I tagged in this message itself (not in the history it quotes)?"""
        text = new_text(msg)
        if not _SUBJ_PREFIX.match(subject):
            text = subject + "\n" + text
        return bool((self._me and self._me.mentioned_in(text))
                    or (self._tag_re and self._tag_re.search(text)))

    def _mail_sort_ctx(self):
        """``(Ctx, cfg)`` for notification-mail detection, or None."""
        try:
            from aiforge_core.actions import mail_sort
            cfg = mail_sort.normalise(self.common.get("mail_sort"))
            if not cfg["enabled_targets"] and not cfg["keyword_rules"]:
                return None
            return mail_sort.Ctx(cfg), cfg
        except Exception as exc:  # noqa: BLE001 — sorting never breaks a scan
            log.info("actions/email: mail sort detection off: %s", exc)
            return None

    def _sort_target(self, msg, headers_only: bool) -> "tuple[str, bool]":
        """(mail_sort target or "", is it Jira / Confluence / Teams notification mail)"""
        ctx = getattr(self, "_sort_ctx", None)
        if ctx is None or headers_only:
            return "", False
        try:
            from aiforge_core.actions import mail_sort
            t, _why = mail_sort.classify(msg, ctx[0])
            if t == "?":
                t = mail_sort.classify_body(mail_sort.body_for_links(msg), ctx[0]) or ""
            return mail_sort.route(msg, t, ctx[0])[0] or "", t in ctx[0].targets
        except Exception:  # noqa: BLE001
            return "", False

    def _sent_folder(self, srv, prev) -> str:
        cfg = str(self.cfg.get("sent_folder") or "").strip()
        if cfg:
            return cfg
        try:
            typ, data = srv.list()
        except Exception:  # noqa: BLE001
            return ""
        names: list[str] = []
        for line in data or []:
            if isinstance(line, tuple):
                line = line[0]
            if not isinstance(line, (bytes, bytearray)):
                continue
            m = _LIST_RE.match(bytes(line).strip())
            if not m:
                continue
            name = m.group("name").decode("utf-8", "replace").strip()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            if b"\\sent" in m.group("flags").lower():
                return name
            names.append(name)
        lower = {n.lower(): n for n in names}
        for c in SENT_NAMES:
            if c.lower() in lower:
                return lower[c.lower()]
        return ""

    # ── threading ───────────────────────────────────────────────────────
    @staticmethod
    def _root(m: dict) -> str:
        if m["references"]:
            return m["references"][0]
        if m["in_reply_to"]:
            return m["in_reply_to"]
        return ""

    def _match_thread(self, memo: dict, m: dict) -> str:
        """The memo thread a message belongs to ('' if none)."""
        hits = set(m["references"]) | ({m["in_reply_to"]} if m["in_reply_to"] else set())
        if m["message_id"]:
            hits.add(m["message_id"])
        for key, t in memo.items():
            if hits & set(t.get("ids") or []):
                return key
        if not (m["references"] or m["in_reply_to"]) and _SUBJ_PREFIX.match(m["subject"] or ""):
            ns = norm_subject(m["subject"])
            for key, t in memo.items():
                if ns and t.get("nsubj") == ns:
                    return key
        return ""

    def _merge(self, memo: dict, m: dict, folder: str, key: str = "") -> str:
        key = key or self._match_thread(memo, m)
        if not key:
            root = self._root(m) or m["message_id"]
            key = _thread_hash(root or ("subj:" + norm_subject(m["subject"])))
        t = memo.setdefault(key, {"ids": [], "msgs": [], "subject": "",
                                  "nsubj": "", "folder": folder, "waited": False})
        ids = t["ids"]
        for i in [*m["references"], m["in_reply_to"], m["message_id"]]:
            if i and i not in ids:
                ids.append(i)
        t["ids"] = ids[-MEMO_IDS:]
        if not t.get("root"):
            t["root"] = self._root(m) or m["message_id"]
        if not m["mine"]:
            t["folder"] = folder
        if not t["subject"] or not m["mine"]:
            t["subject"] = _clean_subject(m["subject"]) or t["subject"]
            t["nsubj"] = norm_subject(m["subject"]) or t["nsubj"]
        known = {x.get("message_id") for x in t["msgs"] if x.get("message_id")}
        if not m["message_id"] or m["message_id"] not in known:
            t["msgs"].append({k: m[k] for k in (
                "message_id", "from", "from_name", "to", "cc", "at", "text",
                "mine", "mentioned", "automated", "list_id", "references", "in_reply_to")})
            t["msgs"].sort(key=lambda x: x.get("at") or 0)
            t["msgs"] = t["msgs"][-MEMO_MSGS:]
            for x in t["msgs"][:-_NEWEST]:
                x["text"] = (x.get("text") or "")[:_OLD_TEXT]
        t["last_at"] = max(float(t.get("last_at") or 0), float(m["at"] or 0))
        return key

    def _prune_memo(self, memo: dict, now: float) -> dict:
        keep_s = float(self.common.get("retention_days") or 30) * 86400
        live = {k: v for k, v in memo.items()
                if float(v.get("last_at") or 0) >= now - keep_s}
        if len(live) > MEMO_THREADS:
            live = dict(sorted(live.items(), key=lambda kv: kv[1].get("last_at") or 0)
                        [-MEMO_THREADS:])
        return live

    # ── items ───────────────────────────────────────────────────────────
    def _thread_msgs(self, t: dict, my_addrs: set) -> "list[dict]":
        out = []
        for x in t["msgs"]:
            mine = bool(x.get("mine")) or x.get("from") in my_addrs
            direct = (not mine and not x.get("automated")
                      and bool(x.get("mentioned") or my_addrs & set(x.get("to") or [])))
            out.append({"author": x.get("from") if not mine else
                        (sorted(my_addrs)[0] if my_addrs else x.get("from")),
                        "at": x.get("at"), "direct": direct,
                        "to": [], "text": ""})
        return out

    def _important(self, t: dict, my_addrs: set) -> "tuple[dict | None, str]":
        """(the newest flagged incoming message, why) or (None, "")."""
        if not self.common.get("flag_important_mail", True):
            return None, ""
        kws = self.cfg.get("keywords")
        if isinstance(kws, str):
            kws = kws.split(",")
        kws = [str(k).strip().lower() for k in (kws or []) if str(k).strip()]
        vip = self.cfg.get("vip_senders")
        if isinstance(vip, str):
            vip = vip.split(",")
        vip = [str(v).strip().lower().lstrip("@") for v in (vip or []) if str(v).strip()]
        try:
            small = int(self.cfg.get("small_thread_max") or 5)
        except (TypeError, ValueError):
            small = 5
        subj = (t.get("subject") or "").lower()
        answered = False
        for x in reversed(t["msgs"]):
            if x.get("mine") or x.get("from") in my_addrs:
                answered = True
                continue
            if x.get("mentioned") and not answered:
                return x, "you are tagged"
            frm = str(x.get("from") or "")
            dom = frm.rsplit("@", 1)[-1]
            if any(v == frm or v == dom or dom.endswith("." + v) for v in vip if v):
                return x, "VIP sender"
            for k in kws:
                if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", subj):
                    return x, f"keyword: {k}"
            rcpt = set(x.get("to") or []) | set(x.get("cc") or [])
            if (not x.get("automated") and my_addrs & set(x.get("cc") or [])
                    and not my_addrs & set(x.get("to") or []) and len(rcpt) <= small):
                return x, "you are in Cc on a small thread"
        return None, ""

    def _thread_items(self, key: str, t: dict, me: Me, my_addrs: set
                      ) -> "list[ActionItem]":
        msgs = t["msgs"]
        incoming = [x for x in msgs if not (x.get("mine") or x.get("from") in my_addrs)]
        if not incoming:
            return []
        waits, since_ = needs_reply(self._thread_msgs(t, my_addrs), me)
        out: list[ActionItem] = []
        last_in = incoming[-1]
        n = len(msgs)
        # Tagged in a message I have not answered since.
        after = next((i for i, x in enumerate(reversed(msgs))
                      if x.get("mine") or x.get("from") in my_addrs), n)
        tagged = any(x.get("mentioned") for x in msgs[n - after:])
        mine_last = bool(msgs[-1].get("mine") or msgs[-1].get("from") in my_addrs)
        where = (f"{t.get('folder') or 'INBOX'} · {n} message{'s' if n != 1 else ''}"
                 f" · last {'from you' if mine_last else 'not from you'}")
        base_detail = {
            "folder": t.get("folder") or "",
            "where": where,
            "thread_id": t.get("root") or "",
            "message_count": n,
            "mentioned": tagged,
            "thread": [{"who": x.get("from_name") or x.get("from"),
                        "from": x.get("from"), "at": x.get("at"),
                        "text": (x.get("text") or "")[:_THREAD_TEXT],
                        "mine": bool(x.get("mine") or x.get("from") in my_addrs),
                        "message_id": x.get("message_id") or ""} for x in msgs],
        }
        was_waiting = bool(t.get("waited"))
        if waits or was_waiting:
            t["waited"] = True
            # The message I would answer: the newest incoming one.
            target = last_in
            refs = list(target.get("references") or [])
            if target.get("message_id") and target["message_id"] not in refs:
                refs.append(target["message_id"])
            d = dict(base_detail)
            d["thread"] = [dict(x, target=x["message_id"] == target.get("message_id")
                                and bool(x["message_id"])) for x in d["thread"]]
            d.update({"from": target.get("from"), "to": target.get("to") or [],
                      "cc": target.get("cc") or [],
                      "message_id": target.get("message_id") or "",
                      "reply": {"to": target.get("from"),
                                "subject": "Re: " + (t.get("subject") or ""),
                                "in_reply_to": target.get("message_id") or "",
                                "references": refs}})
            out.append(ai_classify(ActionItem(
                id=item_id("email", key, "needs_reply"), source="email",
                kind="needs_reply", section="Needs reply",
                title=t.get("subject") or "(no subject)",
                author=person(target.get("from_name") or target.get("from") or ""),
                container=t.get("folder") or "",
                occurred_at=float(target.get("at") or 0),
                needs_reply=bool(waits), waiting_since=since_ if waits else None,
                snippet=(target.get("text") or "")[:_SNIPPET], detail=d)))
        # A thread that waited on me stays in "Needs reply" (answered or not);
        # flagging it "important" too would only duplicate it.
        if not waits and not was_waiting:
            hit, why = self._important(t, my_addrs)
            if hit is not None:
                d = dict(base_detail)
                d.update({"from": hit.get("from"), "to": hit.get("to") or [],
                          "cc": hit.get("cc") or [],
                          "message_id": hit.get("message_id") or "",
                          "reason": why, "list_id": hit.get("list_id") or ""})
                if hit.get("list_id"):
                    d["where"] = f"{t.get('folder') or 'INBOX'} · {hit['list_id']}"
                out.append(ai_classify(ActionItem(
                    id=item_id("email", key, "important"), source="email",
                    kind="important", section="Important updates",
                    title=t.get("subject") or "(no subject)",
                    author=person(hit.get("from_name") or hit.get("from") or ""),
                    container=t.get("folder") or "",
                    occurred_at=float(hit.get("at") or 0),
                    snippet=(hit.get("text") or "")[:_SNIPPET], detail=d)))
        return out


__all__ = ["EmailActionsSource", "ImapClient", "ai_classify", "body_snippet",
           "is_automated", "norm_subject"]
