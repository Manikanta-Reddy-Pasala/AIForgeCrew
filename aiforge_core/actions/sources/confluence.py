"""Confluence source for the Actions inbox.

Reads through the Confluence integration the agent tools use
(:mod:`aiforge_core.runtime.tools.confluence` — same base URL, token, TLS and
egress policy; Server/DC and Cloud), via its raw activity reads
(``confluence.activity``).

Per scan (time windows are RELATIVE CQL ``now("-Nm")`` — an absolute CQL date
is read in the token user's own time zone, which we cannot know):

* pages modified in the window — watched spaces, or (``only_involving_me``)
  watched spaces OR pages I created / contributed to / watch / am mentioned on:
  - ``new_page``     created in the window, by someone else
  - ``updated_page`` edited in the window by someone else (version > 1, not
    just created): version from → to (from = version seen at the last scan,
    else to - 1), editor, edit note, diff link, and a section-level change
    list computed from the two versions' storage bodies (capped)
* comments created in the window (mentions of me / mine first, then the
  watched spaces, capped) → their pages' full comment lists (footer + inline,
  replies) are read once per page and rebuilt into threads:
  - ``mention``      a comment mentioning me (``<ri:user ri:account-id|userkey>``
    or ``@Name``) up to ``retention_days`` old — re-emitted whenever the page
    gets a new comment, so my answer drops ``needs_reply`` on the next scan
  - ``page_comment`` a new comment by someone else on a page I created /
    contributed to, or a reply to my comment
  ``needs_reply`` = :func:`unanswered.needs_reply` over the thread from that
  comment on.

Bounded: CQL pages × ``_PAGE``, ``MAX_DIFFS`` version diffs, ``MAX_THREAD_PAGES``
comment reads, body / line caps. Every field read tolerates absence; one
broken page or comment is skipped, not fatal.
"""
from __future__ import annotations

import difflib
import html
import logging
import math
import re
import time

from aiforge_core.actions.model import ActionItem, item_id, person
from aiforge_core.actions.sources import Source, register
from aiforge_core.actions.unanswered import Me, needs_reply

log = logging.getLogger("aiforge.actions.confluence")

PAGE_EXPAND = "space,version,history,ancestors"
COMMENT_SEARCH_EXPAND = "container,container.space,container.history,space,version,history"
MAX_DIFFS = 10            # version-pair diffs per scan (2 body reads each)
MAX_THREAD_PAGES = 25     # pages whose comments are read per scan
MAX_CHANGES = 15
MAX_DIFF_LINES = 12
_MAX_LINES = 4000         # lines per body compared
_VERSIONS_CAP = 2000
_SNIPPET = 280
_THREAD_TEXT = 1000
_ID_CHUNK = 50


# ── small readers ────────────────────────────────────────────────────────
def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _ts(raw) -> "float | None":
    from aiforge_core.triggers.model import parse_ts
    dt = parse_ts(raw) if isinstance(raw, str) and raw else None
    return dt.timestamp() if dt else None


def _q(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _name(u) -> str:
    u = _d(u)
    return str(u.get("displayName") or u.get("publicName") or u.get("username")
               or u.get("email") or "")


def _uids(u) -> list[str]:
    u = _d(u)
    return [str(u[k]) for k in ("accountId", "userKey", "username", "email",
                                "displayName") if u.get(k)]


def _who(u) -> dict:
    """An author value :mod:`unanswered` understands (userKey / username are
    not among the keys it reads from a raw dict)."""
    return {"ids": _uids(u), "names": [_name(u)] if _name(u) else []}


def _is_bot(u) -> bool:
    u = _d(u)
    if str(u.get("accountType") or "").lower() == "app" or \
            str(u.get("type") or "").lower() == "app":
        return True
    n = _name(u).lower()
    return n == "bot" or n.endswith(" bot") or n.endswith("[bot]") or n in (
        "automation for confluence", "confluence automation", "automation")


# ── storage XHTML → text ─────────────────────────────────────────────────
_MENTION_RE = re.compile(
    r'<ri:user\b[^>]*?\bri:(?:account-id|userkey|username)\s*=\s*"([^"]+)"[^>]*/?>',
    re.I)
_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)
_BLOCK_END = re.compile(r"</(?:p|li|div|h[1-6]|blockquote|pre|tr|ac:task|table)>|<br\s*/?>", re.I)
_CELL = re.compile(r"</t[dh]>\s*", re.I)
_TAG = re.compile(r"<[^>]+>")
_HEADING = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1>", re.I | re.S)
_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.I | re.S)
_CELLS = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.I | re.S)


