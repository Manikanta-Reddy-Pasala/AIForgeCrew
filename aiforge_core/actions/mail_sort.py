"""One-click sorting of Jira / Confluence / Microsoft Teams notification mail
into their own IMAP folders (Actions → Email → "Sort Jira & Confluence mail").

Same mailbox config + connection as the Email source (:class:`ImapClient`:
env wins, else Settings → Integrations → Email; verified TLS, ``email`` scope).

* :func:`classify` — ``"jira" | "confluence" | "teams" | None`` from the
  message HEADERS (``BODY.PEEK[HEADER]``, never marks read). Only when the
  sender is an Atlassian notification sender but the product is not in the
  headers, the first 2 KB of the body are peeked for a link to the configured
  Jira / Confluence host. Conservative: a person's own mail that mentions a
  Jira key, "Confluence" or "Teams" is never moved — every built-in rule
  needs a product sender, a product Message-ID / fingerprint header, or an
  automated sender plus a product signal.
* :func:`preview` — read-only (``EXAMINE``): counts + up to 10 subjects per
  target, total scanned.
* :func:`apply` — creates the target folders (server delimiter / namespace /
  optional parent), then moves: ``UID MOVE`` (MOVE capability), else
  ``UID COPY`` + ``\\Deleted`` + ``UID EXPUNGE`` of exactly those UIDs
  (UIDPLUS), else ``COPY`` only (originals left in place, reported). Batches of
  :data:`BATCH`, per-batch error isolation, at most ``max_per_run`` moves.
  Every move is logged (``mail_sort_runs.json`` in the config dir) with the
  new UID from ``COPYUID`` when the server sends it.
* :func:`undo` — moves a logged run back (found in the target folder by
  ``UID SEARCH HEADER Message-ID``) and marks the run undone.
* :func:`auto_sort` — called by the Email source after a scan when the owner
  turned ``auto_sort_mail`` on.

The owner's ``keyword_rules`` (:func:`route`) send mail whose subject or sender
has a keyword to a folder of their choice, ahead of the product folders.

Writes run inside :func:`egress.mailbox_write` (the user clicked with
``confirm: true``, or the owner enabled auto-sort): own-mailbox writes only,
no recipients; ``AIFORGE_EGRESS_OFF`` / ``AIFORGE_EMAIL_DISABLE`` still win.
Nothing is ever deleted except the ``UID EXPUNGE`` of the UIDs just copied.
"""
from __future__ import annotations

import copy as _copy
import email as _email
import json
import logging
import re
import threading
import time
import uuid
from email.utils import parseaddr
from pathlib import Path

log = logging.getLogger("aiforge.actions.mail_sort")

TARGETS = ("jira", "confluence", "teams")
LABELS = {"jira": "Jira", "confluence": "Confluence", "teams": "Teams"}
BATCH = 200
SAMPLES = 10
HEADER_BYTES = 16 * 1024
BODY_PEEK = 2048
SCAN_CAP = 20000            # headers examined per folder per run, newest first
RUNS_KEPT = 50
DEFAULT_MAX = 5000
RULES_MAX = 100
KW = "kw:"                  # target id of a keyword rule: "kw:<folder>"

DEFAULTS: dict = {
    "enabled_targets": list(TARGETS),
    "folder_names": {t: LABELS[t] for t in TARGETS},
    "parent": "",
    "extra_rules": {t: {"senders": [], "domains": [], "subject_prefixes": []}
                    for t in TARGETS},
    "keyword_rules": [],        # [{"keywords": [...], "folder": "...", "source": "any"}]
    "auto_sort_mail": False,
    "max_per_run": DEFAULT_MAX,
}

_LOCK = threading.Lock()


# ─────────────────────────── settings ───────────────────────────────

def _clean_list(v) -> "list[str]":
    if isinstance(v, str):
        v = v.split(",")
    if not isinstance(v, (list, tuple)):
        return []
    out: list[str] = []
    for x in v:
        s = str(x).strip()
        if s and s not in out:
            out.append(s)
    return out


def valid_folder_name(name: str) -> bool:
    n = str(name or "").strip()
    return (bool(n) and len(n) <= 200 and n.upper() != "INBOX"
            and not any(c in n for c in "\r\n*%\""))


def _clean_rules(v) -> "list[dict]":
    """Valid keyword rules only: 1+ keyword of 2+ letters or digits, a folder."""
    out: list[dict] = []
    spelling: dict[str, str] = {}
    for r in v if isinstance(v, (list, tuple)) else []:
        if not isinstance(r, dict):
            continue
        kws = [k for k in _clean_list(r.get("keywords"))
               if len(re.sub(r"[\W_]", "", k)) >= 2]
        folder = str(r.get("folder") or "").strip()
        if not kws or not valid_folder_name(folder):
            continue
        folder = spelling.setdefault(folder.lower(), folder)
        src = str(r.get("source") or "any").strip().lower()
        out.append({"keywords": kws, "folder": folder,
                    "source": src if src in TARGETS else "any"})
    return out[:RULES_MAX]


def all_targets(cfg: dict) -> "list[str]":
    """Keyword-rule targets first (they win), then the product ones."""
    return list(dict.fromkeys(KW + r["folder"] for r in cfg["keyword_rules"])) + list(TARGETS)


def _label(t: str) -> str:
    return LABELS.get(t) or t.removeprefix(KW)


def normalise(raw) -> dict:
    """``mail_sort`` settings: defaults ← stored (deep, per target)."""
    out = _copy.deepcopy(DEFAULTS)
    raw = raw if isinstance(raw, dict) else {}
    if "enabled_targets" in raw:
        out["enabled_targets"] = [t for t in _clean_list(raw["enabled_targets"])
                                  if t in TARGETS]
    fn = raw.get("folder_names")
    if isinstance(fn, dict):
        for t in TARGETS:
            v = str(fn.get(t) or "").strip()
            if v and valid_folder_name(v):
                out["folder_names"][t] = v
    p = str(raw.get("parent") or "").strip()
    out["parent"] = p if (not p or valid_folder_name(p) or p.upper() == "INBOX") else ""
    er = raw.get("extra_rules")
    if isinstance(er, dict):
        for t in TARGETS:
            r = er.get(t)
            if isinstance(r, dict):
                for k in ("senders", "domains", "subject_prefixes"):
                    if k in r:
                        out["extra_rules"][t][k] = _clean_list(r[k])
    out["keyword_rules"] = _clean_rules(raw.get("keyword_rules"))
    if "auto_sort_mail" in raw:
        out["auto_sort_mail"] = bool(raw["auto_sort_mail"])
    if "max_per_run" in raw:
        try:
            out["max_per_run"] = max(1, min(50000, int(raw["max_per_run"])))
        except (TypeError, ValueError):
            pass
    return out


