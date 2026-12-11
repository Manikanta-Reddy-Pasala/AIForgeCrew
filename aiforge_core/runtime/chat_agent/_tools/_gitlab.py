from __future__ import annotations

import subprocess


def _t_gitlab_search(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import gitlab
    return gitlab.gitlab_search(args, cwd)


def _t_gitlab_read(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import gitlab
    return gitlab.gitlab_read(args, cwd)


def _t_gitlab_create(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import gitlab
    return gitlab.gitlab_create(args, cwd)


def _t_gitlab_update(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import gitlab
    return gitlab.gitlab_update(args, cwd)


def _t_gitlab_comment(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import gitlab
    return gitlab.gitlab_comment(args, cwd)


def _babysit(out: dict, cwd: str, head: str, title: str) -> dict:
    """A PR/MR this chat opened is handed to the PR babysitter (a tracking
    ticket; runtime/pr_babysit). Never changes the tool's result except to
    name that ticket."""
    if not (isinstance(out, dict) and out.get("ok") and out.get("url")):
        return out
    try:
        from aiforge_core.runtime import chat_cancel, pr_babysit
        try:
            sid = chat_cancel.active()
        except Exception:  # noqa: BLE001
            sid = None
        ident = pr_babysit.register_chat_pr(
            str(out["url"]).strip().splitlines()[-1], cwd=cwd,
            head_branch=head, title=title, session_id=sid)
        if ident:
            out["babysit_ticket"] = ident
    except Exception:  # noqa: BLE001
        pass
    return out


def _t_gitlab_mr_create(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import gitlab
    out = gitlab.gitlab_mr_create(args, cwd)
    return _babysit(out, cwd, str(args.get("source_branch") or args.get("source") or ""),
                    str(args.get("title") or ""))


def _t_gitlab_mr_comment(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import gitlab
    return gitlab.gitlab_mr_comment(args, cwd)


def _t_gitlab_pipelines(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import gitlab
    return gitlab.gitlab_pipelines(args, cwd)


def _t_gitlab_pipeline(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import gitlab
    return gitlab.gitlab_pipeline(args, cwd)


def _t_gitlab_pipeline_watch(args: dict, cwd: str) -> dict:
    """In a chat, watch in the background so the turn is not held.

    The in-turn function (pipeline / doer, or ``inline``) keeps its 1-second
    slices and only-replace behaviour."""
    from aiforge_core.runtime import chat_cancel
    try:
        sid = chat_cancel.active()
    except Exception:  # noqa: BLE001
        sid = None
    if sid is not None and not (args or {}).get("inline"):
        from aiforge_core.runtime import bg_work
        return bg_work.start_gitlab(int(sid), cwd, args or {})
    from aiforge_core.runtime.tools import gitlab
    return gitlab.gitlab_pipeline_watch(args, cwd)


def _t_github_pr(args: dict, cwd: str) -> dict:
    """Open a GitHub pull request from the current branch via the ``gh`` CLI.
    Args: title (req), body, base (default 'main'), head (default current
    branch), draft. Requires gh installed + authenticated in the repo."""
    if not args.get("title"):
        return {"ok": False, "error": "missing 'title'"}
    import shutil
    if not shutil.which("gh"):
        return {"ok": False, "error": "gh_not_installed",
                "hint": "install the GitHub CLI (gh) + `gh auth login`"}
    cmd = ["gh", "pr", "create", "--title", str(args["title"]),
           "--body", str(args.get("body") or "")]
    cmd += ["--base", str(args.get("base") or "main")]
    if args.get("head"):
        cmd += ["--head", str(args["head"])]
    if args.get("draft"):
        cmd += ["--draft"]
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=60)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    out = (p.stdout or "").strip()
    if p.returncode != 0:
        return {"ok": False, "error": (p.stderr or out or "gh failed").strip()[:800]}
    return _babysit({"ok": True, "url": out,
                     "written": {"title": args.get("title"),
                                 "base": args.get("base") or "main"}},
                    cwd, str(args.get("head") or ""), str(args.get("title") or ""))
