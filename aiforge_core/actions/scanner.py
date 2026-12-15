"""The Actions scan pass: every configured, enabled source → the store.

* :func:`scan_all` / :func:`scan_one` — one pass. A module lock makes sure two
  passes never overlap (the periodic tick and a "Scan now" click); the second
  caller gets ``{"ok": False, "busy": True}`` instead of waiting.
* Per-source isolation: a source that raises records ``last_error`` and keeps
  its old cursor; the others still run.
* Windows overlap like the trigger poller: a source is asked for everything
  since its last successful scan MINUS :data:`OVERLAP` (systems stamp events
  on their own clocks; the store dedupes the repeat). The first scan reaches
  back ``lookback_days``.
* :func:`tick` is what the periodic loop calls (every minute); it runs a full
  pass when ``interval_s`` has elapsed since the last one. ``interval_s = 0``
  (Settings, or ``AIFORGE_ACTIONS_SCAN_S=0``) = only on demand.
"""
from __future__ import annotations

import logging
import threading
import time

from aiforge_core.actions import settings, store
from aiforge_core.actions.sources import create, registry

log = logging.getLogger("aiforge.actions")

OVERLAP_S = 120.0
IDENTITY_TTL_S = 6 * 3600
_ALL = "_all"          # store.sources row for the full-pass bookkeeping
_LOCK = threading.Lock()


def _enabled(name: str) -> bool:
    return bool(settings.source(name).get("enabled", True))


def _auth_refused(err: str) -> bool:
    t = (err or "").lower()
    return (t.startswith(("http 401", "http 403")) or "unauthor" in t
            or "anonymous visitor" in t)


def _merge_ident(*parts: dict) -> dict:
    out: dict = {"ids": [], "names": [], "emails": [], "display": ""}
    for p in parts:
        if not p:
            continue
        for k in ("ids", "names", "emails"):
            for v in p.get(k) or []:
                if v and v not in out[k]:
                    out[k].append(v)
        if not out["display"] and p.get("display"):
            out["display"] = str(p["display"])
        if not out.get("account_id") and p.get("account_id"):
            out["account_id"] = str(p["account_id"])
    return out if (out["ids"] or out["names"] or out["emails"]) else {}


def _fallback_identity(src) -> dict:
    """Who "me" is when the source's own lookup failed: the integration's
    ``User`` field, the names the user typed in Scan settings, and what the
    OTHER sources learned (the same person runs Jira, Confluence and mail —
    on Atlassian Server/DC the user directory is usually shared)."""
    own = {}
    try:
        own = src.fallback_identity() or {}
    except Exception:  # noqa: BLE001
        own = {}
    handles = settings.get().get("my_handles") or []
    typed = {"ids": list(handles),
             "names": [h for h in handles if "@" not in h],
             "emails": [h for h in handles if "@" in h]} if handles else {}
    others = []
    for name in registry.names():
        if name == src.name:
            continue
        m = store.source_meta(name)
        if m.get("identity") and (m.get("identity_via") or "lookup") == "lookup":
            others.append(m["identity"])
    return _merge_ident(own, typed, *others)


def _identity(src, *, refresh: bool = False) -> "tuple[dict, str, str]":
    """The source's "who am I" → ``(identity, via, error)``.

    ``via``: ``lookup`` (asked the server, cached a few hours), ``cache``
    (lookup failed now, the last good answer is kept), ``fallback``
    (lookup failed, built from the integration's User field / typed names /
    the other sources), ``none`` (nothing known). A token the server REFUSES
    raises — scanning with it would only fail again, less clearly."""
    meta = store.source_meta(src.name)
    cached = meta.get("identity") or {}
    cached_ok = bool(cached) and (meta.get("identity_via") or "lookup") == "lookup"
    fresh = (time.time() - float(meta.get("identity_at") or 0)) < IDENTITY_TTL_S
    if cached_ok and fresh and not refresh:
        return cached, "lookup", ""
    err = ""
    try:
        got = src.identity() or {}
        if got.get("ok") and (got.get("ids") or got.get("emails")):
            ident = {k: v for k, v in got.items() if k != "ok"}
            store.patch_source(src.name, identity=ident, identity_at=time.time(),
                               identity_via="lookup", identity_error="")
            return ident, "lookup", ""
        err = "the account lookup answered without a user id"
    except Exception as exc:  # noqa: BLE001
        err = str(exc)[:300] or exc.__class__.__name__
    log.warning("actions/%s identity lookup failed: %s", src.name, err)
    store.patch_source(src.name, identity_error=err)
    if _auth_refused(err):
        raise RuntimeError(err if "anonymous visitor" in err
                           else f"the server refused the saved token: {err}")
    if cached_ok:
        return cached, "cache", err
    fb = _fallback_identity(src)
    return fb, ("fallback" if fb else "none"), err


def _identity_warning(label: str, via: str, err: str, me: dict) -> str:
    if via in ("lookup", "cache"):
        return ""
    head = f"Could not look up your {label} account ({err})"
    if via == "fallback":
        who = me.get("display") or (me.get("names") or me.get("emails")
                                    or me.get("ids") or [""])[0]
        return (f"{head}; matching mentions and replies as {who}. "
                "Add more names under Scan settings → Who am I.")
    return (f"{head}; items still load, but mentions of you and \"waiting on "
            "you\" cannot be told apart — add your name or e-mail under Scan "
            "settings → Who am I.")