def merge(stored, patch) -> dict:
    """PUT merge: nested dicts (folder_names, extra_rules.<t>) merge too."""
    base = _copy.deepcopy(stored) if isinstance(stored, dict) else {}
    for k, v in (patch or {}).items():
        if v is None:
            continue
        if k in ("folder_names", "extra_rules") and isinstance(v, dict):
            cur = base.get(k) if isinstance(base.get(k), dict) else {}
            for kk, vv in v.items():
                if isinstance(vv, dict) and isinstance(cur.get(kk), dict):
                    cur[kk] = {**cur[kk], **vv}
                elif vv is not None:
                    cur[kk] = vv
            base[k] = cur
        else:
            base[k] = v
    return base


def current_settings() -> dict:
    from aiforge_core.actions import settings
    return normalise(settings.get().get("mail_sort"))


# ─────────────────────────── detection ──────────────────────────────

_JIRA_MSGID = re.compile(r"^<\s*jira\.", re.I)
_CONF_MSGID = re.compile(r"^<\s*confluence\.|javamail\.confluence@", re.I)
_TEAMS_DOMAINS = ("teams.microsoft.com", "teams.mail.microsoft")
_MS_DOMAINS = ("microsoft.com", "mail.microsoft", "microsoftonline.com", "office365.com",
               "office.com")
_TEAMS_DISPLAY = re.compile(r"(^|\bin\s+)microsoft\s+teams\s*$", re.I)
_TEAMS_SUBJECT = re.compile(
    r"(\bsent you (a )?(new )?messages?\b|\byou have \d+ new messages?\b|"
    r"\bnew activity in (microsoft )?teams\b|\bmentioned you in\b|\bmissed messages?\b|"
    r"\bmissed activity\b|\breplied to your message\b|\bin microsoft teams\b)", re.I)
_PRODUCT_DISPLAY = re.compile(r"\((jira|confluence)\)\s*$|^(jira|confluence)\b", re.I)
_LINK_HOST = re.compile(r"https?://([a-z0-9.-]+)(/[^\s\"'<>]*)?", re.I)


def _dec(v) -> str:
    from aiforge_core.actions.sources.email import _dec as dec
    return dec(v)


def _host_of(url: str) -> str:
    m = re.match(r"^[a-z]+://([^/:?#]+)", str(url or "").strip(), re.I)
    return m.group(1).lower() if m else ""


def configured_hosts() -> "dict[str, str]":
    """Hosts of the configured Jira / Confluence (``""`` when unset)."""
    out = {"jira": "", "confluence": ""}
    try:
        from aiforge_core.runtime.tools import _http_integration as _http
        out["jira"] = _host_of(_http.integration_conf("jira", "JIRA").get("base_url"))
        out["confluence"] = _host_of(
            _http.integration_conf("confluence", "CONFLUENCE").get("base_url"))
    except Exception:  # noqa: BLE001 — detection still works on headers alone
        pass
    return out


def _dom_match(domain: str, want: str) -> bool:
    want = want.lower().lstrip("@").strip()
    return bool(want) and (domain == want or domain.endswith("." + want))


def _host_related(domain: str, host: str) -> bool:
    """The sender domain belongs to the configured host (jira.acme.io ↔ acme.io)."""
    if not domain or not host:
        return False
    return host == domain or host.endswith("." + domain) or domain.endswith("." + host)


def _kw_re(keyword: str) -> str:
    """Whole words: "PO" is not in "report". A trailing * matches any ending."""
    k = keyword.strip()
    tail = "" if k.endswith("*") else r"(?![^\W_])"
    words = r"\s+".join(re.escape(w) for w in k.rstrip("*").split())
    return r"(?<![^\W_])" + words + tail


class Ctx:
    """What :func:`classify` needs besides the message."""

    def __init__(self, cfg: "dict | None" = None, hosts: "dict | None" = None):
        cfg = normalise(cfg or {})
        self.targets = set(cfg["enabled_targets"])
        self.rules = [(re.compile("|".join(_kw_re(k) for k in r["keywords"]), re.I),
                       r["source"], KW + r["folder"], r["keywords"])
                      for r in cfg["keyword_rules"]]
        # A rule for Jira mail needs Jira mail recognised, sorted or not.
        self.enabled = self.targets | {s for _p, s, _t, _k in self.rules if s != "any"}
        self.extra = cfg["extra_rules"]
        self.hosts = hosts if hosts is not None else configured_hosts()


def _automated(msg, addr: str) -> bool:
    from aiforge_core.actions.sources.email import is_automated
    return is_automated(msg, addr)


def _extra_rule(msg, addr: str, subject: str, ctx: Ctx) -> "tuple[str | None, str]":
    dom = addr.rsplit("@", 1)[-1] if "@" in addr else ""
    subj = subject.strip().lower()
    for t in TARGETS:
        if t not in ctx.enabled:
            continue
        r = ctx.extra.get(t) or {}
        if addr and addr in [s.lower() for s in r.get("senders") or []]:
            return t, "your rule: sender"
        if dom and any(_dom_match(dom, d) for d in r.get("domains") or []):
            return t, "your rule: domain"
        if subj and any(subj.startswith(p.strip().lower())
                        for p in r.get("subject_prefixes") or [] if p.strip()):
            return t, "your rule: subject prefix"
    return None, ""


