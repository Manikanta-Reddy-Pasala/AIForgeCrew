"""One babysit pass over one ticket's PR — the decision table.

Order per pass (at most ONE action, so a fix run addresses one cause):

1. ticket cancelled → stop; fix run queued/running → wait (no forge calls)
2. PR merged → ticket done; PR closed → stop
3. a fix run just finished → reply on the threads it addressed
4. merge conflict → merge base locally and push, else a fix run
5. new human comments → a fix run, replies afterwards
6. CI red → a fix run with the failing jobs' log tails
7. green (+ approved unless not required) → ticket done, optional auto-merge

Bounds: ``max_attempts`` actions per PR; every cause has a key
(``ci:<job>:<sha>``, ``conflict:<sha>``, ``<kind>:<comment id>``) recorded
BEFORE acting, so the same cause is never retried twice. A cause that is
still there after its one attempt ends the watch (give up: PR comment +
ticket blocked).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable

from . import _actions, _config
from ._forge import forge_for
from ._state import (
    TERMINAL,
    attempts_left,
    bump_rev,
    handled,
    is_active,
    mark_handled,
    now_iso,
    record,
    ticket_lock,
)

log = logging.getLogger("aiforge.pr_babysit")

_RUNNING = ("todo", "in_progress")


def _store():
    from aiforge_core.tickets import store
    return store


@dataclass
class Deps:
    """Injection points; the defaults are the real forge / git / store."""
    forge_factory: Callable = field(default=forge_for)
    merge_base: Callable = field(default=_actions.default_merge_base)
    store: object = None

    def st(self):
        return self.store or _store()


@dataclass
class _Outcome:
    """What one pass decided: the record, the ticket status, extra metadata."""
    bs: dict
    status: "str | None" = None
    extra: dict = field(default_factory=dict)
    event: "str | None" = None


def _changed_since(t, cur) -> "str | None":
    """Why the stored ticket ``cur`` no longer matches the ``t`` this pass
    started from (None when it still does)."""
    if cur.status != t.status:
        return f"ticket status {t.status} -> {cur.status}"
    was = (t.metadata or {}).get("babysit") or {}
    now = (cur.metadata or {}).get("babysit") or {}
    for k in ("rev", "status", "pending"):
        if was.get(k) != now.get(k):
            return f"babysit {k} changed"
    return None


def _save(t, out: _Outcome, deps: Deps) -> bool:
    """Write the pass's result, unless the ticket was written by someone else
    (a follow-up requeue, a status change) while the pass ran: then the stale
    record is dropped and the next pass starts from the fresh one."""
    st = deps.st()
    with ticket_lock(t.id):
        cur = st.get(t.id)
        why = _changed_since(t, cur) if cur is not None else None
        if why:
            log.info("babysit: %s changed during the pass (%s); not saving",
                     getattr(t, "identifier", t.id), why)
            return False
        bump_rev(out.bs, (t.metadata or {}).get("babysit") or {})
        patch = {"babysit": out.bs, **out.extra}
        if out.status and out.status != t.status:
            st.update_status(t.id, out.status, role="pr_babysit", metadata_patch=patch)
        else:
            st.patch_fields(t.id, metadata_patch=patch)
    if out.event:
        try:
            st.add_event(t.id, "pr_babysit", "babysit", out.event,
                         {"kind": (out.bs.get("last_action") or {}).get("kind"),
                          "pr_url": out.bs.get("pr_url")})
        except Exception:  # noqa: BLE001 — the event is a nicety
            pass
    return True


def _finish(out: _Outcome, status: str, kind: str, detail: str,
            ticket_status: "str | None" = None) -> _Outcome:
    out.bs["status"] = status
    out.bs["pending"] = None
    record(out.bs, kind, detail)
    out.status = ticket_status
    out.event = detail
    out.extra["babysit_fix"] = None
    return out


def _give_up(t, out: _Outcome, forge, reason: str) -> _Outcome:
    bs = out.bs
    try:
        forge.post_comment(_actions.give_up_text(
            reason, int(bs.get("attempts") or 0),
            int(bs.get("max_attempts") or _config.max_attempts()), t.identifier))
    except Exception:  # noqa: BLE001
        log.warning("babysit give-up comment failed for %s", bs.get("pr_url"))
    bs["reason"] = reason
    out.extra["blocked_reason"] = f"PR babysit gave up: {reason}"[:400]
    return _finish(out, "gave_up", "gave_up", f"gave up: {reason}", "blocked")


def _start_fix(t, out: _Outcome, forge, *, cause: str, keys: list[str],
               brief: str, comments: "list[dict] | None" = None) -> _Outcome:
    """Queue the ticket for a fix run on the PR branch, if the budget allows."""
    bs = out.bs
    if attempts_left(bs) <= 0:
        return _give_up(t, out, forge,
                        f"{cause}: fix attempt limit ({bs.get('max_attempts')}) reached")
    mark_handled(bs, keys)
    bs["attempts"] = int(bs.get("attempts") or 0) + 1
    bs["status"] = "fixing"
    bs["pending"] = {
        "cause": cause, "keys": keys, "before_sha": bs.get("head_sha") or "",
        "at": now_iso(),
        "comments": [{k: c.get(k) for k in ("key", "kind", "id", "discussion",
                                             "author", "body", "path")}
                     for c in (comments or [])][:30],
    }
    record(bs, f"fix_{cause}", f"fix run {bs['attempts']}/{bs.get('max_attempts')} "
                               f"for {cause}: {', '.join(keys)[:300]}")
    out.status = "todo"
    out.extra.update({"babysit_fix": fix_meta(bs, cause, brief),
                      "retry_after": None})
    out.event = (bs.get("last_action") or {}).get("detail")
    return out


def fix_meta(bs: dict, cause: str, brief: str) -> dict:
    """``metadata.babysit_fix`` for a run that must commit ON TOP of the open
    PR's branch (workspace starts at its head, push is never forced)."""
    return {"cause": cause, "brief": (brief or "")[:20000],
            "pr_url": bs.get("pr_url"),
            "head_branch": bs.get("head_branch") or "",
            "at": now_iso()}


