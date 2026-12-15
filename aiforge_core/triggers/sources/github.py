"""GitHub issues trigger adapter (github.com or GitHub Enterprise Server).

Credentials: ``GITHUB_TOKEN`` / ``GH_TOKEN`` (the token the label resolver and
the PR tooling already use), else the ``github`` integration entry saved from
Settings → Triggers. API base: ``GITHUB_API_URL``, else the stored
``base_url``, else ``https://api.github.com`` (GHES: ``https://host/api/v3``).
The allowlist holds ``owner/repo``. Pull requests come back from the issues
API too; they are dropped.
"""
from __future__ import annotations

import os

from aiforge_core.triggers import trust
from aiforge_core.triggers.model import (
    ExternalComment, ExternalIssue, ExternalUser,
)
from aiforge_core.triggers.sources.base import (
    MAX_PAGES, Source, iso_utc, since_with_overlap,
)

_DEFAULT_API = "https://api.github.com"


def github_conf() -> dict:
    try:
        from aiforge_core.config import integrations
        stored = integrations.get("github")
    except Exception:  # noqa: BLE001
        stored = {}
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
             or stored.get("token") or "")
    base = (os.environ.get("GITHUB_API_URL") or stored.get("base_url")
            or _DEFAULT_API)
    return {"token": "".join(str(token).split()),
            "base_url": str(base).strip().rstrip("/"),
            "env_managed": bool(os.environ.get("GITHUB_TOKEN")
                                or os.environ.get("GH_TOKEN"))}


def _user(u) -> ExternalUser:
    if not isinstance(u, dict):
        return ExternalUser()
    ids = tuple(str(u[k]) for k in ("login", "id") if u.get(k) not in (None, ""))
    return ExternalUser(ids=ids, display=str(u.get("login") or ""))