def _atlassian(msg, addr: str, name: str, ctx: Ctx) -> "tuple[str | None, str]":
    """Jira / Confluence from headers. ``("?", why)`` = an Atlassian
    notification sender whose product the headers do not say (peek the body)."""
    local, _, dom = addr.partition("@")
    mid = str(msg.get("Message-ID") or "").strip()
    refs = " ".join(str(msg.get(h) or "") for h in ("In-Reply-To", "References"))
    auto = _automated(msg, addr)
    atl_dom = _dom_match(dom, "atlassian.net")
    jhost, chost = ctx.hosts.get("jira") or "", ctx.hosts.get("confluence") or ""
    if msg.get("X-JIRA-FingerPrint"):
        return "jira", "X-JIRA-FingerPrint header"
    if _JIRA_MSGID.search(mid):
        return "jira", "Jira Message-ID"
    if _CONF_MSGID.search(mid):
        return "confluence", "Confluence Message-ID"
    x_atl = any(k.lower().startswith("x-atlassian") for k in msg.keys())
    product_sender = atl_dom or x_atl or _host_related(dom, jhost) or _host_related(dom, chost)
    lp = local.lower()
    for prod in ("jira", "confluence"):
        if lp == prod or lp.startswith(prod + "-") or lp.endswith("-" + prod) \
                or lp.startswith(prod + "+") or lp.startswith(prod + "."):
            host = jhost if prod == "jira" else chost
            if atl_dom or x_atl or _host_related(dom, host) or auto:
                return prod, f"{prod} notification sender"
    dm = _PRODUCT_DISPLAY.search(name or "")
    if dm and (product_sender or auto):
        prod = (dm.group(1) or dm.group(2)).lower()
        return prod, f"sender shown as {LABELS[prod]}"
    if (auto or product_sender) and re.search(r"<\s*jira\.", refs, re.I):
        return "jira", "reply in a Jira notification thread"
    lid = _dec(msg.get("List-Id")).lower()
    if product_sender and lid:
        for prod in ("jira", "confluence"):
            if prod in lid:
                return prod, "List-Id"
    if atl_dom or x_atl:
        # Atlassian notification without the product in the headers.
        if "@" in mid:
            right = mid.rsplit("@", 1)[-1].lower()
            if "jira" in right:
                return "jira", "Jira Message-ID host"
            if "confluence" in right:
                return "confluence", "Confluence Message-ID host"
        return "?", "Atlassian sender"
    if auto and (_host_related(dom, jhost) or _host_related(dom, chost)):
        if "@" in mid:
            right = mid.rsplit("@", 1)[-1].strip("> ").lower()
            if jhost and right == jhost:
                return "jira", "Message-ID from the Jira host"
            if chost and right == chost:
                return "confluence", "Message-ID from the Confluence host"
        return "?", "sender from the Jira / Confluence domain"
    return None, ""


def _teams(msg, addr: str, name: str, subject: str) -> "tuple[str | None, str]":
    local, _, dom = addr.partition("@")
    if any(_dom_match(dom, d) for d in _TEAMS_DOMAINS):
        return "teams", "Teams sender"
    ms_dom = any(_dom_match(dom, d) for d in _MS_DOMAINS)
    auto = _automated(msg, addr)
    display = bool(_TEAMS_DISPLAY.search((name or "").strip()))
    if display and (ms_dom or auto):
        return "teams", "sender shown as Microsoft Teams"
    ms_hdr = any(("teams" in str(v).lower())
                 for k, v in msg.items()
                 if k.lower().startswith(("x-ms-", "x-microsoft-")))
    if ms_hdr and auto and (ms_dom or display or _TEAMS_SUBJECT.search(subject)):
        return "teams", "Microsoft Teams notification header"
    if ms_dom and auto and _TEAMS_SUBJECT.search(subject):
        return "teams", "Teams notification subject"
    return None, ""


def classify(msg, ctx: "Ctx | None" = None) -> "tuple[str | None, str]":
    """``(target, reason)`` for a parsed message (headers suffice). ``target``
    is ``"jira" | "confluence" | "teams"``, ``"?"`` (Atlassian sender, product
    unknown — see :func:`classify_body`) or None."""
    ctx = ctx or Ctx()
    name, addr = parseaddr(str(msg.get("From") or msg.get("Sender") or ""))
    name, addr = _dec(name), (addr or "").strip().lower()
    subject = _dec(msg.get("Subject"))
    t, why = _extra_rule(msg, addr, subject, ctx)
    if t:
        return t, why
    t, why = _atlassian(msg, addr, name, ctx)
    if t == "?" and not ({"jira", "confluence"} & ctx.enabled):
        t = None
    if t and t != "?" and t not in ctx.enabled:
        t = None
    if t:
        return t, why
    if "teams" in ctx.enabled:
        t, why = _teams(msg, addr, name, subject)
        if t:
            return t, why
    return None, ""


def route(msg, product: "str | None", ctx: Ctx) -> "tuple[str | None, str]":
    """Where a message goes: the first keyword rule matching its subject or
    sender, else its ``product`` folder (:func:`classify`'s answer)."""
    if ctx.rules:
        text = _dec(msg.get("Subject")) + "\n" + _dec(msg.get("From") or msg.get("Sender"))
        for pat, source, target, _kws in ctx.rules:
            m = pat.search(text) if source in ("any", product) else None
            if m:
                return target, f"your keyword: {m.group(0)}"
    return (product, "") if product in ctx.targets else (None, "")


def classify_body(text: str, ctx: Ctx) -> "str | None":
    """The product of an Atlassian notification from a link in its body."""
    jhost, chost = ctx.hosts.get("jira") or "", ctx.hosts.get("confluence") or ""
    for m in _LINK_HOST.finditer(text or ""):
        host, path = m.group(1).lower(), (m.group(2) or "")
        if jhost and host == jhost and jhost != chost:
            return "jira" if "jira" in ctx.enabled else None
        if chost and host == chost and jhost != chost:
            return "confluence" if "confluence" in ctx.enabled else None
        if host.endswith("atlassian.net") or host in (jhost, chost):
            if path.startswith("/wiki/") or "/pages/viewpage.action" in path \
                    or path.startswith("/display/"):
                return "confluence" if "confluence" in ctx.enabled else None
            if path.startswith("/browse/") or "/jira/" in path:
                return "jira" if "jira" in ctx.enabled else None
    return None


