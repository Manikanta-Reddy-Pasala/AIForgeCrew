"""Confluence activity reads — who am I, CQL with expands, a page's storage at
a given version, a page's comments with author / date / parent / inline data.

Used by the Actions inbox (``aiforge_core.actions.sources.confluence``). The
agent tools keep their own trimmed output; these return the raw REST objects
in the soft-error envelope (``{"ok": False, "error": …}`` on failure, never
raise).

Server / Data Center vs Cloud: the configured base URL is used as-is (Server
``https://conf.internal``, Cloud ``https://acme.atlassian.net/wiki``). A Cloud
base given WITHOUT the ``/wiki`` context path gets it added, so both
``/rest/api/user/current`` (Server) and ``/wiki/rest/api/user/current``
(Cloud) resolve.
"""
from __future__ import annotations

import sys
import urllib.parse

_MAX_PAGES = 5
_PAGE = 50
_BODY_CHARS = 120_000
COMMENT_EXPAND = ("body.storage,version,history,extensions.inlineProperties,"
                  "extensions.resolution,ancestors,container")


def _pkg():
    # Late lookup so tests that monkeypatch the package (``confluence._request``,
    # ``confluence._base``) are honoured here too.
    return sys.modules[__package__]


def _request(method, path, **kw):
    return _pkg()._request(method, path, **kw)


def is_cloud(base: "str | None" = None) -> bool:
    b = (base if base is not None else _pkg()._base()) or ""
    host = urllib.parse.urlsplit(b).hostname or ""
    return host.endswith(".atlassian.net") or host.endswith(".jira.com") \
        or b.rstrip("/").endswith("/wiki")


def api_prefix(base: "str | None" = None) -> str:
    """``""`` on Server/DC and on a Cloud base that already ends in ``/wiki``;
    ``"/wiki"`` on a bare Cloud site URL."""
    b = ((base if base is not None else _pkg()._base()) or "").rstrip("/")
    if is_cloud(b) and not b.endswith("/wiki"):
        return "/wiki"
    return ""


def wiki_base(base: "str | None" = None) -> str:
    """Absolute root that page ``_links.webui`` paths are relative to."""
    b = ((base if base is not None else _pkg()._base()) or "").rstrip("/")
    return b + api_prefix(b)


def _get(path: str, params=None) -> dict:
    return _request("GET", api_prefix() + path, params=params)


def current_user() -> dict:
    """``/rest/api/user/current`` (Server) — ``/wiki/rest/api/user/current``
    on Cloud. ``data`` carries ``accountId`` (Cloud) or ``username`` +
    ``userKey`` (Server), and ``displayName``."""
    return _get("/rest/api/user/current")


def _next_start(data: dict, got: int, start: int, limit: int) -> "int | None":
    """Offset of the next page, or None when this one was the last."""
    total = data.get("totalSize")
    if got < limit:
        return None
    if isinstance(total, int) and start + got >= total:
        return None
    return start + got


def cql(query: str, *, expand: str = "", limit: int = _PAGE,
        max_pages: int = _MAX_PAGES) -> dict:
    """Raw CQL search, paged (``start``/``limit``) up to ``max_pages``.
    ``{"ok": True, "results": [...], "truncated": bool}``. A failure on the
    first page is returned as-is; a later page failing keeps what came back."""
    out: list = []
    start = 0
    truncated = False
    for page in range(max(1, max_pages)):
        params = {"cql": query, "limit": limit, "start": start}
        if expand:
            params["expand"] = expand
        r = _get("/rest/api/content/search", params)
        if not r.get("ok"):
            if page == 0:
                return r
            truncated = True
            break
        data = r.get("data") if isinstance(r.get("data"), dict) else {}
        rows = [x for x in (data.get("results") or []) if isinstance(x, dict)]
        out.extend(rows)
        nxt = _next_start(data, len(rows), start, limit)
        if nxt is None:
            break
        start = nxt
        if page == max_pages - 1:
            truncated = True
    return {"ok": True, "results": out, "truncated": truncated}