class GithubSource(Source):
    name = "github"

    def base(self) -> str:
        return github_conf()["base_url"]

    def headers(self) -> dict:
        return {"Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "AIForgeCrew-Triggers/1.0",
                "Authorization": "Bearer " + github_conf()["token"]}

    def context(self):
        # Public / enterprise GitHub: full verification, anchored to the
        # estate CA when one is configured — never the insecure default the
        # internal integrations use.
        from aiforge_core.runtime.tools import _http_integration as _h
        from aiforge_core.net import tls as _tls
        if _tls.off_for_url(self.base(), "github"):
            return _tls.unverified_context()     # operator's explicit opt-in
        try:
            return _h.ssl_context(False, _h._shared_ca(), self.base())
        except ValueError:
            return None

    def configured(self) -> bool:
        c = github_conf()
        return bool(c["token"] and c["base_url"])

    def whoami(self) -> dict:
        r = self._req("GET", "/user")
        if not r.get("ok"):
            return r
        u = _user(r.get("data") or {})
        return {"ok": True, "ids": list(u.ids), "display": u.display}

    # ── reads ────────────────────────────────────────────────────────────
    def _list(self, repo: str, params: dict) -> "tuple[list[dict], str]":
        rows: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            r = self._req("GET", f"/repos/{repo}/issues",
                          params={**params, "state": "open", "per_page": 50,
                                  "page": page, "sort": "updated",
                                  "direction": "asc"})
            if not r.get("ok"):
                return rows, str(r.get("error") or "list failed")
            data = r.get("data") if isinstance(r.get("data"), list) else []
            rows.extend(x for x in data
                        if isinstance(x, dict) and x.get("pull_request") is None)
            if len(data) < 50:
                break
        return rows, ""

    def poll(self, since, bots):
        out: dict[str, ExternalIssue] = {}
        err = ""
        s = since_with_overlap(since)
        for repo in self.cfg.get("projects") or []:
            if s is not None:
                queries = [{"since": iso_utc(s)}]
            else:
                queries = []
                if self.cfg.get("label"):
                    queries.append({"labels": self.cfg["label"]})
                bot = self.cfg.get("bot_user") or self.bot_primary
                if bot:
                    queries.append({"assignee": bot})
            for q in queries:
                rows, e = self._list(repo, q)
                err = err or e
                for row in rows:
                    iss = self._issue(row, repo)
                    if iss:
                        out[iss.key] = iss
        return list(out.values()), err

    def _issue(self, d, repo: str) -> "ExternalIssue | None":
        if (not isinstance(d, dict) or d.get("number") is None
                or d.get("pull_request") is not None):
            return None
        n = int(d["number"])
        ref = {"repo": repo, "number": n}
        return ExternalIssue(
            source="github", key=f"{repo}#{n}", project=repo, ref=ref,
            url=str(d.get("html_url") or ""), title=str(d.get("title") or f"{repo}#{n}"),
            body=str(d.get("body") or ""),
            labels=[str((lb or {}).get("name") if isinstance(lb, dict) else lb)
                    for lb in (d.get("labels") or [])],
            assignees=[_user(a) for a in (d.get("assignees") or [])],
            author=_user(d.get("user")),
            comments=self.comments(ref) if d.get("comments") else [],
            updated=str(d.get("updated_at") or ""), state=str(d.get("state") or "open"))

    def fetch(self, ref):
        r = self._req("GET", f"/repos/{ref.get('repo')}/issues/{int(ref.get('number') or 0)}")
        return self._issue(r.get("data"), str(ref.get("repo") or "")) if r.get("ok") else None

    def comments(self, ref):
        out: list[ExternalComment] = []
        path = f"/repos/{ref.get('repo')}/issues/{int(ref.get('number') or 0)}/comments"
        for page in range(1, MAX_PAGES + 1):
            r = self._req("GET", path, params={"per_page": 100, "page": page})
            if not r.get("ok"):
                break
            data = r.get("data") if isinstance(r.get("data"), list) else []
            out.extend(ExternalComment(id=str(c.get("id")), author=_user(c.get("user")),
                                       body=str(c.get("body") or ""),
                                       created=str(c.get("created_at") or ""),
                                       trust_check=self._trust_check(ref, c))
                       for c in data if isinstance(c, dict))
            if len(data) < 100:
                break
        return out

    def _trust_check(self, ref, c: dict):
        """On a public repo anyone can comment: only someone with write
        access may start work by @mention (see ``triggers.trust``)."""
        repo = str(ref.get("repo") or "")
        login = str((c.get("user") or {}).get("login") or "")
        assoc = str(c.get("author_association") or "")
        base = self.base()
        return lambda: trust.github_can_write(self._req, base, repo, login, assoc)

    def check_project(self, project):
        r = self._req("GET", f"/repos/{project}")
        return {"ok": bool(r.get("ok")), "project": project,
                **({} if r.get("ok") else {"error": r.get("error")})}

    # ── writes ───────────────────────────────────────────────────────────
    def post_comment(self, ref, body):
        r = self._req("POST", f"/repos/{ref.get('repo')}/issues/"
                              f"{int(ref.get('number') or 0)}/comments", body={"body": body})
        if not r.get("ok"):
            return r
        d = r.get("data") if isinstance(r.get("data"), dict) else {}
        return {"ok": True, "id": str(d.get("id") or "")}

    # ── webhooks ─────────────────────────────────────────────────────────
    def webhook_target(self, headers, payload):
        event = str(_hdr(headers, "x-github-event") or "")
        if event == "ping":
            return {"ignore": "ping"}
        if event not in ("issues", "issue_comment"):
            return {"ignore": f"event {event or '?'} not handled"}
        issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
        if issue.get("pull_request") is not None:
            return {"ignore": "pull request, not an issue"}
        repo = str((payload.get("repository") or {}).get("full_name") or "")
        if not repo or issue.get("number") is None:
            return {"ignore": "no issue in payload"}
        return {"ref": {"repo": repo, "number": int(issue["number"])}, "project": repo,
                "sender": list(_user(payload.get("sender")).ids), "ignore": None}


def _hdr(headers: dict, name: str) -> str:
    for k, v in (headers or {}).items():
        if str(k).lower() == name:
            return str(v)
    return ""


__all__ = ["GithubSource", "github_conf"]
