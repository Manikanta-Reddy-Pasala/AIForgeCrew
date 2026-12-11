"""The forge layer of the PR babysitter: one small read/write surface over a
GitHub pull request (``gh`` CLI) and a GitLab merge request (REST v4 through
``tools.gitlab._request``).

Both adapters return the SAME normalised shapes so the watcher never branches
on the forge:

* ``state()``    -> ``{ok, state: open|closed|merged, head_sha, head_branch,
                       base_branch, conflict: bool|None, approved: bool,
                       changes_requested: bool}``
* ``checks(sha)`` -> ``{ok, status: green|red|pending|none|unknown,
                       failed: [{key, name, id, url}]}``
* ``job_log_tail(job, tail)`` -> str
* ``comments()`` -> ``[{key, kind, id, author, body, path, line, reply}]``
  (trusted human comments only: bots, system notes, AIForge's own markers and
  authors without write access are dropped — see ``_trusted_*``)
* ``post_comment(body)`` / ``reply(comment, body)`` / ``merge()`` /
  ``commits_between(a, b)``

Every call is injectable (``runner`` for gh, ``request`` for GitLab) so tests
fake the transport; nothing here ever raises into the watcher.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import threading
import urllib.parse
from typing import Callable

from . import _config

log = logging.getLogger("aiforge.pr_babysit")

# Marker on every comment AIForge writes, so its own posts never read as a
# review comment to act on. The reviewer / auto-rollback bodies start with
# their own ``**aiforge:…**`` tag.
MARKER = "<!-- aiforge:babysit -->"
_OWN_PREFIXES = ("**aiforge:", MARKER, "<!-- aiforge:")

_GH_RE = re.compile(r"^https?://([^/]+)/([^/]+)/([^/]+)/pull/(\d+)")
_GL_RE = re.compile(r"^https?://([^/]+)/(.+?)/-/merge_requests/(\d+)")

_GH_RED = {"failure", "timed_out", "cancelled", "action_required",
           "startup_failure", "error"}
_GH_GREEN = {"success", "neutral", "skipped"}

# Who may steer a fix run. A PR comment becomes part of an agent prompt that
# commits and pushes, so only people who could push themselves count:
# GitHub ``author_association`` (present on issue comments, review comments
# and reviews) and GitLab project access level >= Developer (30). GitHub
# ``MEMBER`` only means "member of the org" and ``COLLABORATOR`` may be a
# read-only outside collaborator, so both are checked against the repo
# permission API.
_GH_TRUSTED = frozenset({"OWNER"})
_GH_CHECK_PERMISSION = frozenset({"MEMBER", "COLLABORATOR"})
_GH_WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})
_GL_MIN_ACCESS = 30

# Untrusted comments are seen again on every pass: say so once per process.
_IGNORED_CAP = 10_000
_IGNORED_SEEN: "set[str]" = set()
_IGNORED_LOCK = threading.Lock()


def _log_ignored(key: str, msg: str, *args) -> None:
    """INFO the first time this process ignores ``key``, DEBUG after that.
    The seen-set is bounded: when full it is cleared (a repeat line, never
    unbounded memory)."""
    with _IGNORED_LOCK:
        first = key not in _IGNORED_SEEN
        if first:
            if len(_IGNORED_SEEN) >= _IGNORED_CAP:
                _IGNORED_SEEN.clear()
            _IGNORED_SEEN.add(key)
    log.log(logging.INFO if first else logging.DEBUG, msg, *args)


def _allowlisted(login: str) -> bool:
    return bool(login) and login.lstrip("@").lower() in _config.allowed_authors()


def is_own_comment(body: str) -> bool:
    text = (body or "").lstrip()
    return any(text.startswith(p) for p in _OWN_PREFIXES) or MARKER in text


def pr_key(url: str) -> str:
    """``owner/repo#N`` (GitHub) or ``group/proj!N`` (GitLab), "" if neither."""
    m = _GH_RE.match(url or "")
    if m:
        return f"{m.group(2)}/{m.group(3)}#{m.group(4)}"
    m = _GL_RE.match(url or "")
    if m:
        return f"{m.group(2)}!{m.group(3)}"
    return ""


def forge_kind(url: str) -> str:
    if _GL_RE.match(url or ""):
        return "gitlab"
    if _GH_RE.match(url or ""):
        return "github"
    return ""