def mention_ids(storage: str) -> list[str]:
    return _MENTION_RE.findall(storage or "")


def _plain(storage: str, me: "Me | None" = None) -> str:
    """Storage XHTML as plain text, one line per block."""
    s = storage or ""

    def ment(m):
        if me is not None and m.group(1).strip().lower() in me.handles:
            return "@" + (me.display or "you")
        return "@user"
    s = _MENTION_RE.sub(ment, s)
    s = _CDATA_RE.sub(lambda m: m.group(1), s)
    s = _CELL.sub(" | ", s)
    s = _BLOCK_END.sub("\n", s)
    s = html.unescape(_TAG.sub("", s))
    lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip(" |") for ln in s.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _oneline(storage: str, me: "Me | None" = None) -> str:
    return re.sub(r"\s+", " ", _plain(storage, me)).strip()


def _tokens(storage: str) -> list[tuple[str, str]]:
    """``[(kind, text)]`` with kind ``h`` (heading), ``row`` (table row),
    ``line`` — the unit the change list compares."""
    s = _CDATA_RE.sub(lambda m: m.group(1), storage or "")
    s = _HEADING.sub(lambda m: "\n\x01" + _oneline(m.group(2)) + "\n", s)

    def row(m):
        cells = [_oneline(c) for c in _CELLS.findall(m.group(1))]
        return "\n\x02| " + " | ".join(cells) + " |\n"
    s = _ROW.sub(row, s)
    out: list[tuple[str, str]] = []
    for ln in _plain(s.replace("\n", "<br/>")).split("\n"):
        if ln.startswith("\x01"):
            out.append(("h", ln[1:].strip()))
        elif ln.startswith("\x02"):
            out.append(("row", ln[1:].strip().rstrip(" |") + " |"))
        else:
            out.append(("line", ln))
        if len(out) >= _MAX_LINES:
            break
    return out


def _sections(tokens) -> list[tuple[tuple, str, list]]:
    """``[(key, name, [(kind, text)…])]`` split at headings; duplicate heading
    names get an occurrence index in the key."""
    secs: list = []
    seen: dict = {}
    name, body = "", []
    for kind, text in tokens:
        if kind == "h":
            secs.append((name, body))
            name, body = text, []
        else:
            body.append((kind, text))
    secs.append((name, body))
    out = []
    for n, b in secs:
        if not n and not b:
            continue
        k = seen.get(n, 0)
        seen[n] = k + 1
        out.append(((n, k), n, b))
    return out


def _cut(s: str, n: int = 100) -> str:
    s = str(s or "")
    return s if len(s) <= n else s[:n - 1] + "…"


