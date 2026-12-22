"""Actions scan settings — ``$AIFORGE_CONFIG_DIR/actions_settings.json``.

No credentials here (each source reuses its integration's config), so the
file sits in the config root, not the 0700 ``security/`` folder.

Shape (every key optional on PUT; a PUT MERGES, and ``sources`` merges per
source, so the Jira panel saving its projects does not wipe the mail folders)::

    {"interval_s": 900,              # 0 = only when the user clicks "Scan now"
     "only_involving_me": true,
     "lookback_days": 7,             # first scan of a source reaches this far
     "retention_days": 30,           # prune events older than this
     "ai_summary": true, "ai_enrich": true, "flag_important_mail": true,
     "notify_waiting_h": 24, "skip_bots": true,
     "my_handles": ["Mani P", "mani@corp.com"],   # also "me" (identity fallback)
     "sources": {"jira": {"enabled": true, "projects": ["AF", "OPS"]},
                 "confluence": {"enabled": true, "spaces": []},
                 "email": {"enabled": true, "folders": ["INBOX"]}},
     "mail_sort": {"enabled_targets": ["jira", "confluence", "teams"],
                   "folder_names": {"jira": "Jira", "confluence": "Confluence",
                                    "teams": "Teams"},
                   "parent": "", "extra_rules": {...},
                   "keyword_rules": [{"keywords": ["invoice"], "folder": "Finance",
                                      "source": "any"}],
                   "auto_sort_mail": false,
                   "max_per_run": 5000}}   # merges per key (see mail_sort.py)

Per-source defaults come from each registered source's ``default_settings``,
so a new source gets its own keys without touching this module.

``AIFORGE_ACTIONS_SCAN_S`` overrides ``interval_s`` (``0`` = automatic scans
off), like the other operator env switches.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger("aiforge.actions")

_LOCK = threading.Lock()

DEFAULT_INTERVAL_S = 15 * 60
MIN_INTERVAL_S = 60
MAX_INTERVAL_S = 24 * 3600

DEFAULTS: dict = {
    "interval_s": DEFAULT_INTERVAL_S,
    "only_involving_me": True,
    "lookback_days": 7,
    "retention_days": 30,
    "ai_summary": True,
    "draft_accept_deadlines": True, # AI drafts may say yes to a deadline the item asks
    "ai_enrich": True,              # AI summary / ask / draft per item (enrich.py)
    "flag_important_mail": True,
    "notify_waiting_h": 24,
    "skip_bots": True,
    "my_handles": [],               # extra names / e-mails that mean "me"
    "sources": {},
    "mail_sort": {},                # actions/mail_sort.py DEFAULTS (normalised there)
}

_BOOLS = ("only_involving_me", "ai_summary", "ai_enrich", "flag_important_mail",
          "skip_bots", "draft_accept_deadlines")
_NUMS = {"lookback_days": (1, 90), "retention_days": (1, 365),
         "notify_waiting_h": (0, 24 * 30)}


def _path() -> Path:
    from aiforge_core.config.paths import config_dir
    return Path(str(config_dir())) / "actions_settings.json"


def _load_raw() -> dict:
    p = _path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        log.warning("actions settings unreadable (%s): %s — using defaults", p, exc)
        return {}


def _source_defaults() -> dict:
    from aiforge_core.actions.sources import registry
    out = {}
    for name, cls in registry.items():
        d = copy.deepcopy(getattr(cls, "default_settings", None) or {})
        d.setdefault("enabled", True)
        out[name] = d
    return out


def _clean_list(v) -> list[str]:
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


def _clamp_interval(v) -> int:
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_S
    if n <= 0:
        return 0
    return max(MIN_INTERVAL_S, min(MAX_INTERVAL_S, n))


def _normalise(cfg: dict) -> dict:
    out = copy.deepcopy(DEFAULTS)
    for k in _BOOLS:
        if k in cfg:
            out[k] = bool(cfg[k])
    for k, (lo, hi) in _NUMS.items():
        if k in cfg:
            try:
                out[k] = max(lo, min(hi, float(cfg[k])))
            except (TypeError, ValueError):
                pass
            if float(out[k]).is_integer():
                out[k] = int(out[k])
    if "interval_s" in cfg:
        out["interval_s"] = _clamp_interval(cfg["interval_s"])
    if "my_handles" in cfg:
        out["my_handles"] = _clean_list(cfg["my_handles"])[:20]
    srcs = _source_defaults()
    stored = cfg.get("sources") if isinstance(cfg.get("sources"), dict) else {}
    for name, val in stored.items():
        if not isinstance(val, dict):
            continue
        cur = srcs.setdefault(str(name), {"enabled": True})
        for k, v in val.items():
            if k == "enabled":
                cur[k] = bool(v)
            elif isinstance(cur.get(k), list) or isinstance(v, list):
                cur[k] = _clean_list(v)
            else:
                cur[k] = v
    out["sources"] = srcs
    from aiforge_core.actions import mail_sort
    out["mail_sort"] = mail_sort.normalise(cfg.get("mail_sort"))
    return out


def get() -> dict:
    """Effective settings (defaults ← file). ``interval_s`` here is what the
    user saved; :func:`interval_s` applies the env override."""
    return _normalise(_load_raw())


def put(patch: dict) -> dict:
    """Merge ``patch`` into the stored settings and return the effective set."""
    if not isinstance(patch, dict):
        raise ValueError("settings must be an object")
    with _LOCK:
        raw = _load_raw()
        for k, v in patch.items():
            if v is None:
                continue
            if k == "sources" and isinstance(v, dict):
                cur = raw.get("sources") if isinstance(raw.get("sources"), dict) else {}
                for name, sv in v.items():
                    if isinstance(sv, dict):
                        base = cur.get(name) if isinstance(cur.get(name), dict) else {}
                        base.update({kk: vv for kk, vv in sv.items() if vv is not None})
                        cur[name] = base
                raw["sources"] = cur
            elif k == "mail_sort" and isinstance(v, dict):
                from aiforge_core.actions import mail_sort
                raw["mail_sort"] = mail_sort.merge(raw.get("mail_sort"), v)
            elif k in DEFAULTS:
                raw[k] = v
        clean = _normalise(raw)
        stored = {k: clean[k] for k in DEFAULTS if k != "sources"}
        stored["sources"] = clean["sources"]
        from aiforge_core.config import _atomic
        p = _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        _atomic.write_text(p, json.dumps(stored, indent=2, sort_keys=True))
    return get()


def interval_s() -> int:
    """Seconds between automatic scans; 0 = off. Env wins over Settings."""
    env = (os.environ.get("AIFORGE_ACTIONS_SCAN_S") or "").strip()
    if env:
        return _clamp_interval(env)
    return int(get()["interval_s"])


def interval_env_managed() -> bool:
    return bool((os.environ.get("AIFORGE_ACTIONS_SCAN_S") or "").strip())


def source(name: str) -> dict:
    """One source's settings (``{"enabled": True}`` when unknown)."""
    return dict(get()["sources"].get(name) or {"enabled": True})


__all__ = ["DEFAULTS", "get", "put", "interval_s", "interval_env_managed",
           "source"]
