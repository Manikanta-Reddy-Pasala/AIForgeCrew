"""PR babysitter ("agent merge"): keep a PR/MR AIForge opened moving until it
is mergeable.

After the ticket runner (or a chat) opens a GitHub PR / GitLab MR, the ticket
carries ``metadata.babysit`` and a periodic pass (``tick``) keeps it moving:

* CI failed           → fix run on the same branch with the failing job's log tail
* new review comment  → fix run addressing it, then a reply on the thread
* conflict with base  → merge the base in the worktree and push, else a fix run
* green + approved    → ticket done (auto-merge only with
                        AIFORGE_PR_BABYSIT_AUTO_MERGE=1)

A "fix run" is the normal ticket run: the ticket goes back to ``todo`` with
``metadata.babysit_fix`` (the brief); the runner claims it under its usual
lease + worktree lock, starts the worktree from the PR head
(``workspace._pr_head_base``), pushes onto the PR branch and never opens a
second PR (``git_pr.commit_push_open_pr``).

Bounded (``max_attempts`` per PR, one try per cause key), polling based (works
behind a firewall), and it only ever touches PRs whose ticket it registered.
The older PR-comment timer (``pr_comments_loop``) skips PRs tracked here, and
``ci_feedback`` still grades CI once right after the PR opens.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading

from . import _config
from ._config import enabled
from ._forge import forge_for, forge_kind, pr_key
from ._state import ACTIVE, TERMINAL, initial_state, is_active, ticket_lock
from ._watch import Deps, check_ticket, follow_up_patch

log = logging.getLogger("aiforge.pr_babysit")

_TICK_LOCK = threading.Lock()
_WATCH_STATUSES = ["todo", "in_progress", "in_review", "qa", "done", "blocked",
                   "cancelled"]
_NEVER = "9999-12-31T00:00:00.000000Z"


def _store():
    from aiforge_core.tickets import store
    return store


# ─── the ticket runner's hook ──────────────────────────────────────────

def after_run(ticket, status: str, pr_meta: dict, patch: dict) -> "tuple[str, dict]":
    """Called by the runner before it writes the run's final status.

    A run that opened (or, for a follow-up, pushed to) a PR keeps the ticket in
    ``in_review`` instead of ``done`` while the babysitter watches: "done" is
    for when the PR is green + approved (or merged). A fresh PR gets a new
    babysit record; a follow-up run keeps the existing one (attempts, dedupe).
    """
    if not enabled():
        return status, patch
    url = (pr_meta or {}).get("pr_url") or ""
    if not url or not forge_kind(url) or (pr_meta or {}).get("pr_merged"):
        return status, patch
    md = getattr(ticket, "metadata", None)
    cur = md.get("babysit") if isinstance(md, dict) else None
    keep = is_active(cur) and cur.get("pr_url") == url
    if not keep:
        patch = {**patch, "babysit": initial_state(
            url, source="ticket", head_branch=getattr(ticket, "branch", "") or "")}
    if status == "done":
        status = "in_review"
    return status, patch


def holds_merge(ticket) -> bool:
    """True on a babysitter follow-up run: only the babysitter merges then
    (and only with AIFORGE_PR_BABYSIT_AUTO_MERGE=1)."""
    md = getattr(ticket, "metadata", None)
    fix = md.get("babysit_fix") if isinstance(md, dict) else None
    return isinstance(fix, dict) and bool(fix) and enabled()


# ─── PRs opened from a chat ────────────────────────────────────────────

def _git_out(args: list[str], cwd: str) -> str:
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                           text=True, timeout=20)
    except Exception:  # noqa: BLE001
        return ""
    return (p.stdout or "").strip() if p.returncode == 0 else ""


def _repo_of(cwd: "str | None") -> "tuple[str, str]":
    """(main repo dir, current branch) for a chat checkout or worktree."""
    if not cwd or not os.path.isdir(cwd):
        return "", ""
    common = _git_out(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd)
    repo = os.path.dirname(common.rstrip("/")) if common else _git_out(
        ["rev-parse", "--show-toplevel"], cwd)
    return repo, _git_out(["rev-parse", "--abbrev-ref", "HEAD"], cwd)


def find_ticket_for(url: str):
    """The ticket already tracking this PR, or None."""
    key = pr_key(url)
    if not key:
        return None
    for row in _store().list_tickets(statuses=_WATCH_STATUSES, limit=2000):
        bs = (row.get("metadata") or {}).get("babysit") or {}
        if bs.get("pr_key") == key or bs.get("pr_url") == url:
            return row
    return None


def register_chat_pr(url: str, *, cwd: "str | None" = None,
                     head_branch: str = "", title: str = "",
                     session_id: "str | None" = None) -> "str | None":
    """A chat opened ``url``: create an ``in_review`` tracking ticket so the
    babysitter watches it. Returns the ticket identifier, or None (disabled,
    not a PR url, already tracked, or any failure — never raises)."""
    if not _config.chats_enabled() or not forge_kind(url):
        return None
    try:
        if find_ticket_for(url) is not None:
            return None
        st = _store()
        repo, cur_branch = _repo_of(cwd)
        head = head_branch or (cur_branch if cur_branch != "HEAD" else "")
        ident = st.new_identifier()
        t = st.create(
            identifier=ident,
            title=f"PR follow-up: {(title or url)}"[:200],
            body=(f"AIForge opened {url} from a chat. This ticket tracks it: "
                  f"CI failures, review comments and merge conflicts on the PR "
                  f"are fixed by runs of this ticket."),
            project=os.path.basename(repo.rstrip("/")) if repo else None,
            # A branch of its own: the chat may still have the PR branch
            # checked out, and git refuses a second checkout of it. Fix runs
            # push this branch onto the PR's head branch.
            branch=f"aiforge/{ident}-pr",
            labels=["pr-babysit"],
            metadata={"pr_url": url, "source": "chat",
                      "chat_session": session_id or "",
                      "babysit": initial_state(url, source="chat",
                                               head_branch=head),
                      # not claimable until it is moved to in_review below
                      "retry_after": _NEVER},
        )
        st.update_status(t.id, "in_review", role="pr_babysit",
                         metadata_patch={"retry_after": None})
        log.info("babysit: chat PR %s tracked by %s", url, ident)
        return ident
    except Exception as exc:  # noqa: BLE001 — a chat tool must never fail on this
        log.warning("babysit: could not track chat PR %s: %s", url, exc)
        return None


# ─── the watcher ───────────────────────────────────────────────────────

def watched() -> list:
    """Tickets with an active babysit record (Ticket objects)."""
    st = _store()
    out = []
    for row in st.list_tickets(statuses=_WATCH_STATUSES, limit=2000):
        bs = (row.get("metadata") or {}).get("babysit")
        if is_active(bs):
            t = st.get(row["id"])
            if t is not None:
                out.append(t)
    return out


def tracked_pr_keys() -> set:
    """``owner/repo#N`` keys of every PR being babysat (for pr_comments_loop)."""
    if not enabled():
        return set()
    try:
        return {((t.metadata or {}).get("babysit") or {}).get("pr_key")
                for t in watched()} - {None, ""}
    except Exception:  # noqa: BLE001
        return set()