def page_storage(pid: str, version: "int | None" = None,
                 cap: int = _BODY_CHARS) -> dict:
    """A page's storage XHTML, at ``version`` when given (historical versions
    need ``status=historical`` on both Server and Cloud; the current one may
    refuse that, so a plain read is the fallback). ``body`` capped at ``cap``."""
    pid = str(pid or "").strip()
    if not pid:
        return {"ok": False, "error": "missing 'id'"}
    path = f"/rest/api/content/{urllib.parse.quote(pid)}"
    tries = []
    if version:
        tries.append({"status": "historical", "version": int(version),
                      "expand": "body.storage,version"})
        tries.append({"version": int(version), "expand": "body.storage,version"})
    else:
        tries.append({"expand": "body.storage,version"})
    r: dict = {"ok": False, "error": "no attempt"}
    for params in tries:
        r = _get(path, params)
        if r.get("ok"):
            break
    if not r.get("ok"):
        return r
    d = r.get("data") if isinstance(r.get("data"), dict) else {}
    body = (((d.get("body") or {}).get("storage") or {}).get("value") or "")
    got_v = (d.get("version") or {}).get("number") if isinstance(d.get("version"), dict) else None
    if version and isinstance(got_v, int) and got_v != int(version):
        return {"ok": False, "error": f"asked v{version}, got v{got_v}"}
    return {"ok": True, "id": pid, "version": got_v or version,
            "body": body[:cap], "truncated": len(body) > cap}


def page_comments(pid: str, *, expand: str = COMMENT_EXPAND, limit: int = 100,
                  max_pages: int = 3, depth_all: bool = True,
                  locations: "tuple[str, ...]" = ("footer", "inline")) -> dict:
    """Every comment on a page (footer + inline, replies included with
    ``depth=all``) with the expands needed to rebuild threads. Raw REST
    objects: ``id``, ``body.storage.value``, ``version.by`` / ``version.when``,
    ``history.createdBy`` / ``createdDate``, ``ancestors`` (parent comments),
    ``extensions.location`` / ``inlineProperties.originalSelection``."""
    pid = str(pid or "").strip()
    if not pid:
        return {"ok": False, "error": "missing 'id'"}
    path = f"/rest/api/content/{urllib.parse.quote(pid)}/child/comment"
    out: list = []
    start = 0
    for page in range(max(1, max_pages)):
        params: list = [("expand", expand), ("limit", limit), ("start", start)]
        if depth_all:
            params.append(("depth", "all"))
        params.extend(("location", loc) for loc in locations)
        r = _get(path, params)
        if not r.get("ok"):
            if page == 0:
                return r
            break
        data = r.get("data") if isinstance(r.get("data"), dict) else {}
        rows = [x for x in (data.get("results") or []) if isinstance(x, dict)]
        out.extend(rows)
        nxt = _next_start(data, len(rows), start, limit)
        if nxt is None:
            break
        start = nxt
    return {"ok": True, "id": pid, "comments": out}


def comment_summary(c: dict, body_cap: int = 2000) -> dict:
    """The fields a reader needs from one raw comment object."""
    c = c if isinstance(c, dict) else {}
    hist = c.get("history") if isinstance(c.get("history"), dict) else {}
    ver = c.get("version") if isinstance(c.get("version"), dict) else {}
    ext = c.get("extensions") if isinstance(c.get("extensions"), dict) else {}
    inl = ext.get("inlineProperties") if isinstance(ext.get("inlineProperties"), dict) else {}
    author = hist.get("createdBy") or ver.get("by") or {}
    anc = [a for a in (c.get("ancestors") or []) if isinstance(a, dict)]
    parents = [a for a in anc if str(a.get("type") or "comment") == "comment"]
    body = (((c.get("body") or {}).get("storage") or {}).get("value") or "")
    return {
        "id": c.get("id"),
        "body": body[:body_cap],
        "author": (author.get("displayName") or author.get("publicName")
                   or author.get("username") or "") if isinstance(author, dict) else "",
        "author_id": (author.get("accountId") or author.get("userKey")
                      or author.get("username") or "") if isinstance(author, dict) else "",
        "created": hist.get("createdDate") or ver.get("when") or "",
        "parent_id": parents[-1].get("id") if parents else None,
        "location": str(ext.get("location") or ("inline" if inl else "footer")),
        "highlight": str(inl.get("originalSelection") or ""),
    }


__all__ = ["is_cloud", "api_prefix", "wiki_base", "current_user", "cql",
           "page_storage", "page_comments", "comment_summary", "COMMENT_EXPAND"]