def body_for_links(msg, cap: int = 8192) -> str:
    """Decoded text of a parsed message's text parts (HTML kept raw, so
    ``href`` links survive), first ``cap`` chars."""
    out: list[str] = []
    try:
        parts = msg.walk() if msg.is_multipart() else [msg]
        for part in parts:
            if part.get_content_maintype() != "text":
                continue
            payload = part.get_payload(decode=True) or b""
            out.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
            if sum(len(x) for x in out) >= cap:
                break
    except Exception:  # noqa: BLE001
        pass
    return "".join(out)[:cap]


def raw_body_text(raw: bytes) -> str:
    """Best-effort text of a ``BODY[TEXT]`` peek (MIME part headers, quoted-
    printable soft breaks and ``=3D``, a leading base64 block)."""
    import base64
    import binascii
    txt = raw.decode("utf-8", "replace")
    txt = re.sub(r"=\r?\n", "", txt).replace("=3D", "=").replace("=3d", "=")
    extra = []
    for block in re.findall(r"(?:^[A-Za-z0-9+/=]{40,}\r?\n){2,}", txt, re.M)[:2]:
        try:
            extra.append(base64.b64decode(re.sub(r"\s+", "", block) + "==",
                                          validate=False).decode("utf-8", "replace"))
        except (binascii.Error, ValueError):
            pass
    return txt + "\n".join(extra)


# ─────────────────────────── IMAP helpers ───────────────────────────

_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.+)$')
_UID_RE = re.compile(rb"UID\s+(\d+)")
_FLAGS_RE = re.compile(rb"FLAGS\s+\(([^)]*)\)")


def _q(name: str) -> str:
    from aiforge_core.actions.sources.email import _quote_mailbox
    return _quote_mailbox(name)


def _ok(typ) -> bool:
    return str(typ).upper() == "OK"


def _uidset(uids) -> str:
    """``[1,2,3,7]`` → ``"1:3,7"``."""
    u = sorted({int(x) for x in uids})
    out, i = [], 0
    while i < len(u):
        j = i
        while j + 1 < len(u) and u[j + 1] == u[j] + 1:
            j += 1
        out.append(str(u[i]) if i == j else f"{u[i]}:{u[j]}")
        i = j + 1
    return ",".join(out)


def _expand(s: str) -> "list[int]":
    out: list[int] = []
    for part in str(s or "").split(","):
        if ":" in part:
            a, b = part.split(":", 1)
            a, b = int(a), int(b)
            step = 1 if b >= a else -1
            out.extend(range(a, b + step, step))
        elif part.strip().isdigit():
            out.append(int(part))
    return out


def capabilities(srv) -> "set[str]":
    """Capabilities AFTER login (servers advertise MOVE / UIDPLUS only then)."""
    caps: set[str] = set()
    try:
        typ, data = srv.capability()
        if _ok(typ) and data and data[0]:
            raw = data[0].decode() if isinstance(data[0], bytes) else str(data[0])
            caps = {c.upper() for c in raw.split()}
    except Exception:  # noqa: BLE001
        pass
    if not caps:
        caps = {str(c).upper() for c in (getattr(srv, "capabilities", ()) or ())}
    return caps


def mode_for(caps: "set[str]") -> str:
    if "MOVE" in caps:
        return "move"
    if "UIDPLUS" in caps:
        return "copy+expunge"
    return "copy-only"


def list_folders(srv) -> "list[tuple[str, str, str]]":
    """``[(flags_lower, delimiter, name)]`` from ``LIST "" *``."""
    try:
        typ, data = srv.list()
    except Exception:  # noqa: BLE001
        return []
    out = []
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
        d = m.group("delim").decode()
        d = "" if d == "NIL" else d.strip('"').replace("\\\\", "\\")
        out.append((m.group("flags").decode("utf-8", "replace").lower(), d, name))
    return out


def personal_prefix(srv) -> str:
    """The personal NAMESPACE prefix (``"INBOX."`` on Courier / Cyrus)."""
    try:
        typ, data = srv.namespace()
    except Exception:  # noqa: BLE001
        return ""
    if not _ok(typ) or not data or not data[0]:
        return ""
    raw = data[0].decode("utf-8", "replace") if isinstance(data[0], bytes) else str(data[0])
    m = re.match(r'^\s*\(\(\s*"([^"]*)"', raw)
    return m.group(1) if m else ""


def resolve_folder(name: str, *, parent: str, delim: str, prefix: str,
                   existing: "list[str]") -> str:
    """The full mailbox name for a target folder on this server."""
    base = str(name or "").strip()
    if parent:
        p = parent.strip()
        full = (p.rstrip(delim) + delim + base) if delim else base
    elif prefix and not base.startswith(prefix):
        full = prefix + base
    else:
        full = base
    if full in existing:
        return full
    low = {e.lower(): e for e in existing}
    return low.get(full.lower(), full)


def _parse_fetch(data) -> "dict[int, tuple[bytes, str]]":
    """``{uid: (literal, flags)}`` from a (multi-message) UID FETCH response."""
    out: dict[int, tuple[bytes, str]] = {}
    items = list(data or [])
    for i, part in enumerate(items):
        if not (isinstance(part, tuple) and len(part) >= 2):
            continue
        meta = part[0] if isinstance(part[0], (bytes, bytearray)) else b""
        trail = items[i + 1] if i + 1 < len(items) and isinstance(
            items[i + 1], (bytes, bytearray)) else b""
        m = _UID_RE.search(meta) or _UID_RE.search(trail)
        if not m:
            continue
        f = _FLAGS_RE.search(meta) or _FLAGS_RE.search(trail)
        out[int(m.group(1))] = (bytes(part[1] or b""),
                                f.group(1).decode("utf-8", "replace") if f else "")
    return out


