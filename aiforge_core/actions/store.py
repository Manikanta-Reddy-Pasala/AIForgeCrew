"""Actions inbox storage — ``$AIFORGE_CONFIG_DIR/actions.db`` (SQLite).

Two tables:

* ``items`` — one row per :class:`ActionItem`. The SOURCE owns the content
  columns (title, snippet, needs_reply …) and overwrites them on every scan;
  the USER owns ``state`` / ``snoozed_until``, which a rescan never touches.
  Two exceptions, both deliberate:

  - an item whose event is NEWER than the stored one (``occurred_at`` moved
    forward: re-assigned, status changed again, a page edited again) and that
    the user had marked seen/done comes back as ``new`` — it is a new event
    under the same id;
  - ``needs_reply`` always follows the source: once the user answered, the
    item drops out of "Waiting on you" by itself.

* ``sources`` — per-source scan bookkeeping: cursor (opaque JSON the source
  hands back), last_scan_at, last_ok_at, last_error, cached identity. The
  scanner keeps its own "last full pass" row under the name ``_all``.

Same idiom as ``runtime/bg_work``: one short-lived connection per call, a
module lock around writes, schema applied once per path.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime

from aiforge_core.actions.model import ActionItem

_LOCK = threading.Lock()
_SCHEMA_DONE: set[str] = set()

_DDL = """
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  kind TEXT NOT NULL,
  section TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  author TEXT NOT NULL DEFAULT '{}',
  container TEXT NOT NULL DEFAULT '',
  occurred_at REAL NOT NULL DEFAULT 0,
  needs_reply INTEGER NOT NULL DEFAULT 0,
  waiting_since REAL,
  snippet TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '{}',
  ai_summary TEXT,
  ai TEXT,
  ai_hash TEXT,
  ai_error TEXT,
  ai_error_hash TEXT,
  ai_at REAL,
  state TEXT NOT NULL DEFAULT 'new',
  prev_state TEXT,
  snoozed_until REAL,
  first_seen REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS items_src_time ON items(source, occurred_at);
