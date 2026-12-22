"""Finding mail on the IMAP server, and moving found mail to the trash folder.

The search runs ON the server (UID SEARCH), so a hit is found however old it is
and only the hits are downloaded. ``email_trash`` only ever MOVES — to the
mailbox's own trash / Deleted Items folder, never expunging anything it did not
just copy there — and every run is logged with the mail sorter's, so it can be
undone.
"""
from __future__ import annotations

import contextlib
import re
import time
import uuid

TERMS_MAX = 8
TRASH_DEFAULT = 50
TRASH_MAX = 500
_ALL_KEYS = ("SUBJECT", "FROM", "TEXT")      # TEXT = headers + body
_HEAD_KEYS = ("SUBJECT", "FROM")
_FIELD_KEYS = {"subject": ("SUBJECT",), "from": ("FROM",), "to": ("TO", "CC"),
               "body": ("BODY",)}
_TERM = re.compile(r'(?:(subject|from|to|body):)?(?:"([^"]+)"|(\S+))', re.I)
TRASH_NAMES = ("deleted items", "trash", "deleted messages", "deleted", "bin",
               "gelöschte elemente", "éléments supprimés", "elementos eliminados")


def parse_query(query: str) -> "list[tuple[str, str]]":
    """``[(field or "", text)]``: every word must match; "quoted text" is one
    phrase; ``from:`` / ``subject:`` / ``to:`` / ``body:`` narrow a term."""
    out = []
    for field, phrase, word in _TERM.findall(str(query or "")):
        text = re.sub(r"[\r\n\x00]+", " ", phrase or word).strip().strip('"')
        if text:
            out.append((field.lower(), text))
    if len(out) > TERMS_MAX:
        raise ValueError(f"too many search words (max {TERMS_MAX}); quote a phrase instead")
    return out


def _uids(typ, data) -> "set[int]":
    if str(typ).upper() != "OK":
        raise RuntimeError(f"IMAP search failed: {data!r}"[:200])
    return {int(x) for x in (data[0].split() if data and data[0] else []) if x.isdigit()}


def _search_one(srv, key: str, text: str) -> "set[int]":
    if text.isascii():
        quoted = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
        return _uids(*srv.uid("SEARCH", key, quoted))
    srv.literal = text.encode("utf-8")       # sent after the command, as RFC 3501 wants
    return _uids(*srv.uid("SEARCH", "CHARSET", "UTF-8", key))


def search_uids(srv, query: str, *, unseen: bool = False, keys=_ALL_KEYS) -> "list[int]":
    """UIDs in the selected folder matching ``query``, newest first."""
    found = _uids(*srv.uid("SEARCH", "UNSEEN" if unseen else "ALL"))
    for field, text in parse_query(query):
        hits: set[int] = set()
        error, answered = None, False
        for key in _FIELD_KEYS.get(field, keys):
            try:
                hits |= _search_one(srv, key, text)
                answered = True
            except (srv.abort if hasattr(srv, "abort") else ()):
                raise
            except Exception as exc:  # noqa: BLE001 — a server may refuse one key
                error = exc
        if not answered:
            raise RuntimeError(str(error))
        found &= hits
        if not found:
            break
    return sorted(found, reverse=True)


def _sort():
    from aiforge_core.actions import mail_sort
    return mail_sort


def open_folder(srv, folder: str, *, readonly: bool = True) -> str:
    """Select ``folder`` (any case; "trash" / "deleted" = the trash folder)."""
    ms = _sort()
    name = str(folder or "").strip() or "INBOX"
    typ, data = srv.select(ms._q(name), readonly=readonly)
    if ms._ok(typ):
        return name
    folders = ms.list_folders(srv)
    low = name.lower()
    match = next((n for _f, _d, n in folders if n.lower() == low), None) \
        or (trash_folder(folders) if low in (*TRASH_NAMES, "deleted item") else None)
    if match and ms._ok(srv.select(ms._q(match), readonly=readonly)[0]):
        return match
    names = ", ".join(n for _f, _d, n in folders[:40])
    raise RuntimeError(f"no folder {name!r}" + (f" — folders: {names}" if names else f": {data!r}"))