def follow_up_patch(t, brief: str, *, cause: str = "follow_up",
                    forge_factory: "Callable | None" = None) -> "dict | None":
    """A person asked for more work on a ticket whose PR is being babysat.

    Returns the metadata patch that turns the requeued run into a PR
    follow-up (same shape as a babysitter fix run, so the run starts from the
    PR head and pushes onto it instead of resetting the ticket branch and
    rewriting the open PR), or None when the babysitter is off, the ticket has
    no active babysit record, or the forge does not say the PR is open
    (merged/closed since the last pass, or unreadable): then the caller does a
    plain requeue. A human request does not spend the babysitter's fix
    budget."""
    if not _config.enabled():
        return None
    md = getattr(t, "metadata", None)
    cur = md.get("babysit") if isinstance(md, dict) else None
    if not is_active(cur) or not cur.get("pr_url"):
        return None
    try:
        forge = (forge_factory or forge_for)(cur["pr_url"])
        st = forge.state() if forge is not None else None
    except Exception as exc:  # noqa: BLE001 — unreadable PR: plain requeue
        log.info("babysit follow-up: cannot read %s: %s", cur.get("pr_url"), exc)
        return None
    if not isinstance(st, dict) or not st.get("ok") or st.get("state") != "open":
        return None
    bs = dict(cur)
    bump_rev(bs, cur)
    if not bs.get("head_branch"):
        bs["head_branch"] = getattr(t, "branch", "") or ""
    bs["status"] = "fixing"
    bs["pending"] = {"cause": cause, "keys": [],
                     "before_sha": bs.get("head_sha") or "", "at": now_iso(),
                     "comments": []}
    record(bs, f"fix_{cause}", f"follow-up run requested on the open PR "
                               f"({bs.get('pr_url')})")
    return {"babysit": bs, "babysit_fix": fix_meta(bs, cause, brief),
            "retry_after": None}