CREATE INDEX IF NOT EXISTS items_reply ON items(needs_reply, waiting_since);
CREATE TABLE IF NOT EXISTS sources (
  name TEXT PRIMARY KEY,
  cursor TEXT,
  last_scan_at REAL,
  last_ok_at REAL,
  last_error TEXT NOT NULL DEFAULT '',
  last_count INTEGER NOT NULL DEFAULT 0,
  identity TEXT,
  identity_at REAL
);
"""

# Columns added after the first release: an existing actions.db gets them
# with ALTER TABLE on first open (SQLite has no ADD COLUMN IF NOT EXISTS).
_ADDED_COLUMNS = (("ai", "TEXT"), ("ai_hash", "TEXT"), ("ai_error", "TEXT"),
                  ("ai_error_hash", "TEXT"), ("ai_at", "REAL"))
# Same for the ``sources`` bookkeeping table (identity diagnostics).
_ADDED_SOURCE_COLUMNS = (("identity_via", "TEXT"), ("identity_error", "TEXT"),
                         ("identity_warning", "TEXT"))

# detail keys the APP writes (not the source): a rescan keeps them.
_KEEP_DETAIL = ("replied",)

_CONTENT = ("source", "kind", "section", "title", "url", "author", "container",
            "occurred_at", "needs_reply", "waiting_since", "snippet", "detail")


def _db_path() -> str:
    raw = os.environ.get("AIFORGE_ACTIONS_DB_PATH")
    if raw:
        return os.path.expanduser(raw)
    from aiforge_core.config.paths import config_dir
    return os.path.join(str(config_dir()), "actions.db")


def _connect() -> sqlite3.Connection:
    path = _db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    con = sqlite3.connect(path, timeout=30.0)
    con.row_factory = sqlite3.Row
    if path not in _SCHEMA_DONE:
        con.executescript(_DDL)
        for table, cols in (("items", _ADDED_COLUMNS),
                            ("sources", _ADDED_SOURCE_COLUMNS)):
            have = {r[1] for r in
                    con.execute(f"PRAGMA table_info({table})").fetchall()}
            for col, typ in cols:
                if col not in have:
                    try:
                        con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                    except sqlite3.OperationalError:  # a racing opener added it
                        pass
        con.commit()
        _SCHEMA_DONE.add(path)
    return con


def _j(v) -> str:
    return json.dumps(v if v is not None else {}, default=str)


def _unj(raw, default):
    try:
        v = json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default
    return v if isinstance(v, type(default)) else default


def _effective_state(row: dict, now: float) -> str:
    """A snooze that ran out reads as ``new`` (no write needed)."""
    if row.get("state") == "snoozed":
        until = row.get("snoozed_until")
        if until is not None and float(until) <= now:
            return "new"
    return str(row.get("state") or "new")


def _to_item(row: sqlite3.Row, now: float) -> dict:
    d = dict(row)
    d["author"] = _unj(d.get("author"), {})
    d["detail"] = _unj(d.get("detail"), {})
    d["needs_reply"] = bool(d.get("needs_reply"))
    d["state"] = _effective_state(d, now)
    if d["state"] != "snoozed":
        d["snoozed_until"] = None
    ws = d.get("waiting_since")
    d["waiting_s"] = (max(0.0, now - float(ws))
                      if d["needs_reply"] and ws is not None else None)
    d.pop("prev_state", None)
    d["ai"] = _unj(d.get("ai"), {}) or None
    d["ai_error"] = d.get("ai_error") or None
    for k in ("ai_hash", "ai_error_hash", "ai_at"):
        d.pop(k, None)
    return d


# ── items ────────────────────────────────────────────────────────────────
def upsert(items: "list[ActionItem | dict]", *, now: "float | None" = None) -> dict:
    """Insert or refresh items; user state survives. Returns counts
    ``{inserted, updated, resurfaced}``."""
    now = time.time() if now is None else now
    out = {"inserted": 0, "updated": 0, "resurfaced": 0}
    rows = [i if isinstance(i, ActionItem) else ActionItem.from_dict(i)
            for i in items]
    if not rows:
        return out
    with _LOCK:
        con = _connect()
        try:
            for it in rows:
                vals = {
                    "source": it.source, "kind": it.kind,
                    "section": it.section or "", "title": it.title or "",
                    "url": it.url or "", "author": _j(it.author),
                    "container": it.container or "",
                    "occurred_at": float(it.occurred_at or 0),
                    "needs_reply": 1 if it.needs_reply else 0,
                    "waiting_since": (float(it.waiting_since)
                                      if it.needs_reply and it.waiting_since is not None
                                      else None),
                    "snippet": it.snippet or "", "detail": _j(it.detail)}
                cur = con.execute("SELECT occurred_at, state, ai_summary, detail "
                                  "FROM items WHERE id=?", (it.id,)).fetchone()
                if cur is None:
                    cols = ("id",) + _CONTENT + ("ai_summary", "state",
                                                 "first_seen", "updated_at")
                    con.execute(
                        f"INSERT INTO items ({','.join(cols)}) VALUES "
                        f"({','.join('?' * len(cols))})",
                        (it.id, *[vals[c] for c in _CONTENT], it.ai_summary,
                         "new", now, now))
                    out["inserted"] += 1
                    continue
                old_detail = _unj(cur["detail"], {})
                kept = {k: old_detail[k] for k in _KEEP_DETAIL
                        if k in old_detail and k not in (it.detail or {})}
                if kept:
                    vals["detail"] = _j({**(it.detail or {}), **kept})
                sets = {**vals, "updated_at": now}
                # A source may not have a summary on every pass; keep the old.
                if it.ai_summary:
                    sets["ai_summary"] = it.ai_summary
                newer = vals["occurred_at"] > float(cur["occurred_at"] or 0) + 1
                if newer and cur["state"] in ("seen", "done"):
                    sets.update(state="new", prev_state=None)
                    out["resurfaced"] += 1
                con.execute(
                    f"UPDATE items SET {', '.join(f'{k}=?' for k in sets)} "
                    "WHERE id=?", (*sets.values(), it.id))
                out["updated"] += 1
            con.commit()
        finally:
            con.close()
    return out


def get(item_id: str) -> "dict | None":
    con = _connect()
    try:
        r = con.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        return _to_item(r, time.time()) if r else None
    finally:
        con.close()


def _where(*, source=None, section=None, kind=None, since=None,
           include_done=False, q=None, needs_reply=None, now: float) -> tuple:
    w, a = [], []
    if source:
        w.append("source=?")
        a.append(source)
    if section:
        w.append("section=?")
        a.append(section)
    if kind:
        w.append("kind=?")
        a.append(kind)
    if since is not None:
        w.append("occurred_at>=?")
        a.append(float(since))
    if needs_reply is not None:
        w.append("needs_reply=?")
        a.append(1 if needs_reply else 0)
    if not include_done:
        # Done and still-snoozed items are hidden; a snooze that ran out shows.
        w.append("state!='done' AND NOT (state='snoozed' AND "
                 "COALESCE(snoozed_until, 9e18) > ?)")
        a.append(now)
    if q:
        like = "%" + str(q).lower().replace("%", r"\%").replace("_", r"\_") + "%"
        w.append("(lower(title) LIKE ? ESCAPE '\\' OR lower(snippet) LIKE ? "
                 "ESCAPE '\\' OR lower(container) LIKE ? ESCAPE '\\' OR "
                 "lower(author) LIKE ? ESCAPE '\\' OR lower(COALESCE(ai_summary,'')) "
                 "LIKE ? ESCAPE '\\')")
        a.extend([like] * 5)
    return (" WHERE " + " AND ".join(w)) if w else "", a


def list_items(*, source=None, section=None, kind=None, since=None,
               include_done=False, q=None, needs_reply=None,
               order: "str | None" = None, limit: int = 200,
               offset: int = 0) -> dict:
    """``{items, total}``. ``order``: ``newest`` (default) or ``oldest``;
    ``needs_reply=True`` defaults to oldest-waiting first."""
    now = time.time()
    where, args = _where(source=source, section=section, kind=kind, since=since,
                         include_done=include_done, q=q,
                         needs_reply=needs_reply, now=now)
    order = order or ("oldest" if needs_reply else "newest")
    if needs_reply and order == "oldest":
        by = "COALESCE(waiting_since, occurred_at) ASC, id"
    elif order == "oldest":
        by = "occurred_at ASC, id"
    else:
        by = "occurred_at DESC, id"
    limit = max(1, min(int(limit or 200), 1000))
    con = _connect()
    try:
        total = con.execute(f"SELECT COUNT(*) FROM items{where}", args).fetchone()[0]
        rows = con.execute(f"SELECT * FROM items{where} ORDER BY {by} "
                           "LIMIT ? OFFSET ?",
                           (*args, limit, max(0, int(offset or 0)))).fetchall()
    finally:
        con.close()
    return {"items": [_to_item(r, now) for r in rows], "total": int(total)}


def _start_of_today(now: float) -> float:
    d = datetime.fromtimestamp(now)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def counts(sources=("jira", "confluence", "email")) -> dict:
    """Per-tab badges: ``{waiting, all_today, <source>…}`` each ``{total,
    unread}`` over open items (not done, not snoozed), plus per-section counts
    for each source and for "Waiting on you"."""
    now = time.time()
    open_where, open_args = _where(now=now)

    def _q(extra: str, args: list) -> dict:
        joiner = " AND " if open_where else " WHERE "
        r = con.execute(
            "SELECT COUNT(*), SUM(CASE WHEN state!='seen' THEN 1 ELSE 0 END) "
            f"FROM items{open_where}{joiner}{extra}", (*open_args, *args)).fetchone()
        return {"total": int(r[0] or 0), "unread": int(r[1] or 0)}

    con = _connect()
    try:
        out: dict = {"waiting": _q("needs_reply=1", []),
                     "all_today": _q("occurred_at>=?", [_start_of_today(now)]),
                     "all": _q("1=1", []), "sections": {}}
        names = list(sources)
        for (s,) in con.execute("SELECT DISTINCT source FROM items").fetchall():
            if s not in names:
                names.append(s)
        for s in names:
            out[s] = _q("source=?", [s])
            secs = con.execute(
                f"SELECT section, COUNT(*) FROM items{open_where}"
                f"{' AND ' if open_where else ' WHERE '}source=? GROUP BY section",
                (*open_args, s)).fetchall()
            out["sections"][s] = {r[0]: int(r[1]) for r in secs}
        waiting = con.execute(
            f"SELECT kind, detail FROM items{open_where}"
            f"{' AND ' if open_where else ' WHERE '}needs_reply=1",
            open_args).fetchall()
    finally:
        con.close()
    from aiforge_core.actions.model import waiting_section
    ws: dict = {}
    for kind, detail in waiting:
        sec = waiting_section({"kind": kind, "detail": _unj(detail, {})})
        ws[sec] = ws.get(sec, 0) + 1
    out["sections"]["waiting"] = ws
    return out


# ── user state ───────────────────────────────────────────────────────────
def set_state(item_id: str, action: str, *, until: "float | None" = None) -> "dict | None":
    """``seen`` | ``done`` | ``snooze`` (needs ``until``) | ``undo`` (back to
    the state before the last change, ``new`` when unknown). None when the
    item does not exist."""
    if action not in ("seen", "done", "snooze", "undo", "new"):
        raise ValueError(f"unknown state action {action!r}")
    if action == "snooze" and (until is None or float(until) <= time.time()):
        raise ValueError("snooze needs 'until' in the future (epoch seconds)")
    with _LOCK:
        con = _connect()
        try:
            r = con.execute("SELECT state, prev_state FROM items WHERE id=?",
                            (item_id,)).fetchone()
            if r is None:
                return None
            if action == "undo":
                new, prev, snooze = (r["prev_state"] or "new"), None, None
                if new == "snoozed":    # never undo back into a snooze
                    new = "new"
            elif action == "snooze":
                new, prev, snooze = "snoozed", r["state"], float(until)
            else:
                new, prev, snooze = action, r["state"], None
            con.execute("UPDATE items SET state=?, prev_state=?, snoozed_until=? "
                        "WHERE id=?", (new, prev, snooze, item_id))
            con.commit()
        finally:
            con.close()
    return get(item_id)


def mark_seen(*, source: "str | None" = None, section: "str | None" = None,
              needs_reply: "bool | None" = None) -> int:
    """Every open ``new`` item matching the filter becomes ``seen``."""
    w, a = ["state='new'"], []
    if source:
        w.append("source=?")
        a.append(source)
    if section:
        w.append("section=?")
        a.append(section)
    if needs_reply is not None:
        w.append("needs_reply=?")
        a.append(1 if needs_reply else 0)
    with _LOCK:
        con = _connect()
        try:
            cur = con.execute("UPDATE items SET prev_state=state, state='seen' "
                              f"WHERE {' AND '.join(w)}", a)
            con.commit()
            return int(cur.rowcount or 0)
        finally:
            con.close()


def prune(days: float = 30, *, now: "float | None" = None) -> int:
    """Drop items whose event is older than ``days`` — except ones still
    waiting on the user (not done): a question unanswered for 5 weeks is
    exactly what must not vanish."""
    now = time.time() if now is None else now
    cutoff = now - float(days) * 86400
    with _LOCK:
        con = _connect()
        try:
            cur = con.execute(
                "DELETE FROM items WHERE occurred_at < ? AND NOT "
                "(needs_reply=1 AND state!='done')", (cutoff,))
            con.commit()
            return int(cur.rowcount or 0)
        finally:
            con.close()


# ── AI enrichment (actions/enrich.py) ───────────────────────────────────
def ai_meta(item_id: str) -> "dict | None":
    """``{ai_hash, ai_error_hash, ai_at}`` (hidden from the item dict)."""
    con = _connect()
    try:
        r = con.execute("SELECT ai_hash, ai_error_hash, ai_at FROM items "
                        "WHERE id=?", (item_id,)).fetchone()
    finally:
        con.close()
    return dict(r) if r else None


def set_ai(item_id: str, ai: dict, content_hash: str, *,
           now: "float | None" = None) -> bool:
    """Store a successful enrichment; ``ai_summary`` mirrors its summary."""
    now = time.time() if now is None else now
    with _LOCK:
        con = _connect()
        try:
            cur = con.execute(
                "UPDATE items SET ai=?, ai_hash=?, ai_error=NULL, "
                "ai_error_hash=NULL, ai_at=?, ai_summary=? WHERE id=?",
                (_j(ai), content_hash, now, (ai or {}).get("summary") or None,
                 item_id))
            con.commit()
            return bool(cur.rowcount)
        finally:
            con.close()


def set_ai_error(item_id: str, error: str, content_hash: str, *,
                 now: "float | None" = None) -> None:
    """Record a failed enrichment ON the item (the old ``ai`` stays)."""
    now = time.time() if now is None else now
    with _LOCK:
        con = _connect()
        try:
            con.execute("UPDATE items SET ai_error=?, ai_error_hash=?, ai_at=? "
                        "WHERE id=?", (str(error)[:500], content_hash, now, item_id))
            con.commit()
        finally:
            con.close()


def ai_candidates(limit: int = 200) -> list[dict]:
    """Open items worth enriching: waiting on the user, important mail, or
    assigned — newest first. The caller skips unchanged content."""
    now = time.time()
    where, args = _where(now=now)
    con = _connect()
    try:
        rows = con.execute(
            f"SELECT * FROM items{where} AND (needs_reply=1 OR kind IN "
            "('important', 'assigned')) ORDER BY occurred_at DESC LIMIT ?",
            (*args, max(1, int(limit)))).fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        d = _to_item(r, now)
        d["_ai_hash"], d["_ai_error_hash"], d["_ai_at"] = (
            r["ai_hash"], r["ai_error_hash"], r["ai_at"])
        out.append(d)
    return out


def related(*, keys=(), urls=(), exclude: str = "", limit: int = 8) -> list[dict]:
    """Stored items for Jira keys (``detail.issue_key`` / id prefix) or exact
    URLs — ``{id, source, title, url}``, one per key/url."""
    out: list[dict] = []
    seen: set[str] = set()
    con = _connect()
    try:
        for k in keys:
            r = con.execute(
                "SELECT id, source, title, url FROM items WHERE id!=? AND "
                "(id LIKE ? OR id LIKE ?) ORDER BY occurred_at DESC LIMIT 1",
                (exclude, f"jira:{k}:%", f"jira:{k}#%")).fetchone()
            if r and r["url"] and r["url"] not in seen:
                seen.add(r["url"])
                out.append({**dict(r), "key": k})
        for u in urls:
            r = con.execute(
                "SELECT id, source, title, url FROM items WHERE id!=? AND url=? "
                "ORDER BY occurred_at DESC LIMIT 1", (exclude, u)).fetchone()
            if r and r["url"] not in seen:
                seen.add(r["url"])
                out.append(dict(r))
            if len(out) >= limit:
                break
    finally:
        con.close()
    return out[:limit]


def patch_detail(item_id: str, updates: dict) -> "dict | None":
    """Merge ``updates`` into the item's ``detail`` (app-written keys)."""
    with _LOCK:
        con = _connect()
        try:
            r = con.execute("SELECT detail FROM items WHERE id=?",
                            (item_id,)).fetchone()
            if r is None:
                return None
            d = {**_unj(r["detail"], {}), **(updates or {})}
            con.execute("UPDATE items SET detail=? WHERE id=?", (_j(d), item_id))
            con.commit()
        finally:
            con.close()
    return get(item_id)