def _search(srv, since_days) -> "list[int]":
    if since_days:
        try:
            days = max(0.0, float(since_days))
        except (TypeError, ValueError):
            days = 0.0
        date = time.strftime("%d-%b-%Y", time.gmtime(time.time() - days * 86400))
        typ, data = srv.uid("SEARCH", "SINCE", date)
    else:
        typ, data = srv.uid("SEARCH", "ALL")
    if not _ok(typ):
        raise RuntimeError("IMAP search failed")
    return sorted({int(x) for x in (data[0].split() if data and data[0] else [])
                   if x.isdigit()})


def _rule_folder(name: str, *, parent: str, delim: str, prefix: str,
                 folders: "list[tuple[str, str, str]]") -> str:
    """A keyword rule's mailbox: an existing folder by that name (any case; a
    trash name = the mailbox's own trash), else a new one like the others."""
    from aiforge_core.runtime.tools.email_search import TRASH_NAMES, trash_folder
    if delim and delim != "/":
        name = name.replace("/", delim)
    existing = [n for _f, _d, n in folders]
    low = {e.lower(): e for e in existing}
    if name.lower() in low:
        return low[name.lower()]
    if name.lower() in TRASH_NAMES:
        trash = trash_folder(folders)
        if trash:
            return trash
    return resolve_folder(name, parent=parent, delim=delim, prefix=prefix, existing=existing)


def _scan_folder(srv, folder: str, ctx: Ctx, *, since_days, cap: int,
                 targets: "set[str]") -> "tuple[list[dict], int, list[str]]":
    """Classify the newest ``cap`` messages of the SELECTED folder.
    → ``(hits [{uid, target, message_id, subject, reason}], scanned, errors)``."""
    uids = _search(srv, since_days)
    uids = list(reversed(uids))[:cap]
    hits: list[dict] = []
    errors: list[str] = []
    unknown: list[tuple[int, dict, object]] = []

    def add(row: dict, msg, product) -> None:
        t, why = route(msg, product, ctx)
        if t and t in targets:
            row.update(target=t, reason=why or row["reason"])
            hits.append(row)

    for i in range(0, len(uids), BATCH):
        chunk = uids[i:i + BATCH]
        try:
            typ, data = srv.uid("FETCH", _uidset(chunk),
                                f"(UID FLAGS BODY.PEEK[HEADER]<0.{HEADER_BYTES}>)")
            if not _ok(typ):
                raise RuntimeError(f"FETCH {typ}")
        except Exception as exc:  # noqa: BLE001 — one bad batch, not the run
            errors.append(f"{folder}: reading headers failed ({exc})")
            continue
        for uid, (raw, flags) in _parse_fetch(data).items():
            if "\\deleted" in flags.lower():
                continue            # already marked deleted: leave it alone
            try:
                msg = _email.message_from_bytes(raw)
                t, why = classify(msg, ctx)
            except Exception:  # noqa: BLE001
                continue
            if not t and not ctx.rules:
                continue
            row = {"uid": uid, "target": t, "reason": why,
                   "message_id": (re.findall(r"<[^<>\s]+>", str(msg.get("Message-ID") or ""))
                                  or [""])[0],
                   "subject": _dec(msg.get("Subject"))[:200] or "(no subject)"}
            if t == "?":
                unknown.append((uid, row, msg))
            else:
                add(row, msg, t)
    for n, (uid, row, msg) in enumerate(unknown):
        if n >= 500:                # no more body peeks; keyword rules still apply
            add(row, msg, None)
            continue
        try:
            typ, data = srv.uid("FETCH", str(uid), f"(UID BODY.PEEK[TEXT]<0.{BODY_PEEK}>)")
            raw = next(iter(_parse_fetch(data).values()), (b"", ""))[0] if _ok(typ) else b""
        except Exception:  # noqa: BLE001
            raw = b""
        row["reason"] += " + link in the body"
        add(row, msg, classify_body(raw_body_text(raw), ctx))
    hits.sort(key=lambda r: -r["uid"])
    return hits, len(uids), errors


# ─────────────────────────── connection / gating ─────────────────────

class SortError(RuntimeError):
    def __init__(self, error: str, hint: str = ""):
        super().__init__(error)
        self.error, self.hint = error, hint

    def as_dict(self) -> dict:
        d = {"ok": False, "error": self.error}
        if self.hint:
            d["hint"] = self.hint
        return d


def _client(client=None):
    if client is not None:
        return client
    from aiforge_core.actions.sources.email import ImapClient
    return ImapClient()


def _gate(client, *, write: bool) -> None:
    """Raise :class:`SortError` when mail is off / not configured / refused."""
    if client.disabled():
        raise SortError("email_disabled", "email is switched off (AIFORGE_EMAIL_DISABLE=1)")
    conf = client.conf()
    host = str(conf.get("host") or "")
    if not host:
        raise SortError("email_not_configured",
                        "connect a mailbox in Settings → Integrations → Email (IMAP)")
    from aiforge_core.net import egress
    ref = egress.allow("email", host, method="POST" if write else "GET")
    if ref is not None:
        raise SortError(str(ref.get("error") or "egress_refused"), str(ref.get("hint") or ""))


def _close(srv) -> None:
    for op in ("close", "logout"):
        try:
            getattr(srv, op)()
        except Exception:  # noqa: BLE001
            pass


def _excluded(folders: "list[tuple[str, str, str]]", target_names) -> "set[str]":
    """Never sort out of: the Sent folder (SPECIAL-USE or name), Drafts, Trash,
    Junk, and the target folders themselves."""
    from aiforge_core.actions.sources.email import SENT_NAMES
    out = {n.lower() for n in target_names}
    for flags, _d, name in folders:
        if any(f in flags for f in ("\\sent", "\\drafts", "\\trash", "\\junk")):
            out.add(name.lower())
    out |= {n.lower() for n in SENT_NAMES}
    try:
        from aiforge_core.actions import settings
        sf = str(settings.source("email").get("sent_folder") or "").strip()
        if sf:
            out.add(sf.lower())
    except Exception:  # noqa: BLE001
        pass
    return out


def _source_folders(folders) -> "list[str]":
    if isinstance(folders, str):
        folders = folders.split(",")
    out = [str(f).strip() for f in (folders or []) if str(f).strip()]
    return out or ["INBOX"]