def _parse_json_stream(out: str):
    """``(data, err)``. ``gh api --paginate`` prints one JSON document per
    page ("[..][..]"); list pages are joined into one list."""
    text = (out or "").strip()
    if not text:
        return {}, ""
    dec = json.JSONDecoder()
    docs, i = [], 0
    try:
        while i < len(text):
            doc, end = dec.raw_decode(text, i)
            docs.append(doc)
            i = end
            while i < len(text) and text[i].isspace():
                i += 1
    except json.JSONDecodeError:
        return None, "bad_json"
    if len(docs) == 1:
        return docs[0], ""
    if all(isinstance(d, list) for d in docs):
        return [x for d in docs for x in d], ""
    return docs[-1], ""


def _gh_default_runner(args: list[str]) -> "tuple[int, str, str]":
    if shutil.which("gh") is None:
        return 127, "", "gh_not_installed"
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True,
                           timeout=60)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)
    return p.returncode, p.stdout or "", p.stderr or ""


class GitHubForge:
    kind = "github"

    def __init__(self, url: str, runner: "Callable | None" = None) -> None:
        m = _GH_RE.match(url or "")
        if not m:
            raise ValueError(f"not a GitHub PR url: {url!r}")
        self.url = url
        self.host, self.owner, self.repo, self.num = (
            m.group(1), m.group(2), m.group(3), m.group(4))
        self._run = runner or _gh_default_runner
        self._can_write: dict = {}   # login -> may write? (one lookup per pass)

    # ── transport ─────────────────────────────────────────────────────
    def _api(self, path: str, *, method: str = "GET", fields: dict | None = None,
             raw: bool = False, paginate: bool = False):
        args = ["api"]
        if self.host not in ("github.com", "www.github.com"):
            args += ["--hostname", self.host]
        if method != "GET":
            args += ["-X", method]
        if paginate:
            args.append("--paginate")
        for k, v in (fields or {}).items():
            args += ["-f", f"{k}={v}"]
        args.append(path.lstrip("/"))
        rc, out, err = self._run(args)
        if rc != 0:
            return None, (err or out or f"gh rc={rc}").strip()[:300]
        if raw:
            return out, ""
        return _parse_json_stream(out)

    @property
    def _base(self) -> str:
        return f"repos/{self.owner}/{self.repo}"

    def _trusted(self, item: dict) -> bool:
        """OWNER or the env allowlist; a MEMBER (org member) or COLLABORATOR
        only with admin/maintain/write on this repo. A failed lookup is
        untrusted."""
        login = ((item.get("user") or {}).get("login") or "")
        assoc = str(item.get("author_association") or "").upper()
        if assoc in _GH_TRUSTED or _allowlisted(login):
            return True
        if assoc not in _GH_CHECK_PERMISSION or not login:
            return False
        if login not in self._can_write:
            body, _ = self._api(f"{self._base}/collaborators/"
                                f"{urllib.parse.quote(login, safe='')}/permission")
            perm = body.get("permission") if isinstance(body, dict) else None
            self._can_write[login] = str(perm or "").lower() in _GH_WRITE_PERMISSIONS
        return self._can_write[login]

    # ── reads ─────────────────────────────────────────────────────────
    def state(self) -> dict:
        pr, err = self._api(f"{self._base}/pulls/{self.num}")
        if not isinstance(pr, dict) or not pr:
            return {"ok": False, "error": err or "no_pr"}
        if pr.get("merged") or pr.get("merged_at"):
            st = "merged"
        else:
            st = "open" if pr.get("state") == "open" else "closed"
        mergeable = pr.get("mergeable")
        if mergeable is False or pr.get("mergeable_state") == "dirty":
            conflict = True
        elif mergeable is True:
            conflict = False
        else:
            conflict = None          # GitHub still computing it
        reviews, _ = self._api(f"{self._base}/pulls/{self.num}/reviews",
                               paginate=True)
        latest: dict = {}
        for r in reviews if isinstance(reviews, list) else []:
            who = ((r.get("user") or {}).get("login") or "")
            if not self._trusted(r):
                continue
            if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[who] = r.get("state")
        changes = any(s == "CHANGES_REQUESTED" for s in latest.values())
        approved = (not changes) and any(s == "APPROVED" for s in latest.values())
        return {"ok": True, "state": st,
                "head_sha": (pr.get("head") or {}).get("sha") or "",
                "head_branch": (pr.get("head") or {}).get("ref") or "",
                "base_branch": (pr.get("base") or {}).get("ref") or "",
                "conflict": conflict, "approved": approved,
                "changes_requested": changes}

    def checks(self, sha: str) -> dict:
        body, err = self._api(f"{self._base}/commits/{sha}/check-runs")
        if not isinstance(body, dict):
            return {"ok": False, "error": err or "no_checks"}
        runs = body.get("check_runs") or []
        items = []
        for r in runs:
            if r.get("status") != "completed":
                items.append(("pending", r.get("name") or "?", r.get("id"),
                              r.get("details_url") or "", r))
            else:
                items.append((r.get("conclusion") or "", r.get("name") or "?",
                              r.get("id"), r.get("details_url") or "", r))
        stat, _ = self._api(f"{self._base}/commits/{sha}/status")
        statuses = stat.get("statuses") or [] if isinstance(stat, dict) else []
        for s in statuses:
            state = s.get("state")
            concl = {"success": "success", "pending": "pending",
                     "failure": "failure", "error": "error"}.get(state, state)
            items.append((concl, s.get("context") or "?", None,
                          s.get("target_url") or "", s))
        return _aggregate(items, sha)

    def job_log_tail(self, job: dict, tail: int) -> str:
        jid = job.get("id")
        text = ""
        if jid:
            out, _ = self._api(f"{self._base}/actions/jobs/{jid}/logs", raw=True)
            text = out or ""
        if not text.strip():
            raw = job.get("raw") or {}
            o = raw.get("output") or {}
            text = "\n".join(x for x in (o.get("title"), o.get("summary"),
                                         o.get("text"), raw.get("description"))
                             if x)
        return _tail(text, tail)

    def comments(self) -> list[dict]:
        out: list[dict] = []
        issue, _ = self._api(f"{self._base}/issues/{self.num}/comments",
                             paginate=True)
        for c in issue if isinstance(issue, list) else []:
            out.append(self._comment("issue", c))
        inline, _ = self._api(f"{self._base}/pulls/{self.num}/comments",
                              paginate=True)
        for c in inline if isinstance(inline, list) else []:
            out.append(self._comment("inline", c))
        reviews, _ = self._api(f"{self._base}/pulls/{self.num}/reviews",
                               paginate=True)
        for r in reviews if isinstance(reviews, list) else []:
            if (r.get("body") or "").strip():
                out.append(self._comment("review", r))
        return [c for c in out if c is not None]

    def _comment(self, kind: str, c: dict) -> "dict | None":
        return _gh_comment(kind, c, self._trusted)

    def commits_between(self, a: str, b: str) -> list[str]:
        if not a or not b or a == b:
            return []
        body, _ = self._api(f"{self._base}/compare/{a}...{b}")
        rows = body.get("commits") or [] if isinstance(body, dict) else []
        out = []
        for c in rows[-20:]:
            msg = ((c.get("commit") or {}).get("message") or "").strip()
            subject = msg.splitlines()[0] if msg else ""
            out.append(f"{(c.get('sha') or '')[:8]} {subject}".strip())
        return out

    # ── writes ────────────────────────────────────────────────────────
    def post_comment(self, body: str) -> bool:
        res, _ = self._api(f"{self._base}/issues/{self.num}/comments",
                           method="POST", fields={"body": body})
        return res is not None

    def reply(self, comment: dict, body: str) -> bool:
        if comment.get("kind") == "inline" and comment.get("id"):
            res, _ = self._api(
                f"{self._base}/pulls/{self.num}/comments/{comment['id']}/replies",
                method="POST", fields={"body": body})
            if res is not None:
                return True
        quoted = _quote(comment)
        return self.post_comment(f"{quoted}\n\n{body}")

    def merge(self) -> dict:
        from aiforge_core.runtime.git_pr import merge_pr
        try:
            return merge_pr(self.url)
        except Exception as exc:  # noqa: BLE001
            return {"merged": False, "reason": str(exc)[:200]}


