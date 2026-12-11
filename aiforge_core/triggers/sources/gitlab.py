"""GitLab issues trigger adapter (gitlab.com or self-managed).

Credentials, TLS and auth scheme (PRIVATE-TOKEN or OAuth Bearer) come from the
GitLab integration (``runtime/tools/gitlab``). The allowlist holds project
paths (``group/sub/project``) or numeric ids. System notes ("added label …")
are not comments and never trigger anything.
"""
from __future__ import annotations

import re
import urllib.parse

from aiforge_core.triggers import trust
from aiforge_core.triggers.model import (
    ExternalAttachment, ExternalComment, ExternalIssue, ExternalUser,
)
from aiforge_core.triggers.sources.base import (
    MAX_PAGES, Source, iso_utc, since_with_overlap,
)

_UPLOAD_RE = re.compile(r"\[([^\]]*)\]\((/uploads/[^)\s]+)\)")


def _user(u) -> ExternalUser:
    if not isinstance(u, dict):
        return ExternalUser()
    ids = tuple(str(u[k]) for k in ("username", "id", "name") if u.get(k) not in (None, ""))
    return ExternalUser(ids=ids, display=str(u.get("name") or u.get("username") or ""))


def _enc(project: str) -> str:
    return urllib.parse.quote(str(project), safe="")