def _want_targets(cfg: dict, targets) -> "set[str]":
    known = all_targets(cfg)
    en = {t for t in known if t in cfg["enabled_targets"] or t.startswith(KW)}
    if targets is None:
        return en
    if isinstance(targets, str):
        targets = targets.split(",")
    return {t for t in (str(x).strip() for x in targets) if t in known}


def _layout(srv, cfg: dict, names: "dict | None") -> dict:
    """Server folder layout + the full target folder names."""
    folders = list_folders(srv)
    delim = next((d for _f, d, n in folders if n.upper() == "INBOX" and d), "") \
        or next((d for _f, d, _n in folders if d), "")
    prefix = personal_prefix(srv)
    existing = [n for _f, _d, n in folders]
    fn = dict(cfg["folder_names"])
    for t, v in (names or {}).items():
        if t in TARGETS and v and valid_folder_name(str(v)):
            fn[t] = str(v).strip()
    full = {t: resolve_folder(fn[t], parent=cfg["parent"], delim=delim,
                              prefix=prefix, existing=existing) for t in TARGETS}
    for r in cfg["keyword_rules"]:
        full[KW + r["folder"]] = _rule_folder(r["folder"], parent=cfg["parent"], delim=delim,
                                              prefix=prefix, folders=folders)
    return {"folders": folders, "delim": delim, "prefix": prefix,
            "existing": existing, "target_folders": full}


# ─────────────────────────── preview ────────────────────────────────

def preview(folders=None, since_days=None, *, targets=None, folder_names=None,
            client=None, cfg: "dict | None" = None, hosts: "dict | None" = None) -> dict:
    """Read-only: what :func:`apply` would move. Never changes the mailbox."""
    cfg = normalise(cfg if cfg is not None else current_settings())
    client = _client(client)
    try:
        _gate(client, write=False)
    except SortError as exc:
        return exc.as_dict()
    want = _want_targets(cfg, targets)
    ctx = Ctx(cfg, hosts)
    srv = client.open()
    every = all_targets(cfg)
    out = {t: {"folder": "", "label": _label(t), "count": 0, "samples": [],
               "enabled": t in want} for t in every}
    scanned, errors = 0, []
    caps: set[str] = set()
    try:
        caps = capabilities(srv)
        lay = _layout(srv, cfg, folder_names)
        for t in every:
            out[t]["folder"] = lay["target_folders"][t]
            out[t]["exists"] = lay["target_folders"][t] in lay["existing"]
        skip = _excluded(lay["folders"], lay["target_folders"].values())
        for folder in _source_folders(folders):
            if folder.lower() in skip:
                errors.append(f"{folder}: skipped (Sent / target / system folder)")
                continue
            typ, _ = srv.select(_q(folder), readonly=True)          # EXAMINE
            if not _ok(typ):
                errors.append(f"{folder}: cannot open")
                continue
            hits, n, errs = _scan_folder(srv, folder, ctx, since_days=since_days,
                                         cap=SCAN_CAP, targets=set(every))
            scanned += n
            errors += errs
            for h in hits:
                o = out[h["target"]]
                o["count"] += 1
                if len(o["samples"]) < SAMPLES:
                    o["samples"].append({"subject": h["subject"], "folder": folder,
                                         "reason": h["reason"]})
    finally:
        _close(srv)
    total = sum(o["count"] for t, o in out.items() if t in want)
    return {"ok": True, "targets": out, "scanned": scanned, "total": total,
            "max_per_run": cfg["max_per_run"],
            "capabilities": {"move": "MOVE" in caps, "uidplus": "UIDPLUS" in caps},
            "mode": mode_for(caps), "errors": errors}


# ─────────────────────────── moving ─────────────────────────────────

def _copyuid(srv) -> "dict[int, int]":
    """``{old_uid: new_uid}`` from the last COPYUID response code (if any)."""
    try:
        typ, data = srv.response("COPYUID")
    except Exception:  # noqa: BLE001
        return {}
    out: dict[int, int] = {}
    for d in data or []:
        if not d:
            continue
        s = d.decode() if isinstance(d, bytes) else str(d)
        parts = s.split()
        if len(parts) >= 3:
            src, dst = _expand(parts[1]), _expand(parts[2])
            if len(src) == len(dst):
                out.update(dict(zip(src, dst)))
    return out


def transfer(srv, uids: "list[int]", dest: str, mode: str) -> "dict[int, int]":
    """Move ``uids`` of the selected folder to ``dest``. Raises on failure
    (nothing half-done is left flagged \\Deleted)."""
    s = _uidset(uids)
    _copyuid(srv)                                  # drop a stale code
    if mode == "move":
        typ, data = srv.uid("MOVE", s, _q(dest))
        if not _ok(typ):
            raise RuntimeError(f"MOVE refused: {data!r}"[:200])
        return _copyuid(srv)
    typ, data = srv.uid("COPY", s, _q(dest))
    if not _ok(typ):
        raise RuntimeError(f"COPY refused: {data!r}"[:200])
    mapping = _copyuid(srv)
    if mode == "copy+expunge":
        typ, _ = srv.uid("STORE", s, "+FLAGS.SILENT", "(\\Deleted)")
        if not _ok(typ):
            raise RuntimeError("could not flag the originals; copies kept, originals untouched")
        try:
            typ, _ = srv.uid("EXPUNGE", s)          # UIDPLUS: exactly these UIDs
            if not _ok(typ):
                raise RuntimeError("UID EXPUNGE refused")
        except Exception:
            try:
                srv.uid("STORE", s, "-FLAGS.SILENT", "(\\Deleted)")
            except Exception:  # noqa: BLE001
                pass
            raise
    return mapping


def _ensure_folder(srv, name: str, existing: "list[str]") -> None:
    if name in existing:
        return
    typ, data = srv.create(_q(name))
    if not _ok(typ):
        # A racing client / case-insensitive server may already have it.
        if name.lower() not in {e.lower() for e in list_folders_names(srv)}:
            raise RuntimeError(f"cannot create folder {name!r}: {data!r}"[:200])
    try:
        srv.subscribe(_q(name))
    except Exception:  # noqa: BLE001 — subscription is cosmetic
        pass
    existing.append(name)