def _gh_comment(kind: str, c: dict, trusted: Callable[[dict], bool]) -> "dict | None":
    user = c.get("user") or {}
    body = c.get("body") or ""
    if user.get("type") == "Bot" or is_own_comment(body):
        return None
    if not trusted(c):
        _log_ignored(f"github:{kind}:{c.get('id')}",
                     "babysit: ignoring %s comment %s from untrusted author %r "
                     "(association %s)", kind, c.get("id"), user.get("login"),
                     c.get("author_association"))
        return None
    return {"key": f"{kind}:{c.get('id')}", "kind": kind, "id": c.get("id"),
            "author": user.get("login") or "?", "body": body,
            "path": c.get("path") or "", "line": c.get("line") or c.get("original_line"),
            "review_state": c.get("state") if kind == "review" else None}


def _quote(comment: dict) -> str:
    first = ((comment.get("body") or "").strip().splitlines() or [""])[0][:200]
    return f"{MARKER}\n> @{comment.get('author', '?')}: {first}"


def _tail(text: str, tail: int) -> str:
    text = text or ""
    try:
        from aiforge_core.runtime.tools.gitlab import _clean_log
        text = _clean_log(text)
    except Exception:  # noqa: BLE001
        pass
    return text[-tail:] if tail > 0 else text