def trash_folder(folders) -> "str | None":
    """The mailbox's own trash: the server's \\Trash flag, else a usual name
    at the top level (or right under INBOX)."""
    flagged = [n for f, _d, n in folders if "\\trash" in f.split()]
    if flagged:
        return flagged[0]
    for want in TRASH_NAMES:
        for _f, d, n in folders:
            low = n.lower()
            if low == want or (d and low == f"inbox{d}{want}"):
                return n
    return None


def sent_from(srv) -> str:
    """The address most of the newest sent mail is from, "" when unknown."""
    from collections import Counter
    from email.utils import parseaddr

    from aiforge_core.actions.sources.email import SENT_NAMES
    ms = _sort()
    folders = ms.list_folders(srv)
    names = {n.lower() for n in SENT_NAMES}
    sent = next((n for f, _d, n in folders if "\\sent" in f.split()), None) \
        or next((n for _f, _d, n in folders if n.lower() in names), None)
    if not sent or not ms._ok(srv.select(ms._q(sent), readonly=True)[0]):
        return ""
    uids = _uids(*srv.uid("SEARCH", "ALL"))
    rows = _headers(srv, sorted(uids, reverse=True)[:20]).values()
    seen = Counter(a for a in (parseaddr(r["from"])[1].lower() for r in rows) if "@" in a)
    return seen.most_common(1)[0][0] if seen else ""


def _headers(srv, uids: "list[int]") -> "dict[int, dict]":
    import email

    from .email_tool import _decode_header
    ms = _sort()
    out: dict[int, dict] = {}
    for i in range(0, len(uids), 100):
        typ, data = srv.uid("FETCH", ms._uidset(uids[i:i + 100]),
                            f"(UID BODY.PEEK[HEADER]<0.{ms.HEADER_BYTES}>)")
        if not ms._ok(typ):
            raise RuntimeError("could not read the message headers")
        for uid, (raw, _flags) in ms._parse_fetch(data).items():
            m = email.message_from_bytes(raw)
            out[uid] = {"uid": uid, "subject": _decode_header(m.get("Subject", "")),
                        "from": _decode_header(m.get("From", "")), "date": m.get("Date", ""),
                        "message_id": str(m.get("Message-ID") or "").strip()}
    return out


def _really_matches(row: dict, terms) -> bool:
    """The words are in the subject / sender as text. Servers may match loosely
    (stems, word parts), which is fine to read and not to delete by."""
    subj, frm = row["subject"].casefold(), row["from"].casefold()
    for field, text in terms:
        t = text.casefold()
        where = {"subject": (subj,), "from": (frm,)}.get(field, (subj, frm))
        if field not in ("to", "body") and not any(t in w for w in where):
            return False
    return True


def _want_uids(raw) -> "list[int]":
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[\s,]+", str(raw or ""))
    out = []
    for x in items:
        if str(x).strip():
            if not str(x).strip().isdigit():
                raise ValueError(f"not an email uid: {x!r}")
            out.append(int(x))
    return sorted(set(out), reverse=True)


def _limit(args: dict) -> int:
    try:
        return min(TRASH_MAX, max(1, int(args.get("limit") or TRASH_DEFAULT)))
    except (TypeError, ValueError):
        return TRASH_DEFAULT


def _find(srv, args: dict) -> "tuple[list[dict], int]":
    """(rows to move newest first, how many matched) in the selected folder."""
    uids, query = _want_uids(args.get("uids")), str(args.get("query") or "")
    if uids:
        rows = _headers(srv, uids)
        found = [rows[u] for u in uids if u in rows]
    else:
        from .email_tool import _truthy
        terms = parse_query(query)
        if not terms or any(len(t) < 2 for _f, t in terms):
            raise ValueError("give the keyword to look for (2+ letters), or uids from email_read")
        in_body = _truthy(args.get("in_body"))
        hits = search_uids(srv, query, keys=_ALL_KEYS if in_body else _HEAD_KEYS)
        rows = _headers(srv, hits)
        found = [rows[u] for u in hits if u in rows and (in_body or _really_matches(rows[u], terms))]
    return found[:_limit(args)], len(found)


def _brief(rows) -> "list[dict]":
    return [{k: r[k] for k in ("uid", "subject", "from", "date")} for r in rows]