def list_folders_names(srv) -> "list[str]":
    return [n for _f, _d, n in list_folders(srv)]


# ─────────────────────────── run log ────────────────────────────────

def _runs_path() -> Path:
    from aiforge_core.config.paths import config_dir
    return Path(str(config_dir())) / "mail_sort_runs.json"


def _load_runs() -> "list[dict]":
    try:
        raw = json.loads(_runs_path().read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except FileNotFoundError:
        return []
    except Exception as exc:  # noqa: BLE001
        log.warning("mail sort run log unreadable: %s", exc)
        return []


def _save_runs(runs: "list[dict]") -> None:
    from aiforge_core.config import _atomic
    p = _runs_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    _atomic.write_text(p, json.dumps(runs[-RUNS_KEPT:], indent=1))


def _record(run: dict) -> None:
    runs = [r for r in _load_runs() if r.get("run_id") != run["run_id"]]
    runs.append(run)
    _save_runs(runs)


def get_run(run_id: str) -> "dict | None":
    return next((r for r in _load_runs() if r.get("run_id") == run_id), None)


def runs(limit: int = 20) -> "list[dict]":
    """Newest first, without the per-message list (``samples`` = 5 subjects)."""
    out = []
    for r in reversed(_load_runs()):
        out.append({k: r.get(k) for k in ("run_id", "at", "mode", "moved", "reason",
                                          "undone", "undone_at", "errors", "folders",
                                          "restored")}
                   | {"count": len(r.get("moves") or []),
                      "samples": [m.get("subject") for m in (r.get("moves") or [])[:5]]})
        if len(out) >= limit:
            break
    return out


# ─────────────────────────── apply / undo ───────────────────────────

def _move_hits(srv, folder: str, hits: "list[dict]", lay: dict, mode: str,
               budget: int) -> "tuple[list[dict], list[str]]":
    """Move ``hits`` (of the selected, writable ``folder``) per target, in
    batches. → (logged moves, errors)."""
    moves: list[dict] = []
    errors: list[str] = []
    by_t: dict[str, list[dict]] = {}
    for h in hits:
        by_t.setdefault(h["target"], []).append(h)
    for t, rows in by_t.items():
        dest = lay["target_folders"][t]
        try:
            _ensure_folder(srv, dest, lay["existing"])
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{_label(t)}: {exc}")
            continue
        for i in range(0, len(rows), BATCH):
            if len(moves) >= budget:
                return moves, errors
            chunk = rows[i:i + BATCH][:budget - len(moves)]
            try:
                mapping = transfer(srv, [r["uid"] for r in chunk], dest, mode)
            except Exception as exc:  # noqa: BLE001 — isolate the batch
                errors.append(f"{folder} → {dest}: {exc}"[:300])
                continue
            for r in chunk:
                moves.append({"from_folder": folder, "to_folder": dest, "target": t,
                              "message_id": r["message_id"], "subject": r["subject"],
                              "uid": r["uid"], "new_uid": mapping.get(r["uid"])})
    return moves, errors


def apply(folders=None, since_days=None, *, targets=None, folder_names=None,
          confirm: bool = False, reason: str = "user", client=None,
          cfg: "dict | None" = None, hosts: "dict | None" = None) -> dict:
    """Move the detected notification mail. ``confirm`` must be true (the
    user's click); :func:`auto_sort` passes it for the owner's setting."""
    if not confirm:
        return {"ok": False, "error": "confirm_required",
                "hint": "send {\"confirm\": true} to move these emails"}
    cfg = normalise(cfg if cfg is not None else current_settings())
    client = _client(client)
    from aiforge_core.net import egress
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "error": "busy", "hint": "a sort is already running"}
    try:
        with egress.mailbox_write(f"mail sort ({reason})"):
            try:
                _gate(client, write=True)
            except SortError as exc:
                return exc.as_dict()
            want = _want_targets(cfg, targets)
            ctx = Ctx(cfg, hosts)
            srv = client.open()
            run = {"run_id": "ms-" + uuid.uuid4().hex[:12], "at": time.time(),
                   "reason": reason, "moves": [], "errors": [], "undone": False,
                   "folders": _source_folders(folders)}
            lay: dict = {}
            try:
                caps = capabilities(srv)
                mode = mode_for(caps)
                run["mode"] = mode
                lay = _layout(srv, cfg, folder_names)
                skip = _excluded(lay["folders"], lay["target_folders"].values())
                budget = cfg["max_per_run"]
                for folder in run["folders"]:
                    if folder.lower() in skip:
                        run["errors"].append(f"{folder}: skipped (Sent / target / system folder)")
                        continue
                    typ, _ = srv.select(_q(folder), readonly=False)
                    if not _ok(typ):
                        run["errors"].append(f"{folder}: cannot open")
                        continue
                    hits, _n, errs = _scan_folder(srv, folder, ctx, since_days=since_days,
                                                  cap=SCAN_CAP, targets=want)
                    run["errors"] += errs
                    moves, errs = _move_hits(srv, folder, hits, lay, mode,
                                             budget - len(run["moves"]))
                    run["moves"] += moves
                    run["errors"] += errs
                    if len(run["moves"]) >= budget:
                        run["more"] = len(hits) > len(moves)
                        break
            finally:
                _close(srv)
            run["moved"] = {t: sum(1 for m in run["moves"] if m["target"] == t)
                            for t in all_targets(cfg)}
            run["target_folders"] = dict(lay.get("target_folders") or {})
            if run["moves"]:
                _record(run)
            out = {"ok": not (run["errors"] and not run["moves"]),
                   "run_id": run["run_id"] if run["moves"] else None,
                   "moved": run["moved"], "errors": run["errors"], "mode": run.get("mode"),
                   "target_folders": run["target_folders"], "more": bool(run.get("more"))}
            if run.get("mode") == "copy-only" and run["moves"]:
                out["note"] = ("this mail server has neither MOVE nor UIDPLUS: the emails "
                               "were COPIED to the folders and the originals left in place")
            return out
    finally:
        _LOCK.release()