def _aggregate(items: list, sha: str) -> dict:
    """items: (conclusion, name, id, url, raw). Red beats pending beats green
    for the ACTION (a red job is fixable now); status reports the whole."""
    if not items:
        return {"ok": True, "status": "none", "failed": [], "sha": sha}
    failed = []
    pending = False
    unknown = False
    for concl, name, jid, url, raw in items:
        c = (concl or "").lower()
        if c in _GH_RED or c == "failed":
            failed.append({"key": f"ci:{name}:{sha}", "name": name, "id": jid,
                           "url": url, "raw": raw})
        elif c in ("pending", "running", "created", "queued", "in_progress",
                   "waiting_for_resource", "preparing", "scheduled", "manual"):
            pending = True
        elif c not in _GH_GREEN:
            unknown = True
    if failed:
        status = "red"
    elif pending:
        status = "pending"
    elif unknown:
        status = "unknown"
    else:
        status = "green"
    return {"ok": True, "status": status, "failed": failed, "sha": sha}


class GitLabForge:
    kind = "gitlab"

    def __init__(self, url: str, request: "Callable | None" = None) -> None:
        m = _GL_RE.match(url or "")
        if not m:
            raise ValueError(f"not a GitLab MR url: {url!r}")
        self.url = url
        self.host, self.project, self.iid = m.group(1), m.group(2), m.group(3)
        if request is None:
            from aiforge_core.runtime.tools import gitlab as _gl
            request = _gl._request
        self._req = request
        self._access: dict = {}      # user id -> trusted? (one lookup per run)

    @property
    def _base(self) -> str:
        return (f"/projects/{urllib.parse.quote(self.project, safe='')}"
                f"/merge_requests/{self.iid}")

    @property
    def _proj(self) -> str:
        return f"/projects/{urllib.parse.quote(self.project, safe='')}"

    def _get(self, path: str, **kw):
        r = self._req("GET", path, **kw)
        return (r.get("data"), "") if r.get("ok") else (None, r.get("error") or "err")

    def state(self) -> dict:
        mr, err = self._get(self._base)
        if not isinstance(mr, dict) or not mr:
            return {"ok": False, "error": err or "no_mr"}
        st = {"opened": "open", "merged": "merged"}.get(mr.get("state"), "closed")
        dms = mr.get("detailed_merge_status") or mr.get("merge_status") or ""
        conflict = bool(mr.get("has_conflicts")) or dms == "conflict"
        appr, _ = self._get(f"{self._base}/approvals")
        # Approved = a person approved and no approval is still owed. A
        # project with no approval rules reports approved=true with nobody on
        # approved_by; that is "approvable", not "approved".
        approved = (isinstance(appr, dict) and bool(appr.get("approved_by"))
                    and appr.get("approvals_left") in (None, 0))
        changes = dms == "requested_changes"
        self._mr = mr
        return {"ok": True, "state": st, "head_sha": mr.get("sha") or "",
                "head_branch": mr.get("source_branch") or "",
                "base_branch": mr.get("target_branch") or "",
                "conflict": conflict, "approved": approved and not changes,
                "changes_requested": changes}

    def checks(self, sha: str) -> dict:
        mr = getattr(self, "_mr", None)
        if mr is None:
            mr, _ = self._get(self._base)
        pipe = (mr or {}).get("head_pipeline") or (mr or {}).get("pipeline")
        if not pipe or (pipe.get("sha") and sha and pipe.get("sha") != sha):
            pipes, _ = self._get(f"{self._base}/pipelines")
            pipe = next((p for p in pipes or [] if not sha or p.get("sha") == sha),
                        None) if isinstance(pipes, list) else None
        if not pipe:
            return {"ok": True, "status": "none", "failed": [], "sha": sha}
        jobs, err = self._get(f"{self._proj}/pipelines/{pipe.get('id')}/jobs",
                              params={"per_page": 100})
        if not isinstance(jobs, list):
            st = pipe.get("status")
            return {"ok": True, "sha": sha, "failed": [],
                    "status": {"success": "green", "failed": "red"}.get(
                        st, "pending" if st in ("running", "pending", "created")
                        else "unknown")}
        items = []
        for j in jobs:
            if j.get("status") == "failed" and j.get("allow_failure"):
                continue
            items.append((j.get("status") or "", j.get("name") or "?",
                          j.get("id"), j.get("web_url") or "", j))
        return _aggregate(items, sha)

    def job_log_tail(self, job: dict, tail: int) -> str:
        jid = job.get("id")
        if not jid:
            return ""
        r = self._req("GET", f"{self._proj}/jobs/{jid}/trace", parse_json=False)
        data = r.get("data") if r.get("ok") else ""
        return _tail(data if isinstance(data, str) else "", tail)

    def comments(self) -> list[dict]:
        discs, _ = self._get(f"{self._base}/discussions",
                             params={"per_page": 100})
        out = []
        for d in discs if isinstance(discs, list) else []:
            for n in d.get("notes") or []:
                body = n.get("body") or ""
                if n.get("system") or is_own_comment(body):
                    continue
                author = n.get("author") or {}
                if author.get("bot"):
                    continue
                if not self._trusted(author):
                    _log_ignored(f"gitlab:{self.host}:note:{n.get('id')}",
                                 "babysit: ignoring note %s from untrusted author %r",
                                 n.get("id"), author.get("username"))
                    continue
                pos = n.get("position") or {}
                out.append({"key": f"note:{n.get('id')}", "kind": "note",
                            "id": n.get("id"), "discussion": d.get("id"),
                            "author": (n.get("author") or {}).get("username") or "?",
                            "body": body, "path": pos.get("new_path") or "",
                            "line": pos.get("new_line"), "review_state": None})
        return out

    def _trusted(self, author: dict) -> bool:
        """Developer access or above on the project (inherited membership
        counts), or on the env allowlist. A failed lookup is untrusted."""
        if _allowlisted(author.get("username") or ""):
            return True
        uid = author.get("id")
        if uid is None:
            return False
        if uid not in self._access:
            m, _ = self._get(f"{self._proj}/members/all/{uid}")
            try:
                level = int((m or {}).get("access_level") or 0)
            except (TypeError, ValueError, AttributeError):
                level = 0
            self._access[uid] = level >= _GL_MIN_ACCESS
        return self._access[uid]

    def commits_between(self, a: str, b: str) -> list[str]:
        if not a or not b or a == b:
            return []
        body, _ = self._get(f"{self._proj}/repository/compare",
                            params={"from": a, "to": b})
        rows = body.get("commits") or [] if isinstance(body, dict) else []
        return [f"{c.get('short_id') or (c.get('id') or '')[:8]} {c.get('title') or ''}".strip()
                for c in rows][:20]

    def post_comment(self, body: str) -> bool:
        return bool(self._req("POST", f"{self._base}/notes",
                              body={"body": body}).get("ok"))

    def reply(self, comment: dict, body: str) -> bool:
        if comment.get("discussion"):
            r = self._req("POST",
                          f"{self._base}/discussions/{comment['discussion']}/notes",
                          body={"body": body})
            if r.get("ok"):
                return True
        return self.post_comment(f"{_quote(comment)}\n\n{body}")

    def merge(self) -> dict:
        r = self._req("PUT", f"{self._base}/merge", body={})
        if r.get("ok"):
            return {"merged": True, "reason": ""}
        return {"merged": False, "reason": str(r.get("error"))[:200]}


def forge_for(url: str, *, gh_runner=None, gl_request=None):
    """The adapter for ``url``, or None when it is neither forge."""
    kind = forge_kind(url)
    if kind == "github":
        return GitHubForge(url, runner=gh_runner)
    if kind == "gitlab":
        return GitLabForge(url, request=gl_request)
    return None


__all__ = ["GitHubForge", "GitLabForge", "forge_for", "forge_kind", "pr_key",
           "is_own_comment", "MARKER"]
