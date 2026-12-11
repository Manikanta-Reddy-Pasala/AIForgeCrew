"""What the babysitter DOES: the fix-run briefs, the local merge of the base
branch into the PR head, and the PR comments it writes."""
from __future__ import annotations

import logging
import os
import subprocess

from ._forge import MARKER

log = logging.getLogger("aiforge.pr_babysit")

_COMMENT_CAP = 1500


# ─── fix-run briefs ─────────────────────────────────────────────────────

def ci_brief(pr_url: str, sha: str, failed: list[dict]) -> str:
    lines = [f"CI failed on the open PR {pr_url} at commit {sha[:12]}.",
             "Fix the code so the failing job(s) below pass. Do not delete, "
             "skip or weaken tests to get green; if a test is genuinely wrong, "
             "fix the test and say why in the commit message.", ""]
    for f in failed:
        lines.append(f"### Failing job: {f.get('name')}")
        if f.get("url"):
            lines.append(f"Job: {f['url']}")
        tail = (f.get("log_tail") or "").strip()
        if tail:
            lines += ["Log (tail):", "```", tail, "```"]
        else:
            lines.append("(no log could be read for this job)")
        lines.append("")
    return "\n".join(lines).strip()


def review_brief(pr_url: str, comments: list[dict]) -> str:
    lines = [f"A reviewer left feedback on the open PR {pr_url}.",
             "Address each comment below with a code change on this branch. "
             "If a comment needs no change (a question, or already handled), "
             "leave the code for it as it is.", ""]
    for c in comments:
        where = ""
        if c.get("path"):
            where = f" on `{c['path']}`" + (f" line {c['line']}" if c.get("line") else "")
        state = " (requested changes)" if c.get("review_state") == "CHANGES_REQUESTED" else ""
        lines.append(f"- @{c.get('author', '?')}{where}{state}:")
        body = (c.get("body") or "").strip()[:_COMMENT_CAP]
        lines += ["  " + ln for ln in body.splitlines()] or ["  (empty)"]
    return "\n".join(lines).strip()


def conflict_brief(pr_url: str, base: str, files: list[str]) -> str:
    listed = "\n".join(f"- {f}" for f in files[:50]) or "- (git did not list them)"
    return (f"The open PR {pr_url} has a merge conflict with its base branch "
            f"`{base}`.\nRun `git fetch origin && git merge origin/{base}`, "
            f"resolve the conflicts keeping the intent of BOTH sides, make sure "
            f"it builds/tests, and commit the merge.\nConflicting files:\n{listed}")


# ─── PR comments ───────────────────────────────────────────────────────

def reply_text(commits: list[str]) -> str:
    if commits:
        listed = "\n".join(f"- {c}" for c in commits[:10])
        return f"{MARKER}\nAddressed by AIForge in:\n{listed}"
    return (f"{MARKER}\nAIForge looked at this and made no code change for it "
            f"(no new commit). A person may need to follow up.")


def give_up_text(reason: str, attempts: int, cap: int, ident: str) -> str:
    return (f"{MARKER}\n**AIForge stopped working on this PR**: {reason}\n\n"
            f"Fix attempts used: {attempts}/{cap}. Ticket {ident} is now "
            f"`blocked`; a person needs to take it from here.")


# ─── local merge of the base branch ────────────────────────────────────

def _git(args: list[str], cwd: str, timeout: int = 120) -> "tuple[int, str, str]":
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)
    return p.returncode, p.stdout or "", p.stderr or ""


def _identity(cwd: str) -> list[str]:
    """``-c user.name/email`` when the repo has no identity, so the merge
    commit can be made on a fresh box."""
    rc, out, _ = _git(["config", "user.email"], cwd)
    if rc == 0 and out.strip():
        return []
    return ["-c", "user.name=AIForge", "-c", "user.email=aiforge@localhost"]


def merge_base_in(worktree: str, head_branch: str, base_branch: str) -> dict:
    """Merge ``origin/<base>`` into the PR head inside ``worktree`` and push.

    Detached HEAD on purpose: the PR branch may be checked out elsewhere (a
    chat's own checkout), and git refuses a second checkout of a branch.

    ``{ok: True, pushed: True, sha}`` on a clean merge,
    ``{ok: False, conflict_files: [...]}`` when a person/agent must resolve it,
    ``{ok: False, error}`` on any other failure. The worktree is left clean.
    """
    steps = [["fetch", "origin"],
             ["checkout", "--detach", "-f", f"origin/{head_branch}"]]
    for s in steps:
        rc, _, err = _git(s, worktree)
        if rc != 0:
            return {"ok": False, "error": f"git {s[0]}: {err.strip()[:200]}"}
    rc, out, err = _git([*_identity(worktree), "merge", "--no-edit",
                         f"origin/{base_branch}"], worktree)
    if rc != 0:
        _, files, _ = _git(["diff", "--name-only", "--diff-filter=U"], worktree)
        _git(["merge", "--abort"], worktree)
        names = [f for f in files.splitlines() if f.strip()]
        if names or "conflict" in (out + err).lower():
            return {"ok": False, "conflict_files": names}
        return {"ok": False, "error": f"git merge: {(err or out).strip()[:200]}"}
    rc, _, err = _git(["push", "origin", f"HEAD:refs/heads/{head_branch}"],
                      worktree)
    if rc != 0:
        return {"ok": False, "error": f"git push: {err.strip()[:200]}"}
    _, sha, _ = _git(["rev-parse", "HEAD"], worktree)
    return {"ok": True, "pushed": True, "sha": sha.strip()}


def default_merge_base(ticket, bs: dict) -> dict:
    """Merge the base into the PR head in the ticket's worktree, holding the
    worktree lock the runner uses. No worktree / lock busy → hand to a fix
    run (which builds the worktree from the PR head)."""
    from aiforge_core.runtime.workspace import _root_ticket, worktree_path_for
    from aiforge_core.tickets.lease import worktree_lock
    path = worktree_path_for(ticket)
    if not path or not os.path.isdir(path):
        return {"ok": False, "error": "no_worktree"}
    try:
        root = _root_ticket(ticket).identifier
    except Exception:  # noqa: BLE001
        root = ticket.identifier
    with worktree_lock(root) as held:
        if not held:
            return {"ok": False, "error": "worktree_busy"}
        return merge_base_in(path, bs.get("head_branch") or "",
                             bs.get("base_branch") or "")


__all__ = ["ci_brief", "review_brief", "conflict_brief", "reply_text",
           "give_up_text", "merge_base_in", "default_merge_base"]
