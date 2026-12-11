"""The babysit record kept on the ticket (``metadata.babysit``) and the small
pure helpers that edit it. Pure: no I/O, so the bounds/dedupe rules are
testable on a dict."""
from __future__ import annotations

from datetime import datetime, timezone

from . import _config
from ._forge import forge_kind, pr_key

# Watching states (the watcher keeps polling) vs. finished ones (never again).
ACTIVE = ("watching", "fixing", "ready")
TERMINAL = ("merged", "closed", "gave_up", "stopped")

_HANDLED_CAP = 500
_HISTORY_CAP = 25


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def initial_state(pr_url: str, *, source: str = "ticket",
                  head_branch: str = "") -> dict:
    return {
        "v": 1,
        "status": "watching",
        "pr_url": pr_url,
        "pr_key": pr_key(pr_url),
        "forge": forge_kind(pr_url),
        "source": source,
        "attempts": 0,
        "max_attempts": _config.max_attempts(),
        "handled": [],
        "pending": None,
        "head_sha": "",
        "head_branch": head_branch,
        "base_branch": "",
        "ci": "",
        "approved": False,
        "conflict": None,
        "errors": 0,
        "last_action": {"kind": "registered", "detail": f"watching {pr_url}",
                        "at": now_iso()},
        "history": [],
        "checked_at": None,
        "reason": "",
    }


def is_active(bs: "dict | None") -> bool:
    return isinstance(bs, dict) and bs.get("status") in ACTIVE


def record(bs: dict, kind: str, detail: str) -> None:
    """Set last_action and append it to the bounded history."""
    act = {"kind": kind, "detail": (detail or "")[:500], "at": now_iso()}
    bs["last_action"] = act
    hist = list(bs.get("history") or [])
    hist.append(act)
    bs["history"] = hist[-_HISTORY_CAP:]


def handled(bs: dict, key: str) -> bool:
    return key in (bs.get("handled") or [])


def mark_handled(bs: dict, keys) -> None:
    cur = list(bs.get("handled") or [])
    for k in keys:
        if k not in cur:
            cur.append(k)
    bs["handled"] = cur[-_HANDLED_CAP:]


def attempts_left(bs: dict) -> int:
    cap = int(bs.get("max_attempts") or _config.max_attempts())
    return max(0, cap - int(bs.get("attempts") or 0))


__all__ = ["ACTIVE", "TERMINAL", "initial_state", "is_active", "record",
           "handled", "mark_handled", "attempts_left", "now_iso"]