def tick(deps: "Deps | None" = None, *, only: "str | None" = None) -> dict:
    """One pass over every babysat PR (or just ticket ``only``). Never
    overlaps itself in this process; a busy call returns ``skipped``."""
    if not enabled():
        return {"ok": True, "enabled": False, "checked": 0}
    if not _TICK_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": "busy", "checked": 0}
    try:
        checked, acted = 0, []
        for t in watched():
            if only and only not in (t.identifier, str(t.id)):
                continue
            before = ((t.metadata or {}).get("babysit") or {}).get("last_action")
            try:
                bs = check_ticket(t, deps)
            except Exception as exc:  # noqa: BLE001 — one PR never stops the rest
                log.warning("babysit: %s failed: %s", t.identifier, exc)
                continue
            checked += 1
            if bs and bs.get("last_action") != before:
                acted.append({"ticket": t.identifier,
                              "action": (bs.get("last_action") or {}).get("kind"),
                              "status": bs.get("status")})
        return {"ok": True, "checked": checked, "acted": acted}
    finally:
        _TICK_LOCK.release()


def get_state(identifier: str) -> "dict | None":
    t = _store().get(identifier)
    if t is None:
        return None
    return {"identifier": t.identifier, "ticket_status": t.status,
            "enabled": enabled(),
            "babysit": (t.metadata or {}).get("babysit"),
            "fix": (t.metadata or {}).get("babysit_fix")}


def start() -> None:
    """Register the periodic pass (API process startup)."""
    if not enabled():
        log.info("babysit: disabled (AIFORGE_PR_BABYSIT=0)")
        return
    from aiforge_core.runtime import periodic
    periodic.register("pr-babysit", tick, every_s=_config.interval_s(),
                      debounce_s=15.0)


__all__ = ["enabled", "after_run", "follow_up_patch", "holds_merge", "register_chat_pr",
           "find_ticket_for", "watched", "tracked_pr_keys", "tick",
           "get_state", "start", "check_ticket", "Deps", "initial_state",
           "forge_for", "ticket_lock", "ACTIVE", "TERMINAL"]