def _resolve_pending(out: _Outcome, forge) -> None:
    """A fix run finished: answer the comment threads it was for."""
    bs = out.bs
    pend = bs.get("pending") or {}
    before, after = pend.get("before_sha") or "", bs.get("head_sha") or ""
    changed = bool(after and after != before)
    commits = []
    if changed:
        try:
            commits = forge.commits_between(before, after) or [after[:8]]
        except Exception:  # noqa: BLE001
            commits = [after[:8]]
    if pend.get("cause") == "review":
        body = _actions.reply_text(commits)
        for c in pend.get("comments") or []:
            try:
                forge.reply(c, body)
            except Exception:  # noqa: BLE001
                log.warning("babysit reply failed on %s", c.get("key"))
    record(bs, "fix_done",
           f"fix run for {pend.get('cause')} "
           + (f"pushed {len(commits)} commit(s), head {after[:8]}" if changed
              else "made no new commit"))
    bs["pending"] = None
    bs["status"] = "watching"
    out.extra["babysit_fix"] = None
    out.event = (bs.get("last_action") or {}).get("detail")


def _conflict(t, out: _Outcome, forge, deps: Deps) -> _Outcome:
    bs = out.bs
    key = f"conflict:{bs.get('head_sha')}"
    if handled(bs, key):
        return _give_up(t, out, forge, "merge conflict with "
                        f"`{bs.get('base_branch')}` is still there after a fix attempt")
    if attempts_left(bs) <= 0:
        return _give_up(t, out, forge, "merge conflict: fix attempt limit reached")
    try:
        res = deps.merge_base(t, bs) or {}
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": str(exc)[:200]}
    if res.get("error") == "worktree_busy":
        record(bs, "wait", "conflict: worktree busy, retrying next pass")
        return out
    if res.get("ok") and res.get("pushed"):
        mark_handled(bs, [key])
        bs["attempts"] = int(bs.get("attempts") or 0) + 1
        bs["status"] = "watching"
        record(bs, "merged_base", f"merged origin/{bs.get('base_branch')} into "
                                  f"the PR branch and pushed {str(res.get('sha'))[:8]}")
        out.event = (bs.get("last_action") or {}).get("detail")
        return out
    brief = _actions.conflict_brief(bs.get("pr_url") or "",
                                    bs.get("base_branch") or "",
                                    list(res.get("conflict_files") or []))
    return _start_fix(t, out, forge, cause="conflict", keys=[key], brief=brief)


def _ci(t, out: _Outcome, forge, ck: dict) -> "_Outcome | None":
    """None when CI needs nothing from us (green / none / pending)."""
    bs = out.bs
    if ck.get("status") != "red":
        return None
    failed = ck.get("failed") or []
    fresh = [f for f in failed if not handled(bs, f["key"])]
    if not fresh:
        names = ", ".join(f.get("name", "?") for f in failed)[:200]
        return _give_up(t, out, forge, f"CI still failing ({names}) at "
                        f"{str(bs.get('head_sha'))[:8]} after a fix attempt")
    tail = _config.log_tail()
    for f in fresh:
        try:
            f["log_tail"] = forge.job_log_tail(f, tail)
        except Exception:  # noqa: BLE001
            f["log_tail"] = ""
    brief = _actions.ci_brief(bs.get("pr_url") or "", bs.get("head_sha") or "",
                              fresh)
    return _start_fix(t, out, forge, cause="ci", keys=[f["key"] for f in fresh],
                      brief=brief)


