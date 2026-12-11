"""Babysitter knobs — all env, read on every call so a test or an operator
change takes effect without a restart."""
from __future__ import annotations

import os


def _flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.environ.get(name, str(default)))
    except ValueError:
        v = default
    return max(lo, min(hi, v))


def enabled() -> bool:
    """AIFORGE_PR_BABYSIT (default ON). Only ever acts on PRs AIForge opened:
    the watch list is tickets carrying ``metadata.babysit``, which only the
    ticket runner and the chat PR tools write."""
    return _flag("AIFORGE_PR_BABYSIT", "1")


def chats_enabled() -> bool:
    """AIFORGE_PR_BABYSIT_CHATS (default ON): a PR/MR a chat opens gets a
    tracking ticket so it is babysat too."""
    return enabled() and _flag("AIFORGE_PR_BABYSIT_CHATS", "1")


def interval_s() -> int:
    """AIFORGE_PR_BABYSIT_INTERVAL_S (default 120, 30..3600)."""
    return _int("AIFORGE_PR_BABYSIT_INTERVAL_S", 120, 30, 3600)


def max_attempts() -> int:
    """AIFORGE_PR_BABYSIT_MAX_ATTEMPTS (default 5, 1..50) per PR."""
    return _int("AIFORGE_PR_BABYSIT_MAX_ATTEMPTS", 5, 1, 50)


def auto_merge() -> bool:
    """AIFORGE_PR_BABYSIT_AUTO_MERGE (default OFF): merge once green+approved."""
    return _flag("AIFORGE_PR_BABYSIT_AUTO_MERGE", "0")


def require_approval() -> bool:
    """AIFORGE_PR_BABYSIT_REQUIRE_APPROVAL (default ON): "ready" needs an
    approving review, not just green CI."""
    return _flag("AIFORGE_PR_BABYSIT_REQUIRE_APPROVAL", "1")


def log_tail() -> int:
    """AIFORGE_PR_BABYSIT_LOG_TAIL (default 4000 chars) of each failing job."""
    return _int("AIFORGE_PR_BABYSIT_LOG_TAIL", 4000, 200, 50_000)


def max_errors() -> int:
    """AIFORGE_PR_BABYSIT_MAX_ERRORS (default 30): consecutive failed reads of
    the PR before the watcher gives up on it (deleted repo, revoked token)."""
    return _int("AIFORGE_PR_BABYSIT_MAX_ERRORS", 30, 1, 10_000)


def allowed_authors() -> "frozenset[str]":
    """AIFORGE_PR_BABYSIT_ALLOWED_AUTHORS (comma list, default empty): extra
    forge usernames whose PR comments the babysitter acts on, on top of the
    forge's own trusted roles (GitHub owner/collaborator, or an org member
    with write on the repo; GitLab developer and above). Compared case-insensitively, a leading ``@`` ignored."""
    raw = os.environ.get("AIFORGE_PR_BABYSIT_ALLOWED_AUTHORS", "")
    return frozenset(a.strip().lstrip("@").lower() for a in raw.split(",")
                     if a.strip().lstrip("@"))


__all__ = ["enabled", "allowed_authors", "chats_enabled", "interval_s", "max_attempts",
           "auto_merge", "require_approval", "log_tail", "max_errors"]