def trash_preview(args: dict, client=None) -> dict:
    """What :func:`email_trash` would move. Read-only."""
    ms = _sort()
    client = ms._client(client)
    ms._gate(client, write=False)
    srv = client.open()
    try:
        folder = open_folder(srv, args.get("folder"))
        rows, total = _find(srv, args)
        return {"ok": True, "folder": folder, "to_folder": trash_folder(ms.list_folders(srv)),
                "matched": total, "would_move": len(rows), "messages": _brief(rows)}
    finally:
        ms._close(srv)


def _move(srv, args: dict, run: dict) -> dict:
    ms = _sort()
    mode = run["mode"] = ms.mode_for(ms.capabilities(srv))
    if mode == "copy-only":
        return {"ok": False, "error": "server_cannot_move",
                "hint": "this mail server has neither MOVE nor UIDPLUS; nothing was changed"}
    folders = ms.list_folders(srv)
    dest = trash_folder(folders)
    if not dest:
        return {"ok": False, "error": "no_trash_folder",
                "hint": "no trash / Deleted Items folder found; folders: "
                        + ", ".join(n for _f, _d, n in folders[:40])}
    folder = open_folder(srv, args.get("folder"), readonly=False)
    if folder.lower() == dest.lower():
        return {"ok": False, "error": "already_in_trash",
                "hint": "nothing is deleted for good by this tool"}
    run["folders"] = [folder]
    rows, total = _find(srv, args)
    for i in range(0, len(rows), ms.BATCH):
        chunk = rows[i:i + ms.BATCH]
        try:
            mapping = ms.transfer(srv, [r["uid"] for r in chunk], dest, mode)
        except Exception as exc:  # noqa: BLE001 — what moved before is still logged
            run["errors"].append(str(exc)[:300])
            break
        run["moves"] += [{"from_folder": folder, "to_folder": dest, "target": "trash",
                          "message_id": r["message_id"], "subject": r["subject"],
                          "uid": r["uid"], "new_uid": mapping.get(r["uid"])} for r in chunk]
    n = len(run["moves"])
    out = {"ok": not run["errors"], "moved": n, "matched": total, "from_folder": folder,
           "to_folder": dest, "messages": _brief(rows[:n])[:50]}
    if run["errors"]:
        out["error"] = "; ".join(run["errors"])
    if total > n and not run["errors"]:
        out["note"] = f"{total - n} more match: call again, or raise limit (max {TRASH_MAX})"
    if n:
        out["undo"] = run["run_id"]
    return out


def email_trash(args: dict, _cwd: "str | None" = None, client=None) -> dict:
    """Move emails to the trash / Deleted Items folder. ``query`` (matched on
    subject + sender; ``in_body`` also searches the text) or ``uids`` from
    email_read; ``folder`` (default INBOX), ``limit`` (default 50, max 500).
    ``undo`` = the id an earlier call returned: moves those back."""
    ms = _sort()
    try:
        client = ms._client(client)
        # Not inside egress.mailbox_write: a run nobody watches must not
        # delete mail, so the normal attended rule decides.
        ms._gate(client, write=True)
        if args.get("undo"):
            return ms.undo(str(args["undo"]), confirm=True, client=client)
        if not ms._LOCK.acquire(blocking=False):
            return {"ok": False, "error": "busy", "hint": "mail is being sorted; try again shortly"}
        try:
            run = {"run_id": "tr-" + uuid.uuid4().hex[:12], "at": time.time(),
                   "reason": "trash", "moves": [], "errors": [], "undone": False, "folders": []}
            srv = client.open()
            try:
                return _move(srv, args, run)
            finally:
                if run["moves"]:
                    run["moved"] = {"trash": len(run["moves"])}
                    ms._record(run)
                # logout only: CLOSE would expunge whatever ELSE is flagged \Deleted
                with contextlib.suppress(Exception):
                    srv.logout()
        finally:
            ms._LOCK.release()
    except ms.SortError as exc:
        return exc.as_dict()
    except Exception as exc:  # noqa: BLE001 — never raise into the agent loop
        return {"ok": False, "error": str(exc)}


__all__ = ["email_trash", "open_folder", "parse_query", "search_uids", "trash_folder",
           "trash_preview"]