def diff_storage(old: str, new: str) -> dict:
    """Section-level change list between two storage bodies.

    ``{"changes": [["add"|"edit"|"del", text]…], "stats": {...},
    "difflines": [["a"|"d", text]…]}`` — capped (``MAX_CHANGES``,
    ``MAX_DIFF_LINES``)."""
    ot, nt = _tokens(old), _tokens(new)
    osec, nsec = _sections(ot), _sections(nt)
    omap = {k: b for k, _, b in osec}
    nmap = {k: b for k, _, b in nsec}
    changes: list[list[str]] = []
    st = {"sections_added": 0, "sections_removed": 0, "sections_edited": 0,
          "tables_changed": 0, "lines_added": 0, "lines_removed": 0}

    def label(n):
        return f'"{_cut(n, 80)}"' if n else "top of page"

    for k, n, b in nsec:
        if k not in omap:
            st["sections_added"] += 1
            first = next((t for _, t in b), "")
            changes.append(["add", f'Section {label(n)}' + (f" ({_cut(first, 80)})" if first else "")])
            continue
        ob = omap[k]
        if ob == b:
            continue
        st["sections_edited"] += 1
        sm = difflib.SequenceMatcher(None, [t for _, t in ob], [t for _, t in b], autojunk=False)
        add, rem, add_rows, rem_rows = [], [], [], []
        for op, i1, i2, j1, j2 in sm.get_opcodes():
            if op in ("replace", "delete"):
                for kind, t in ob[i1:i2]:
                    (rem_rows if kind == "row" else rem).append(t)
            if op in ("replace", "insert"):
                for kind, t in b[j1:j2]:
                    (add_rows if kind == "row" else add).append(t)
        if add_rows or rem_rows:
            st["tables_changed"] += 1
            if len(add_rows) == 1 and len(rem_rows) == 1:
                changes.append(["edit", f"Table in {label(n)}: "
                                        f"{_cut(rem_rows[0], 70)} → {_cut(add_rows[0], 70)}"])
            else:
                parts = []
                if add_rows:
                    parts.append(f"{len(add_rows)} rows added")
                if rem_rows:
                    parts.append(f"{len(rem_rows)} rows removed")
                changes.append(["edit", f"Table in {label(n)}: " + ", ".join(parts)])
        if add and rem:
            changes.append(["edit", f"Section {label(n)}: {max(len(add), len(rem))} lines edited"
                                    + (f' ("{_cut(add[0], 70)}")' if len(add) == 1 else "")])
        elif rem:
            changes.append(["del", f'"{_cut(rem[0])}" in {label(n)}'
                                   + (f" (+{len(rem) - 1} more lines)" if len(rem) > 1 else "")])
        elif add:
            changes.append(["add", f'"{_cut(add[0])}" in {label(n)}'
                                   + (f" (+{len(add) - 1} more lines)" if len(add) > 1 else "")])
    for k, n, _b in osec:
        if k not in nmap:
            st["sections_removed"] += 1
            changes.append(["del", f"Section {label(n)}"])

    def flat(toks):
        return [("## " + t) if kind == "h" else t for kind, t in toks]
    fo, fn = flat(ot), flat(nt)
    difflines: list[list[str]] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, fo, fn, autojunk=False).get_opcodes():
        if op in ("replace", "delete"):
            st["lines_removed"] += i2 - i1
            difflines.extend(["d", _cut(t, 160)] for t in fo[i1:i2])
        if op in ("replace", "insert"):
            st["lines_added"] += j2 - j1
            difflines.extend(["a", _cut(t, 160)] for t in fn[j1:j2])
    return {"changes": changes[:MAX_CHANGES], "stats": st,
            "difflines": difflines[:MAX_DIFF_LINES],
            "changes_truncated": len(changes) > MAX_CHANGES}


def diff_summary(st: dict) -> str:
    """``+3 sections, +12 / -4 lines`` — the line under an updated page."""
    parts = []
    if st.get("sections_added"):
        parts.append(f"+{st['sections_added']} section" + ("s" if st["sections_added"] > 1 else ""))
    if st.get("sections_removed"):
        parts.append(f"-{st['sections_removed']} section" + ("s" if st["sections_removed"] > 1 else ""))
    if st.get("tables_changed"):
        parts.append(f"{st['tables_changed']} table" + ("s" if st["tables_changed"] > 1 else "")
                     + " changed")
    la, lr = st.get("lines_added", 0), st.get("lines_removed", 0)
    if la or lr:
        parts.append(f"+{la} / -{lr} lines")
    return ", ".join(parts)