def _scan_source(name: str, now: float) -> dict:
    """One source, never raises. ``{source, ok, skipped?, count?, error?}``."""
    if not _enabled(name):
        return {"source": name, "ok": True, "skipped": "disabled"}
    try:
        src = create(name)
        if not src.configured():
            return {"source": name, "ok": True, "skipped": "not_configured"}
    except Exception as exc:  # noqa: BLE001
        return {"source": name, "ok": False, "error": f"load failed: {exc}"}
    meta = store.source_meta(name)
    common = settings.get()
    last_ok = meta.get("last_ok_at")
    if last_ok:
        since = float(last_ok) - OVERLAP_S
    else:
        since = now - float(common.get("lookback_days") or 7) * 86400
    try:
        me, via, ierr = _identity(src)
        src.me = me
        label = getattr(src, "label", "") or name.title()
        store.patch_source(name, identity_warning=_identity_warning(label, via, ierr, me))
        items, cursor = src.scan(since, meta.get("cursor"))
        items = list(items or [])
        res = store.upsert(items, now=now)
        store.patch_source(name, cursor=cursor, last_scan_at=now, last_ok_at=now,
                           last_error="", last_count=len(items))
        return {"source": name, "ok": True, "count": len(items), **res}
    except Exception as exc:  # noqa: BLE001 — isolation: other sources still run
        log.warning("actions/%s scan failed: %s", name, exc)
        store.patch_source(name, last_scan_at=now, last_error=str(exc)[:500])
        return {"source": name, "ok": False, "error": str(exc)[:500]}


def _run(names: list[str], *, full: bool) -> dict:
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "a scan is already running"}
    try:
        now = time.time()
        results = [_scan_source(n, now) for n in names]
        pruned = 0
        try:
            pruned = store.prune(settings.get().get("retention_days") or 30, now=now)
        except Exception as exc:  # noqa: BLE001
            log.info("actions prune failed: %s", exc)
        if full:
            store.patch_source(_ALL, last_scan_at=now, last_ok_at=now)
        return {"ok": all(r.get("ok") for r in results), "results": results,
                "pruned": pruned, "scanned_at": now}
    finally:
        _LOCK.release()


def _after_pass(res: dict) -> dict:
    """AI enrichment of new/changed items, in the background (actions/enrich):
    never blocks or fails the scan."""
    if not res.get("busy"):
        try:
            from aiforge_core.actions import enrich
            enrich.kick()
        except Exception as exc:  # noqa: BLE001
            log.info("actions enrich kick failed: %s", exc)
    return res


def scan_all() -> dict:
    return _after_pass(_run(registry.names(), full=True))


def scan_one(name: str) -> dict:
    if name not in registry:
        raise KeyError(f"unknown actions source {name!r}")
    return _after_pass(_run([name], full=False))


def busy() -> bool:
    return _LOCK.locked()


def next_scan_at() -> "float | None":
    iv = settings.interval_s()
    if iv <= 0:
        return None
    last = store.source_meta(_ALL).get("last_scan_at")
    return (float(last) + iv) if last else time.time()


def tick() -> "dict | None":
    """Periodic hook: a full pass when due. Nothing when off, busy, or no
    source is both enabled and configured (no wasted wake-ups)."""
    iv = settings.interval_s()
    if iv <= 0 or busy():
        return None
    last = store.source_meta(_ALL).get("last_scan_at")
    if last and time.time() - float(last) < iv:
        return None
    return scan_all()


def status() -> dict:
    """Per source: configured / enabled / connected / last scan / error, plus
    the full-pass schedule. ``connected`` = the last scan succeeded."""
    out = {}
    for name, cls in registry.items():
        meta = store.source_meta(name)
        why = ""
        try:
            src = create(name)
            configured = bool(src.configured())
            scope = src.scope()
            if not configured and hasattr(src, "not_configured_reason"):
                why = src.not_configured_reason()
        except Exception:  # noqa: BLE001
            configured, scope = False, ""
        ident = meta.get("identity") or {}
        out[name] = {
            "label": getattr(cls, "label", "") or name.title(),
            "configured": configured, "enabled": _enabled(name),
            "connected": bool(configured and meta.get("last_ok_at")
                              and not meta.get("last_error")),
            "scope": scope,
            "last_scan_at": meta.get("last_scan_at"),
            "last_ok_at": meta.get("last_ok_at"),
            "last_error": meta.get("last_error") or "",
            "last_count": meta.get("last_count") or 0,
            "identity_warning": meta.get("identity_warning") or "",
            "not_configured_reason": why,
            "identity": ({"display": ident.get("display", ""),
                          "ids": ident.get("ids") or [],
                          "emails": ident.get("emails") or []} if ident else None),
        }
    allm = store.source_meta(_ALL)
    return {"sources": out, "last_scan_at": allm.get("last_scan_at"),
            "next_scan_at": next_scan_at(), "interval_s": settings.interval_s(),
            "interval_env_managed": settings.interval_env_managed(),
            "scanning": busy()}


def register_periodic() -> bool:
    """Put :func:`tick` on the periodic loop (checked every minute; the real
    cadence is ``interval_s``, re-read each tick so a Settings change applies
    without a restart)."""
    from aiforge_core.runtime import periodic
    periodic.register("actions-scan", tick, every_s=60, debounce_s=20)
    periodic.start()
    return True


__all__ = ["scan_all", "scan_one", "tick", "status", "busy", "next_scan_at",
           "register_periodic", "OVERLAP_S"]