class GitlabSource(Source):
    name = "gitlab"

    def _conf(self) -> dict:
        from aiforge_core.runtime.tools import gitlab
        return gitlab._conf()

    def base(self) -> str:
        b = self._conf().get("base_url", "")
        return (b + "/api/v4") if b else ""

    def headers(self) -> dict:
        from aiforge_core.runtime.tools import gitlab
        return gitlab._headers()

    def context(self):
        from aiforge_core.runtime.tools import gitlab
        try:
            return gitlab._ssl_ctx()
        except ValueError:
            return None

    def configured(self) -> bool:
        c = self._conf()
        return bool(c.get("base_url") and c.get("token"))

    def whoami(self) -> dict:
        r = self._req("GET", "/user")
        if not r.get("ok"):
            return r
        u = _user(r.get("data") or {})
        return {"ok": True, "ids": list(u.ids), "display": u.display}

    # ── reads ────────────────────────────────────────────────────────────
    def _list(self, project: str, params: dict) -> "tuple[list[dict], str]":
        rows: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            r = self._req("GET", f"/projects/{_enc(project)}/issues",
                          params={**params, "state": "opened", "per_page": 50,
                                  "page": page, "order_by": "updated_at",
                                  "sort": "asc"})
            if not r.get("ok"):
                return rows, str(r.get("error") or "list failed")
            data = r.get("data") if isinstance(r.get("data"), list) else []
            rows.extend(x for x in data if isinstance(x, dict))
            if len(data) < 50:
                break
        return rows, ""

    def poll(self, since, bots):
        out: dict[str, ExternalIssue] = {}
        err = ""
        s = since_with_overlap(since)
        for project in self.cfg.get("projects") or []:
            if s is not None:
                queries = [{"updated_after": iso_utc(s)}]
            else:
                queries = []
                if self.cfg.get("label"):
                    queries.append({"labels": self.cfg["label"]})
                bot = self.cfg.get("bot_user") or self.bot_primary
                if bot:
                    queries.append({"assignee_username": bot})
            for q in queries:
                rows, e = self._list(project, q)
                err = err or e
                for row in rows:
                    iss = self._issue(row, project)
                    if iss:
                        out[iss.key] = iss
        return list(out.values()), err

    def _issue(self, d, project: str = "") -> "ExternalIssue | None":
        if not isinstance(d, dict) or d.get("iid") is None:
            return None
        url = str(d.get("web_url") or "")
        proj = project or (url.split("/-/issues")[0].split("/", 3)[-1]
                           if "/-/issues" in url else str(d.get("project_id") or ""))
        iid = int(d["iid"])
        ref = {"project": proj, "iid": iid}
        proj_web = url.split("/-/issues")[0] if "/-/issues" in url else ""
        body = str(d.get("description") or "")
        atts = [ExternalAttachment(name=(m.group(1) or m.group(2).rsplit("/", 1)[-1]),
                                   url=proj_web + m.group(2))
                for m in _UPLOAD_RE.finditer(body)] if proj_web else []
        assignees = d.get("assignees") or ([d["assignee"]] if d.get("assignee") else [])
        return ExternalIssue(
            source="gitlab", key=f"{proj}#{iid}", project=proj, ref=ref, url=url,
            title=str(d.get("title") or f"{proj}#{iid}"), body=body,
            labels=[str(x) for x in (d.get("labels") or [])],
            assignees=[_user(a) for a in assignees],
            author=_user(d.get("author")), comments=self.comments(ref),
            attachments=atts, updated=str(d.get("updated_at") or ""),
            state=str(d.get("state") or "opened"))

    def fetch(self, ref):
        r = self._req("GET", f"/projects/{_enc(ref.get('project'))}/issues/{int(ref.get('iid') or 0)}")
        return self._issue(r.get("data"), str(ref.get("project") or "")) if r.get("ok") else None

    def comments(self, ref):
        out: list[ExternalComment] = []
        path = f"/projects/{_enc(ref.get('project'))}/issues/{int(ref.get('iid') or 0)}/notes"
        for page in range(1, MAX_PAGES + 1):
            r = self._req("GET", path, params={"sort": "asc", "order_by": "created_at",
                                               "per_page": 100, "page": page})
            if not r.get("ok"):
                break
            data = r.get("data") if isinstance(r.get("data"), list) else []
            out.extend(ExternalComment(id=str(n.get("id")), author=_user(n.get("author")),
                                       body=str(n.get("body") or ""),
                                       created=str(n.get("created_at") or ""),
                                       trust_check=self._trust_check(ref, n))
                       for n in data if isinstance(n, dict) and not n.get("system"))
            if len(data) < 100:
                break
        return out

    def _trust_check(self, ref, n: dict):
        """A public project lets anyone comment: only Developer access or
        above may start work by @mention (see ``triggers.trust``)."""
        project = str(ref.get("project") or "")
        uid = (n.get("author") or {}).get("id")
        base = self.base()
        return lambda: trust.gitlab_can_write(self._req, base, project,
                                              _enc(project), uid)

    def check_project(self, project):
        r = self._req("GET", f"/projects/{_enc(project)}")
        return {"ok": bool(r.get("ok")), "project": project,
                **({} if r.get("ok") else {"error": r.get("error")})}

    def download(self, att, cap):
        # Uploads live under the web host, not /api/v4.
        from aiforge_core.triggers import http
        host = (urllib.parse.urlsplit(self._conf().get("base_url", "")).hostname or "").lower()
        return http.get_bytes(att.url, headers=self.headers(), context=self.context(),
                              allow_host=host, cap=cap)

    # ── writes ───────────────────────────────────────────────────────────
    def post_comment(self, ref, body):
        r = self._req("POST", f"/projects/{_enc(ref.get('project'))}/issues/"
                              f"{int(ref.get('iid') or 0)}/notes", body={"body": body})
        if not r.get("ok"):
            return r
        d = r.get("data") if isinstance(r.get("data"), dict) else {}
        return {"ok": True, "id": str(d.get("id") or "")}

    # ── webhooks ─────────────────────────────────────────────────────────
    def webhook_target(self, headers, payload):
        kind = str(payload.get("object_kind") or "")
        proj = str((payload.get("project") or {}).get("path_with_namespace") or "")
        attrs = payload.get("object_attributes") or {}
        if kind == "issue":
            iid = attrs.get("iid")
        elif kind == "note":
            if str(attrs.get("noteable_type") or "") != "Issue":
                return {"ignore": "note is not on an issue"}
            iid = (payload.get("issue") or {}).get("iid")
        else:
            return {"ignore": f"event {kind or '?'} not handled"}
        if not proj or iid is None:
            return {"ignore": "no issue in payload"}
        return {"ref": {"project": proj, "iid": int(iid)}, "project": proj,
                "sender": list(_user(payload.get("user")).ids), "ignore": None}


__all__ = ["GitlabSource"]