# ── client ───────────────────────────────────────────────────────────────
class ConfluenceClient:
    """Thin reader over the Confluence integration. Raises on failure (the
    scanner records it); tests swap in a fake with the same methods."""

    def __init__(self):
        from aiforge_core.runtime.tools import confluence
        self._cf = confluence

    def configured(self) -> bool:
        try:
            return bool(self._cf._configured())
        except Exception:  # noqa: BLE001
            return False

    def cloud(self) -> bool:
        return self._cf.activity.is_cloud()

    def wiki_base(self) -> str:
        return self._cf.activity.wiki_base()

    @staticmethod
    def _ok(r: dict, what: str) -> dict:
        if not r.get("ok"):
            raise RuntimeError(str(r.get("error") or f"confluence {what} failed"))
        return r

    def current_user(self) -> dict:
        r = self._ok(self._cf.activity.current_user(), "user/current")
        return r.get("data") if isinstance(r.get("data"), dict) else {}

    def conf_user(self) -> str:
        """The ``User`` field of the Confluence integration, if any."""
        try:
            return str(self._cf._conf().get("user") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def search(self, cql: str, expand: str = "") -> list[dict]:
        return self._ok(self._cf.activity.cql(cql, expand=expand), "search")["results"]

    def page_body(self, pid: str, version: int) -> str:
        return self._ok(self._cf.activity.page_storage(pid, version), "page read")["body"]

    def comments(self, pid: str) -> list[dict]:
        return self._ok(self._cf.activity.page_comments(pid), "comments")["comments"]


def build_diff_url(wiki: str, pid: str, a: int, b: int) -> str:
    """Confluence's own version compare page (Server/DC; on Cloud it lives
    under ``/wiki`` and still resolves)."""
    return (f"{wiki.rstrip('/')}/pages/diffpagesbyversion.action?pageId={pid}"
            f"&selectedPageVersions={a}&selectedPageVersions={b}")


# ── source ───────────────────────────────────────────────────────────────
@register
class ConfluenceActionsSource(Source):
    name = "confluence"
    label = "Confluence"
    default_settings = {"enabled": True, "spaces": []}

    def __init__(self, cfg=None, common=None, client=None):
        super().__init__(cfg, common)
        self._client = client

    @property
    def client(self):
        if self._client is None:
            self._client = ConfluenceClient()
        return self._client

    def configured(self) -> bool:
        try:
            return bool(self.client.configured())
        except Exception:  # noqa: BLE001
            return False

    def scope(self) -> str:
        sp = [s for s in self.cfg.get("spaces") or [] if str(s).strip()]
        return ", ".join(sp) if sp else "all visible spaces"

    def identity(self) -> dict:
        d = self.client.current_user()
        if str(d.get("type") or "").lower() == "anonymous":
            # The connection test lists spaces, which an anonymous visitor may
            # also do — so "Connected" can be green while the token is ignored.
            raise RuntimeError(
                "Confluence answered as an anonymous visitor: the token was not "
                "accepted (check the token, and leave User empty for a "
                "Personal Access Token)")
        ids = _uids(d)
        names = [str(d[k]) for k in ("displayName", "publicName", "username") if d.get(k)]
        return {"ok": bool(ids), "ids": ids, "names": list(dict.fromkeys(names)),
                "emails": [str(d["email"])] if d.get("email") else [],
                "display": _name(d),
                "account_id": str(d.get("accountId") or d.get("userKey")
                                  or d.get("username") or "")}

    def fallback_identity(self) -> dict:
        """The integration's own ``User`` field when the lookup fails."""
        u = self.client.conf_user() if hasattr(self.client, "conf_user") else ""
        if not u:
            return {}
        return {"ids": [u], "names": [] if "@" in u else [u],
                "emails": [u] if "@" in u else [], "display": u,
                "account_id": u}

    # ── CQL ──────────────────────────────────────────────────────────────
    def _spaces(self) -> list[str]:
        return [str(s).strip() for s in self.cfg.get("spaces") or [] if str(s).strip()]

    def _space_clause(self) -> str:
        sp = self._spaces()
        return ("space in (" + ", ".join(_q(s) for s in sp) + ")") if sp else ""

    @staticmethod
    def _mins(since: float, now: float) -> int:
        return max(1, math.ceil((now - since) / 60))

    def page_cql(self, since: float, now: float) -> str:
        parts = ["type = page", f'lastmodified >= now("-{self._mins(since, now)}m")']
        sp = self._space_clause()
        if self.common.get("only_involving_me", True):
            inv = ("creator = currentUser() OR contributor = currentUser() OR "
                   "watcher = currentUser() OR mention = currentUser()")
            parts.append(f"({sp} OR {inv})" if sp else f"({inv})")
        elif sp:
            parts.append(sp)
        return " AND ".join(parts) + " ORDER BY lastmodified DESC"

    def comment_cqls(self, since: float, now: float) -> list[str]:
        win = f'type = comment AND created >= now("-{self._mins(since, now)}m")'
        out = [f"{win} AND (mention = currentUser() OR creator = currentUser())"
               " ORDER BY created DESC"]
        # Comments on MY pages can be in any space (CQL cannot filter on the
        # page's creator), so with only_involving_me the second, capped query
        # is unscoped and relevance is decided per page afterwards.
        sp = "" if self.common.get("only_involving_me", True) else self._space_clause()
        out.append(f"{win} AND {sp} ORDER BY created DESC" if sp
                   else f"{win} ORDER BY created DESC")
        return out

    # ── scan ─────────────────────────────────────────────────────────────
    def scan(self, since: float, cursor) -> "tuple[list[ActionItem], dict]":
        now = time.time()
        cur = dict(cursor) if isinstance(cursor, dict) else {}
        versions = dict(cur.get("versions") or {}) if isinstance(cur.get("versions"), dict) else {}
        me = Me(self.me)
        wiki = self.client.wiki_base().rstrip("/")
        items: list[ActionItem] = []
        budget = {"diffs": MAX_DIFFS}

        for raw in self.client.search(self.page_cql(since, now), PAGE_EXPAND):
            try:
                it = self._page_item(raw, me, since, wiki, versions, budget)
                if it:
                    items.append(it)
            except Exception as exc:  # noqa: BLE001 — one odd page never kills a scan
                log.warning("actions/confluence: skipped page %s: %s", _d(raw).get("id"), exc)

        items.extend(self._comment_items(me, since, now, wiki))

        if len(versions) > _VERSIONS_CAP:
            versions = dict(list(versions.items())[-_VERSIONS_CAP:])
        return items, {"t": now, "versions": versions}

    # ── pages ────────────────────────────────────────────────────────────
    @staticmethod
    def _page_url(wiki: str, p: dict) -> str:
        webui = str(_d(p.get("_links")).get("webui") or "")
        if webui.startswith("http"):
            return webui
        if webui:
            return wiki + webui
        return f"{wiki}/pages/viewpage.action?pageId={p.get('id')}"

    def _page_item(self, p: dict, me: Me, since: float, wiki: str,
                   versions: dict, budget: dict) -> "ActionItem | None":
        pid = str(_d(p).get("id") or "")
        if not pid or str(p.get("type") or "page") not in ("page", "blogpost"):
            return None
        title = str(p.get("title") or pid)
        hist, ver = _d(p.get("history")), _d(p.get("version"))
        space = _d(p.get("space"))
        skey = str(space.get("key") or "")
        creator = hist.get("createdBy") or {}
        created = _ts(hist.get("createdDate"))
        to = ver.get("number")
        to = int(to) if isinstance(to, (int, float)) or str(to).isdigit() else None
        edited_at = _ts(ver.get("when")) or _ts(_d(hist.get("lastUpdated")).get("when"))
        editor = ver.get("by") or _d(hist.get("lastUpdated")).get("by") or {}
        anc = [a for a in (p.get("ancestors") or []) if isinstance(a, dict)]
        parent = str(anc[-1].get("title") or "") if anc else ""
        mine = bool(creator) and me.is_me(_who(creator))
        in_space = skey in set(self._spaces())
        relation = ("you are the author" if mine else
                    "watched space" if in_space else "involves you")
        detail = {"page_id": pid, "space": skey, "space_name": str(space.get("name") or ""),
                  "where": " · ".join(x for x in (skey, parent or str(space.get("name") or "")) if x),
                  "relation": relation, "version": to}
        url = self._page_url(wiki, p)
        skip_bots = bool(self.common.get("skip_bots", True))

        if to is not None:
            prev = versions.pop(pid, None)
        else:
            prev = None

        if created is not None and created >= since:
            if to is not None:
                versions[pid] = [to, to]
            if mine or (skip_bots and _is_bot(creator)):
                return None
            return ActionItem(
                id=item_id("confluence", pid, "new_page"), source="confluence",
                kind="new_page", section="New pages", title=title, url=url,
                author=person(_name(creator)), container=skey, occurred_at=created,
                snippet=" · ".join(x for x in (str(space.get("name") or skey), parent) if x),
                detail={**detail, "created": created})

        if to is None or to <= 1 or edited_at is None or edited_at < since:
            if to is not None and prev is not None:
                versions[pid] = prev
            return None
        # version_from: what the last scan saw; a re-read of the same edit
        # (overlap window) keeps the pair it reported then.
        frm = to - 1
        if isinstance(prev, list) and len(prev) == 2 and all(isinstance(x, int) for x in prev):
            if prev[1] == to:
                frm = prev[0]
            elif prev[1] < to:
                frm = prev[1]
        frm = max(1, min(frm, to - 1))
        versions[pid] = [frm, to]
        if me.is_me(_who(editor)) or (skip_bots and _is_bot(editor)):
            return None
        msg = str(ver.get("message") or "").strip()
        detail.update({"version_from": frm, "version_to": to,
                       "diff_url": build_diff_url(wiki, pid, frm, to),
                       "editor": _name(editor), "edit_message": msg,
                       "changes": [], "stats": {}, "difflines": []})
        summary = ""
        if budget["diffs"] > 0:
            budget["diffs"] -= 1
            try:
                d = diff_storage(self.client.page_body(pid, frm),
                                 self.client.page_body(pid, to))
                detail.update({"changes": d["changes"], "stats": d["stats"],
                               "difflines": d["difflines"]})
                if d["changes_truncated"]:
                    detail["changes_truncated"] = True
                summary = diff_summary(d["stats"])
            except Exception as exc:  # noqa: BLE001 — the item stands without its diff
                log.info("actions/confluence: diff %s v%s→v%s failed: %s", pid, frm, to, exc)
                detail["diff_error"] = str(exc)[:200]
        n = to - frm
        note = f'Edit note: "{msg}".' if msg else ""
        detail["thread"] = [{"who": _name(editor), "at": edited_at, "mine": False,
                             "target": True,
                             "text": ("Edited the page" + (f" ({n} versions)" if n > 1 else "")
                                      + "." + (" " + note if note else ""))}]
        snippet = " · ".join(x for x in (f"v{frm} → v{to}", summary, note) if x)
        return ActionItem(
            id=item_id("confluence", pid, "updated_page"), source="confluence",
            kind="updated_page", section="Updated pages", title=title, url=url,
            author=person(_name(editor)), container=skey, occurred_at=edited_at,
            snippet=_cut(snippet, _SNIPPET), detail=detail)

    # ── comments ─────────────────────────────────────────────────────────
    def _comment_items(self, me: Me, since: float, now: float, wiki: str) -> list[ActionItem]:
        pages: dict[str, dict] = {}
        direct: set[str] = set()          # from the mention / mine query
        first_err = None
        for i, q in enumerate(self.comment_cqls(since, now)):
            try:
                rows = self.client.search(q, COMMENT_SEARCH_EXPAND)
            except Exception as exc:  # noqa: BLE001
                if i == 0:
                    first_err = exc
                log.info("actions/confluence: comment search failed: %s", exc)
                continue
            for c in rows:
                cont = _d(_d(c).get("container"))
                pid = str(cont.get("id") or "")
                if not pid or pid in pages:
                    continue
                if str(cont.get("type") or "page") not in ("page", "blogpost"):
                    continue
                pages[pid] = {**cont, "space": cont.get("space") or c.get("space")}
                if i == 0:
                    direct.add(pid)
        if first_err is not None and not pages:
            raise first_err
        if not pages:
            return []
        cand = list(pages)[:MAX_THREAD_PAGES * 8]
        mine = self._my_pages(cand, pages, me)
        only_me = self.common.get("only_involving_me", True)
        ids = [p for p in cand if p in direct]
        ids += [p for p in cand if p in mine and p not in direct]
        if not only_me:
            ids += [p for p in cand if p not in mine and p not in direct]
        ids = ids[:MAX_THREAD_PAGES]
        out: list[ActionItem] = []
        for pid in ids:
            try:
                out.extend(self._page_comment_items(pages[pid], pid in mine, me,
                                                    since, now, wiki))
            except Exception as exc:  # noqa: BLE001
                log.warning("actions/confluence: skipped comments of %s: %s", pid, exc)
        return out

    def _my_pages(self, ids: list[str], pages: dict, me: Me) -> set[str]:
        mine = {pid for pid in ids
                if me.is_me(_who(_d(_d(pages[pid]).get("history")).get("createdBy")))}
        rest = [pid for pid in ids if pid not in mine]
        for i in range(0, len(rest), _ID_CHUNK):
            chunk = rest[i:i + _ID_CHUNK]
            q = ("id in (" + ", ".join(chunk) + ") AND "
                 "(creator = currentUser() OR contributor = currentUser())")
            try:
                mine |= {str(_d(r).get("id")) for r in self.client.search(q, "")}
            except Exception as exc:  # noqa: BLE001 — creator check above still holds
                log.info("actions/confluence: contributor check failed: %s", exc)
        return mine

    def _page_comment_items(self, page: dict, mine_page: bool, me: Me,
                            since: float, now: float, wiki: str) -> list[ActionItem]:
        pid = str(page.get("id"))
        title = str(page.get("title") or pid)
        skey = str(_d(page.get("space")).get("key") or "")
        purl = self._page_url(wiki, page)
        raw = [c for c in self.client.comments(pid) if isinstance(c, dict) and c.get("id")]
        msgs: dict[str, dict] = {}
        for c in raw:
            try:
                m = self._msg(c, me)
            except Exception as exc:  # noqa: BLE001
                log.info("actions/confluence: bad comment %s: %s", c.get("id"), exc)
                continue
            if m["at"] is not None:
                msgs[m["id"]] = m
        # Threads: root comment + replies, oldest first.
        for m in msgs.values():
            if m["root"] not in msgs:
                m["root"] = m["parent"] if m["parent"] in msgs else m["id"]
            par = msgs.get(m["parent"]) if m["parent"] else None
            m["reply_to"] = par["author"] if par else None
        threads: dict[str, list] = {}
        for m in sorted(msgs.values(), key=lambda x: x["at"]):
            threads.setdefault(m["root"], []).append(m)

        horizon = now - float(self.common.get("retention_days") or 30) * 86400
        only_me = self.common.get("only_involving_me", True)
        skip_bots = bool(self.common.get("skip_bots", True))
        out: list[ActionItem] = []
        for thread in threads.values():
            for i, m in enumerate(thread):
                at, who = m["at"], m["user"]
                if me.is_me(m["author"]) or (skip_bots and _is_bot(who)):
                    continue
                mentioned = bool(me.handles & {x.lower() for x in m["mentions"]}) \
                    or me.mentioned_in(m["plain"])
                reply_to_me = bool(m["reply_to"]) and me.is_me(m["reply_to"])
                waits, since_at = needs_reply(thread[i:], me)
                waits = waits and since_at == at
                if mentioned and at >= horizon:
                    kind = "mention"
                elif (at >= since and (mine_page or not only_me)) or \
                        (reply_to_me and at >= horizon):
                    kind = "page_comment"
                else:
                    continue
                cid = m["id"]
                relation = ("you are mentioned" if mentioned else
                            "reply to you" if reply_to_me else
                            "your page" if mine_page else "")
                detail = {"page_id": pid, "page_title": title, "space": skey,
                          "where": " · ".join(x for x in (skey, title) if x),
                          "relation": relation, "comment_id": cid,
                          "inline": m["location"] == "inline",
                          "thread": self._thread_view(thread, i, me)}
                if m["highlight"]:
                    detail["highlight"] = _cut(m["highlight"], 300)
                if mentioned:
                    detail["mentioned"] = True
                out.append(ActionItem(
                    id=item_id("confluence", f"{pid}#{cid}", kind), source="confluence",
                    kind=kind, section="Comments on your pages",
                    title=f'Comment on "{title}"', url=self._comment_url(purl, m),
                    author=person(_name(who)), container=skey, occurred_at=at,
                    needs_reply=waits, waiting_since=at if waits else None,
                    snippet=_cut(re.sub(r"\s+", " ", m["view"]), _SNIPPET),
                    detail=detail))
        return out

    @staticmethod
    def _msg(c: dict, me: Me) -> dict:
        hist, ver, ext = _d(c.get("history")), _d(c.get("version")), _d(c.get("extensions"))
        inl = _d(ext.get("inlineProperties"))
        user = hist.get("createdBy") or ver.get("by") or {}
        body = str(_d(_d(c.get("body")).get("storage")).get("value") or "")
        anc = [a for a in (c.get("ancestors") or []) if isinstance(a, dict)
               and str(a.get("type") or "comment") == "comment" and a.get("id")]
        cid = str(c.get("id"))
        return {"id": cid, "user": user, "author": _who(user),
                "at": _ts(hist.get("createdDate")) or _ts(ver.get("when")),
                "text": _plain(body), "plain": _plain(body),
                "view": _plain(body, me), "mentions": mention_ids(body),
                "parent": str(anc[-1]["id"]) if anc else None,
                "root": str(anc[0]["id"]) if anc else cid,
                "location": str(ext.get("location") or ("inline" if inl else "footer")),
                "highlight": str(inl.get("originalSelection") or ""),
                "webui": str(_d(c.get("_links")).get("webui") or "")}

    @staticmethod
    def _comment_url(purl: str, m: dict) -> str:
        if m["webui"].startswith("http"):
            return m["webui"]
        cid = m["id"]
        sep = "&" if "?" in purl else "?"
        return f"{purl}{sep}focusedCommentId={cid}#comment-{cid}"

    @staticmethod
    def _thread_view(thread: list[dict], i: int, me: Me) -> list[dict]:
        lo = max(0, i - 3)
        return [{"who": _name(m["user"]), "at": m["at"],
                 "text": _cut(m["view"], _THREAD_TEXT),
                 "mine": me.is_me(m["author"]), "target": (lo + n) == i}
                for n, m in enumerate(thread[lo:i + 5])]


__all__ = ["ConfluenceActionsSource", "ConfluenceClient", "diff_storage",
           "diff_summary", "build_diff_url", "mention_ids"]
