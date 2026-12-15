"""Saved browser logins for the ``browse`` tool (opt-in, off by default).

When on, the cookies and site storage a run's browser ends with are kept and
loaded into the next run's browser, so a site the user (or the agent, with
the user's credentials) logged into once stays logged in.

Stored as a Playwright ``storage_state`` in
``$AIFORGE_CONFIG_DIR/security/browser_state.json`` (0600, in the 0700
security folder — it holds live session cookies). Settings live next to it in
``browser_logins.json``::

    {"keep_logins": false,     # master switch (default OFF)
     "sites": []}              # only keep these hosts (and their subdomains);
                               # empty = every site the browser visited

What it costs: anything that can drive the browser can act as the user on
those sites until the session expires. That is the point of the feature, and
why it is off by default, can be narrowed to named sites, and has a
"Forget saved logins" button (:func:`forget`). Turning it off also forgets.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger("aiforge.tools.browser")

_LOCK = threading.Lock()
_SETTINGS = "browser_logins.json"
_STATE = "browser_state.json"
_MAX_SITES = 50


def _dir(create: bool = False) -> Path:
    from aiforge_core.config.secure_store import security_dir
    return Path(security_dir(create=create))


def _clean_host(h) -> str:
    h = str(h or "").strip().lower()
    if "://" in h:
        from urllib.parse import urlsplit
        h = urlsplit(h).hostname or ""
    return h.split("/")[0].split(":")[0].lstrip(".")


def settings() -> dict:
    try:
        raw = json.loads((_dir() / _SETTINGS).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — missing / unreadable = defaults
        raw = {}
    sites = []
    for s in raw.get("sites") or []:
        h = _clean_host(s)
        if h and h not in sites:
            sites.append(h)
    return {"keep_logins": bool(raw.get("keep_logins", False)),
            "sites": sites[:_MAX_SITES]}


def enabled() -> bool:
    env = (os.environ.get("AIFORGE_BROWSER_KEEP_LOGINS") or "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return settings()["keep_logins"]


def _write(path: Path, text: str) -> None:
    from aiforge_core.config import _atomic
    _atomic.write_text(path, text)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def save_settings(*, keep_logins: "bool | None" = None,
                  sites=None) -> dict:
    with _LOCK:
        cur = settings()
        if keep_logins is not None:
            cur["keep_logins"] = bool(keep_logins)
        if sites is not None:
            vals = sites.split(",") if isinstance(sites, str) else list(sites)
            cur["sites"] = []
            for s in vals:
                h = _clean_host(s)
                if h and h not in cur["sites"]:
                    cur["sites"].append(h)
            cur["sites"] = cur["sites"][:_MAX_SITES]
        _write(_dir(create=True) / _SETTINGS, json.dumps(cur, indent=2))
    if keep_logins is False:
        forget()
    elif sites is not None:
        _prune_to_sites()
    return status()


def _host_ok(domain: str, sites: list[str]) -> bool:
    if not sites:
        return True
    d = (domain or "").lstrip(".").lower()
    return any(d == s or d.endswith("." + s) for s in sites)


def _filter(state: dict, sites: list[str]) -> dict:
    from urllib.parse import urlsplit
    cookies = [c for c in state.get("cookies") or []
               if isinstance(c, dict) and _host_ok(c.get("domain", ""), sites)]
    origins = [o for o in state.get("origins") or []
               if isinstance(o, dict)
               and _host_ok(urlsplit(str(o.get("origin") or "")).hostname or "", sites)]
    return {"cookies": cookies, "origins": origins}


def state_path() -> "str | None":
    """The saved state to load into a new context, or None (off / nothing)."""
    if not enabled():
        return None
    p = _dir() / _STATE
    return str(p) if p.is_file() else None


def load_state() -> "dict | None":
    p = state_path()
    if not p:
        return None
    try:
        st = json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    return _filter(st, settings()["sites"]) if isinstance(st, dict) else None


def save_from(ctx) -> bool:
    """Keep ``ctx``'s cookies + storage (filtered to the allowed sites).
    Merges with what is saved, so two runs on different sites both stay
    logged in. Never raises."""
    if not enabled():
        return False
    try:
        new = ctx.storage_state()
    except Exception as exc:  # noqa: BLE001 — closed context etc.
        log.debug("browser logins: storage_state failed: %s", exc)
        return False
    sites = settings()["sites"]
    new = _filter(new if isinstance(new, dict) else {}, sites)
    with _LOCK:
        p = _dir(create=True) / _STATE
        try:
            old = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        except Exception:  # noqa: BLE001
            old = {}
        old = _filter(old if isinstance(old, dict) else {}, sites)

        def ckey(c):
            return (c.get("name"), c.get("domain"), c.get("path"))
        cookies = {ckey(c): c for c in old["cookies"]}
        cookies.update({ckey(c): c for c in new["cookies"]})
        origins = {o.get("origin"): o for o in old["origins"]}
        origins.update({o.get("origin"): o for o in new["origins"]})
        merged = {"cookies": list(cookies.values()),
                  "origins": list(origins.values())}
        _write(p, json.dumps(merged))
    return True


def _prune_to_sites() -> None:
    with _LOCK:
        p = _dir() / _STATE
        if not p.is_file():
            return
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            st = {}
        _write(p, json.dumps(_filter(st if isinstance(st, dict) else {},
                                     settings()["sites"])))


def forget() -> int:
    """Delete every saved login. Returns how many sites were forgotten."""
    n = len(saved_sites())
    with _LOCK:
        try:
            (_dir() / _STATE).unlink()
        except FileNotFoundError:
            pass
    return n


def saved_sites() -> list[str]:
    try:
        st = json.loads((_dir() / _STATE).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    hosts = set()
    for c in st.get("cookies") or []:
        if isinstance(c, dict) and c.get("domain"):
            hosts.add(str(c["domain"]).lstrip(".").lower())
    return sorted(hosts)


def status() -> dict:
    s = settings()
    env = (os.environ.get("AIFORGE_BROWSER_KEEP_LOGINS") or "").strip()
    return {**s, "enabled": enabled(), "env_managed": bool(env),
            "saved_sites": saved_sites()}


__all__ = ["settings", "enabled", "save_settings", "state_path", "load_state",
           "save_from", "forget", "saved_sites", "status"]
