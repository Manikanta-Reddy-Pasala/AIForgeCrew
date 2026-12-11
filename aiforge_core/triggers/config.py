"""Trigger settings, per source, stored with the other integration settings.

Lives in the ``triggers`` entry of ``integrations.json`` (the 0700
``security/`` folder — the webhook secrets are credentials). The tracker
CREDENTIALS are not here: each source reuses its integration's own config
(``jira`` / ``gitlab`` entries, env wins) and, for GitHub, ``GITHUB_TOKEN`` /
``GH_TOKEN`` or the ``github`` entry.

Defaults: every source OFF. ``AIFORGE_TRIGGERS=0`` turns the feature off
whatever the stored settings say (the operator's kill switch).
"""
from __future__ import annotations

import copy
import os

from aiforge_core.triggers.model import SOURCES

_KEY = "triggers"

DEFAULTS: dict = {
    "enabled": False,
    "label": "aiforge",
    "keyword": "@aiforge",
    # Empty = the account whose token we use (resolved via the tracker's
    # "who am I" call). Set it when the bot assignee differs from the token.
    "bot_user": "",
    # The allowlist AND the poll scope: Jira project keys, GitLab project
    # paths, GitHub owner/repo. Empty = nothing is watched.
    "projects": [],
    # external project → local project directory. Unmapped issues arrive with
    # no project and the runner's routing (AIFORGE_PROJECT_ROUTES) picks one.
    "project_map": {},
    # Who may start work by @mention or answer a question. Empty = anyone the
    # tracker lets comment who can also write to the project (GitHub: write
    # permission on the repo; GitLab: Developer access or above).
    "allowed_authors": [],
    "interval_s": 60,
    "writeback": True,
    # Thin issues may get clarifying questions before the run starts (the
    # chat clarify gate); the questions are posted on the issue.
    "clarify": True,
    "download_attachments": True,
    # Jira only, default off: move the issue when the ticket reaches a state.
    # Values are a transition name, id or target status name; "" = no move.
    "transitions": {"enabled": False, "started": "", "pr": "",
                    "blocked": "", "done": ""},
    "webhook_secret": "",
}

# Never returned by a read.
SECRET_FIELDS = ("webhook_secret",)

_MIN_INTERVAL_S = 15
_MAX_INTERVAL_S = 24 * 3600


def globally_enabled() -> bool:
    """``AIFORGE_TRIGGERS=0`` (or false/no/off) wins over everything."""
    return str(os.environ.get("AIFORGE_TRIGGERS", "1")).strip().lower() \
        not in ("0", "false", "no", "off")


def _stored() -> dict:
    try:
        from aiforge_core.config import integrations
        raw = integrations.get(_KEY)
    except Exception:  # noqa: BLE001 — unreadable store = defaults
        raw = {}
    return raw if isinstance(raw, dict) else {}


def _norm_projects(raw) -> list[str]:
    if isinstance(raw, str):
        raw = raw.replace("\n", ",").split(",")
    out: list[str] = []
    for p in raw or []:
        p = str(p).strip().strip("/")
        if p and p not in out:
            out.append(p)
    return out


def _norm(cfg: dict) -> dict:
    out = copy.deepcopy(DEFAULTS)
    for k, v in (cfg or {}).items():
        if k not in out or v is None:
            continue
        if k == "transitions" and isinstance(v, dict):
            out[k].update({kk: vv for kk, vv in v.items()
                           if kk in out[k] and vv is not None})
        else:
            out[k] = v
    out["enabled"] = bool(out["enabled"])
    out["writeback"] = bool(out["writeback"])
    out["clarify"] = bool(out["clarify"])
    out["download_attachments"] = bool(out["download_attachments"])
    out["label"] = str(out["label"] or "").strip()
    kw = str(out["keyword"] or "").strip()
    out["keyword"] = kw if not kw or kw.startswith("@") else "@" + kw
    out["bot_user"] = str(out["bot_user"] or "").strip()
    out["projects"] = _norm_projects(out["projects"])
    out["allowed_authors"] = _norm_projects(out["allowed_authors"])
    pm = out["project_map"] if isinstance(out["project_map"], dict) else {}
    out["project_map"] = {str(k).strip(): str(v).strip()
                          for k, v in pm.items() if str(k).strip() and str(v).strip()}
    try:
        iv = int(out["interval_s"])
    except (TypeError, ValueError):
        iv = DEFAULTS["interval_s"]
    out["interval_s"] = max(_MIN_INTERVAL_S, min(_MAX_INTERVAL_S, iv))
    out["transitions"]["enabled"] = bool(out["transitions"].get("enabled"))
    out["webhook_secret"] = str(out["webhook_secret"] or "")
    return out


def get(source: str) -> dict:
    """The effective settings for ``source`` (defaults filled in)."""
    if source not in SOURCES:
        raise ValueError(f"unknown trigger source {source!r}")
    return _norm(_stored().get(source) or {})


def active(source: str) -> bool:
    """Enabled in Settings, not globally off, and something allowlisted."""
    if not globally_enabled():
        return False
    cfg = get(source)
    return cfg["enabled"] and bool(cfg["projects"])


def public(source: str) -> dict:
    """Settings for the UI: secrets replaced by ``has_<name>``."""
    cfg = get(source)
    for f in SECRET_FIELDS:
        cfg[f"has_{f}"] = bool(cfg.pop(f, ""))
    return cfg


def update(source: str, patch: dict) -> dict:
    """Merge ``patch`` into ``source``'s settings. An empty / omitted secret
    keeps the stored one (re-saving the form must not wipe it)."""
    if source not in SOURCES:
        raise ValueError(f"unknown trigger source {source!r}")
    from aiforge_core.config import integrations
    all_cfg = dict(_stored())
    cur = dict(all_cfg.get(source) or {})
    for k, v in (patch or {}).items():
        if k not in DEFAULTS or v is None:
            continue
        if k in SECRET_FIELDS and not str(v).strip():
            continue
        if k == "transitions" and isinstance(v, dict):
            t = dict(cur.get("transitions") or {})
            t.update(v)
            cur[k] = t
            continue
        cur[k] = v.strip() if isinstance(v, str) and k in SECRET_FIELDS else v
    all_cfg[source] = _norm(cur)
    integrations.set_(_KEY, {source: all_cfg[source]})
    return public(source)


__all__ = ["DEFAULTS", "SECRET_FIELDS", "globally_enabled", "get", "active",
           "public", "update"]