def _ready(t, out: _Outcome, forge, st: dict) -> _Outcome:
    bs = out.bs
    ok = (not st.get("changes_requested")) and (
        st.get("approved") or not _config.require_approval())
    if not ok:
        if bs.get("status") == "ready":
            out.status = "in_review"    # approval withdrawn since "done"
        bs["status"] = "watching"
        if (bs.get("last_action") or {}).get("kind") != "waiting_review":
            record(bs, "waiting_review", "CI green; waiting for an approving review")
        return out
    if _config.auto_merge():
        res = forge.merge() or {}
        if res.get("merged"):
            return _finish(out, "merged", "merged",
                           "green + approved: merged by AIForge", "done")
        record(bs, "merge_failed", f"auto-merge failed: {str(res.get('reason'))[:200]}")
    if bs.get("status") != "ready":
        bs["status"] = "ready"
        record(bs, "ready", "CI green and approved: ticket done")
        out.event = "PR is green and approved"
    out.status = "done"
    return out


def check_ticket(t, deps: "Deps | None" = None) -> "dict | None":
    """One pass over ticket ``t``. Returns the saved babysit record, or None
    when the ticket is not being babysat / nothing could be read."""
    deps = deps or Deps()
    bs = dict((t.metadata or {}).get("babysit") or {})
    if not bs or bs.get("status") in TERMINAL or not bs.get("pr_url"):
        return None
    out = _Outcome(bs=bs)
    if t.status == "cancelled":
        _finish(out, "stopped", "stopped", "ticket cancelled: stopped watching")
        _save(t, out, deps)
        return out.bs
    if t.status in _RUNNING:
        if bs.get("status") != "fixing" and bs.get("pending"):
            bs["status"] = "fixing"
            _save(t, out, deps)
        return out.bs if bs.get("pending") else None
    forge = deps.forge_factory(bs["pr_url"])
    if forge is None:
        _finish(out, "stopped", "stopped", f"unsupported PR url {bs['pr_url']}")
        _save(t, out, deps)
        return out.bs
    _pass(t, out, forge, deps)
    bs["checked_at"] = now_iso()
    _save(t, out, deps)
    return out.bs


def _pass(t, out: _Outcome, forge, deps: Deps) -> None:
    bs = out.bs
    st = forge.state()
    if not st.get("ok"):
        bs["errors"] = int(bs.get("errors") or 0) + 1
        record(bs, "read_error", f"could not read the PR: {st.get('error')}")
        if bs["errors"] >= _config.max_errors():
            _finish(out, "stopped", "stopped",
                    f"stopped after {bs['errors']} failed reads of the PR")
        return
    bs["errors"] = 0
    for k in ("head_sha", "base_branch", "conflict", "approved"):
        bs[k] = st.get(k)
    if st.get("head_branch"):
        bs["head_branch"] = st["head_branch"]
    if st.get("state") == "merged":
        _finish(out, "merged", "merged", "PR merged: ticket done", "done")
        return
    if st.get("state") == "closed":
        _finish(out, "closed", "closed", "PR closed without merge: stopped watching")
        return
    if bs.get("pending"):
        _resolve_pending(out, forge)
    if st.get("conflict"):
        _conflict(t, out, forge, deps)
        return
    fresh = [c for c in (forge.comments() or []) if not handled(bs, c["key"])]
    if fresh:
        brief = _actions.review_brief(bs.get("pr_url") or "", fresh)
        _start_fix(t, out, forge, cause="review",
                   keys=[c["key"] for c in fresh], brief=brief, comments=fresh)
        return
    ck = forge.checks(bs.get("head_sha") or "")
    if not ck.get("ok"):
        record(bs, "read_error", f"could not read CI: {ck.get('error')}")
        return
    prev_ci = bs.get("ci")
    bs["ci"] = ck.get("status")
    if _ci(t, out, forge, ck) is not None:
        return
    # "none" (no CI at all) counts as green only when the previous pass saw
    # none too: right after a push the checks may simply not be registered yet.
    if ck.get("status") == "green" or (ck.get("status") == "none"
                                       and prev_ci == "none"):
        _ready(t, out, forge, st)
    elif bs.get("status") == "ready":
        bs["status"] = "watching"       # new commits: CI running again
        out.status = "in_review"


__all__ = ["Deps", "check_ticket", "fix_meta", "follow_up_patch"]