def undo(run_id: str, *, confirm: bool = False, client=None) -> dict:
    """Move a logged run's messages back to the folders they came from."""
    if not confirm:
        return {"ok": False, "error": "confirm_required",
                "hint": "send {\"confirm\": true} to move these emails back"}
    run = get_run(run_id)
    if run is None:
        return {"ok": False, "error": "unknown_run"}
    if run.get("undone"):
        return {"ok": False, "error": "already_undone"}
    if run.get("mode") == "copy-only":
        return {"ok": False, "error": "copy_only_run",
                "hint": ("that run only copied (the server has no MOVE / UIDPLUS); the "
                         "originals never left their folder, and removing the copies "
                         "would need a full EXPUNGE, which is never done")}
    client = _client(client)
    from aiforge_core.net import egress
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "error": "busy", "hint": "a sort is already running"}
    try:
        with egress.mailbox_write(f"mail sort undo {run_id}"):
            try:
                _gate(client, write=True)
            except SortError as exc:
                return exc.as_dict()
            srv = client.open()
            restored, missing, errors = 0, [], []
            try:
                mode = mode_for(capabilities(srv))
                if mode == "copy-only":
                    return {"ok": False, "error": "server_cannot_move",
                            "hint": "this mail server has neither MOVE nor UIDPLUS"}
                groups: dict[tuple[str, str], list[dict]] = {}
                for m in run.get("moves") or []:
                    groups.setdefault((m["to_folder"], m["from_folder"]), []).append(m)
                for (cur_folder, back_to), ms in groups.items():
                    typ, _ = srv.select(_q(cur_folder), readonly=False)
                    if not _ok(typ):
                        errors.append(f"{cur_folder}: cannot open")
                        missing += [m.get("subject") for m in ms]
                        continue
                    uids: list[int] = []
                    for m in ms:
                        uid = _find(srv, m)
                        if uid:
                            uids.append(uid)
                        else:
                            missing.append(m.get("subject"))
                    for i in range(0, len(uids), BATCH):
                        chunk = uids[i:i + BATCH]
                        try:
                            transfer(srv, chunk, back_to, mode)
                            restored += len(chunk)
                        except Exception as exc:  # noqa: BLE001
                            errors.append(f"{cur_folder} → {back_to}: {exc}"[:300])
            finally:
                _close(srv)
            run["undone"] = True
            run["undone_at"] = time.time()
            run["restored"] = restored
            _record(run)
            return {"ok": not errors, "run_id": run_id, "restored": restored,
                    "missing": len(missing), "missing_samples": missing[:10],
                    "errors": errors}
    finally:
        _LOCK.release()


def _find(srv, m: dict) -> "int | None":
    """A logged message's UID in the SELECTED folder: by Message-ID, else the
    COPYUID-reported UID."""
    mid = str(m.get("message_id") or "")
    if mid and "\r" not in mid and "\n" not in mid:
        try:
            typ, data = srv.uid("SEARCH", "HEADER", "Message-ID", _q(mid))
            if _ok(typ) and data and data[0]:
                found = [int(x) for x in data[0].split() if x.isdigit()]
                if found:
                    return max(found)
        except Exception:  # noqa: BLE001
            pass
    nu = m.get("new_uid")
    if nu and not mid:
        return int(nu)
    return None


# ─────────────────────────── auto-sort (email scan) ─────────────────

def auto_enabled() -> bool:
    try:
        return bool(current_settings().get("auto_sort_mail"))
    except Exception:  # noqa: BLE001
        return False


def auto_sort(srv, picks: "dict[str, list[dict]]", *, client, cfg: "dict | None" = None
              ) -> dict:
    """Move the given newly-scanned messages (``{folder: [{uid, target,
    message_id, subject}]}``) over the email scan's open connection. Only
    when the owner enabled ``auto_sort_mail``. Never raises."""
    cfg = normalise(cfg if cfg is not None else current_settings())
    if not cfg["auto_sort_mail"] or not any(picks.values()):
        return {"ok": True, "skipped": True}
    from aiforge_core.net import egress
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "error": "busy"}
    try:
        with egress.mailbox_write("mail auto-sort (owner setting)"):
            try:
                _gate(client, write=True)
            except SortError as exc:
                return exc.as_dict()
            run = {"run_id": "ms-" + uuid.uuid4().hex[:12], "at": time.time(),
                   "reason": "auto", "moves": [], "errors": [], "undone": False,
                   "folders": list(picks)}
            try:
                mode = mode_for(capabilities(srv))
                run["mode"] = mode
                lay = _layout(srv, cfg, None)
                skip = _excluded(lay["folders"], lay["target_folders"].values())
                want = _want_targets(cfg, None)
                # Moved before and in this folder again = the user put it back
                # (undo, or by hand): leave it there.
                back = {m.get("message_id") for r in _load_runs() for m in r.get("moves") or []}
                for folder, rows in picks.items():
                    rows = [r for r in rows if r.get("target") in want
                            and not (r.get("message_id") and r["message_id"] in back)]
                    if not rows or folder.lower() in skip:
                        continue
                    typ, _ = srv.select(_q(folder), readonly=False)
                    if not _ok(typ):
                        run["errors"].append(f"{folder}: cannot open")
                        continue
                    moves, errs = _move_hits(srv, folder, rows, lay, mode,
                                             cfg["max_per_run"] - len(run["moves"]))
                    run["moves"] += moves
                    run["errors"] += errs
            except Exception as exc:  # noqa: BLE001
                run["errors"].append(str(exc)[:300])
            run["moved"] = {t: sum(1 for m in run["moves"] if m["target"] == t)
                            for t in all_targets(cfg)}
            if run["moves"]:
                _record(run)
            return {"ok": not run["errors"], "run_id": run["run_id"] if run["moves"] else None,
                    "moved": run["moved"], "errors": run["errors"], "mode": run.get("mode")}
    finally:
        _LOCK.release()


__all__ = ["TARGETS", "DEFAULTS", "Ctx", "classify", "classify_body", "preview",
           "apply", "undo", "runs", "get_run", "auto_sort", "auto_enabled", "route",
           "normalise", "merge", "transfer", "resolve_folder"]