# ── per-source bookkeeping ───────────────────────────────────────────────
def source_meta(name: str) -> dict:
    con = _connect()
    try:
        r = con.execute("SELECT * FROM sources WHERE name=?", (name,)).fetchone()
    finally:
        con.close()
    if r is None:
        return {"name": name, "cursor": None, "last_scan_at": None,
                "last_ok_at": None, "last_error": "", "last_count": 0,
                "identity": None, "identity_at": None}
    d = dict(r)
    try:
        d["cursor"] = json.loads(d["cursor"]) if d.get("cursor") else None
    except (TypeError, ValueError):
        d["cursor"] = None
    d["identity"] = _unj(d.get("identity"), {}) or None
    return d


def patch_source(name: str, **fields) -> None:
    """Update bookkeeping columns (``cursor`` / ``identity`` are JSON-encoded)."""
    allowed = {"cursor", "last_scan_at", "last_ok_at", "last_error",
               "last_count", "identity", "identity_at", "identity_via",
               "identity_error", "identity_warning"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown source fields {sorted(bad)}")
    enc = {k: (json.dumps(v, default=str) if k in ("cursor", "identity")
               and v is not None else v) for k, v in fields.items()}
    with _LOCK:
        con = _connect()
        try:
            con.execute("INSERT OR IGNORE INTO sources (name) VALUES (?)", (name,))
            if enc:
                con.execute(f"UPDATE sources SET {', '.join(f'{k}=?' for k in enc)} "
                            "WHERE name=?", (*enc.values(), name))
            con.commit()
        finally:
            con.close()


__all__ = ["upsert", "get", "list_items", "counts", "set_state", "mark_seen",
           "prune", "source_meta", "patch_source", "ai_meta", "set_ai",
           "set_ai_error", "ai_candidates", "related", "patch_detail"]
