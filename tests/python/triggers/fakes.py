"""In-memory fake trackers for the trigger tests — no real HTTP, ever.

Each fake answers the handful of REST calls its adapter makes, through the
``aiforge_core.triggers.http.transport`` seam, and records every call so a test
can assert what was read and what was written."""
from __future__ import annotations

import itertools
import re
import urllib.parse

JIRA = "https://jira.example.test"
GITLAB = "https://gitlab.example.test"
GITHUB = "https://api.github.example.test"

_ids = itertools.count(1000)


def _ok(data):
    return {"ok": True, "data": data}


def _err(code):
    return {"ok": False, "error": f"http {code}"}


class Fake:
    base = ""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.posted: list[tuple[str, str]] = []     # (issue key, body)
        self.fail_writes = False

    def __call__(self, method, url, *, headers, body=None, context=None, timeout=20):
        self.calls.append((method, url, body))
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        path = urllib.parse.unquote(u.path)
        if self.fail_writes and method != "GET":
            return _err(500)
        return self.route(method, path, q, body or {})

    def route(self, method, path, q, body):  # pragma: no cover — overridden
        raise NotImplementedError


# ── Jira ──────────────────────────────────────────────────────────────────
BOT_JIRA = {"name": "aiforge-bot", "key": "aiforge-bot", "displayName": "AIForge Bot",
            "accountId": "acc-bot"}


def jira_user(name):
    return {"name": name, "key": name, "displayName": name.title(), "accountId": f"acc-{name}"}


class FakeJira(Fake):
    base = JIRA

    def __init__(self, cloud=False):
        super().__init__()
        self.cloud = cloud
        self.issues: dict[str, dict] = {}
        self.comments: dict[str, list[dict]] = {}
        self.transitions_done: list[tuple[str, str]] = []

    def add_issue(self, key, *, summary="Fix the thing", description="desc",
                  labels=(), assignee=None, updated="2026-12-11T10:00:00.000+0000",
                  attachments=()):
        self.issues[key] = {"key": key, "fields": {
            "summary": summary, "description": description,
            "labels": list(labels), "assignee": assignee,
            "reporter": jira_user("reporter"), "project": {"key": key.split("-")[0]},
            "status": {"name": "To Do", "statusCategory": {"key": "new"}},
            "attachment": list(attachments), "updated": updated}}
        self.comments.setdefault(key, [])
        return self.issues[key]

    def add_comment(self, key, author, body, created="2030-01-01T10:05:00.000+0000"):
        c = {"id": str(next(_ids)), "author": author, "body": body, "created": created}
        self.comments.setdefault(key, []).append(c)
        return c

    def _full(self, key):
        d = {"key": key, "fields": dict(self.issues[key]["fields"])}
        cs = self.comments.get(key, [])
        d["fields"]["comment"] = {"comments": list(cs), "total": len(cs)}
        return d

    def route(self, method, path, q, body):
        if path == "/rest/api/2/myself":
            return _ok(BOT_JIRA)
        if path in ("/rest/api/2/search", "/rest/api/2/search/jql"):
            self.last_jql = q.get("jql")
            rows = [self._full(k) for k in self.issues]
            if path.endswith("/jql"):
                return _ok({"issues": rows, "isLast": True})
            return _ok({"issues": rows, "total": len(rows), "startAt": 0})
        m = re.fullmatch(r"/rest/api/2/project/([^/]+)", path)
        if m:
            return _ok({"key": m.group(1)}) if m.group(1) in {k.split("-")[0] for k in self.issues} or m.group(1) == "ENG" else _err(404)
        m = re.fullmatch(r"/rest/api/2/issue/([^/]+)(/comment|/transitions)?", path)
        if not m:
            return _err(404)
        key, sub = m.group(1), m.group(2)
        if key not in self.issues:
            return _err(404)
        if sub is None:
            return _ok(self._full(key))
        if sub == "/comment":
            if method == "POST":
                c = self.add_comment(key, BOT_JIRA, body["body"], "2030-01-01T11:00:00.000+0000")
                self.posted.append((key, body["body"]))
                return _ok({"id": c["id"]})
            cs = self.comments[key]
            start = int(q.get("startAt", 0))
            return _ok({"comments": cs[start:start + 100], "total": len(cs)})
        if method == "GET":
            return _ok({"transitions": [{"id": "11", "name": "Start", "to": {"name": "In Progress"}},
                                        {"id": "31", "name": "Finish", "to": {"name": "Done"}}]})
        self.transitions_done.append((key, str(body["transition"]["id"])))
        return _ok({})


# ── GitLab ────────────────────────────────────────────────────────────────
BOT_GL = {"username": "aiforge-bot", "id": 7, "name": "AIForge Bot"}


def gl_user(name, uid=50):
    return {"username": name, "id": uid, "name": name.title()}


class FakeGitlab(Fake):
    base = GITLAB

    def __init__(self):
        super().__init__()
        self.issues: dict[tuple[str, int], dict] = {}
        self.notes: dict[tuple[str, int], list[dict]] = {}
        self.list_params: list[dict] = []
        # user id -> project access level; missing = Developer (30).
        # None = not a member (404).
        self.access: dict[int, "int | None"] = {}

    def add_issue(self, project, iid, *, title="Fix the thing", description="desc",
                  labels=(), assignees=(), updated="2026-12-11T10:00:00Z"):
        d = {"iid": iid, "project_id": 99, "title": title, "description": description,
             "labels": list(labels), "assignees": list(assignees),
             "author": gl_user("reporter"), "state": "opened", "updated_at": updated,
             "web_url": f"{GITLAB}/{project}/-/issues/{iid}"}
        self.issues[(project, iid)] = d
        self.notes.setdefault((project, iid), [])
        return d

    def add_note(self, project, iid, author, body, created="2030-01-01T10:05:00Z", system=False):
        n = {"id": next(_ids), "author": author, "body": body, "created_at": created,
             "system": system}
        self.notes.setdefault((project, iid), []).append(n)
        return n

    def route(self, method, path, q, body):
        if path == "/api/v4/user":
            return _ok(BOT_GL)
        mm = re.fullmatch(r"/api/v4/projects/(.+?)/members/all/(\d+)", path)
        if mm:
            level = self.access.get(int(mm.group(2)), 30)
            if level is None:
                return _err(404)
            return _ok({"id": int(mm.group(2)), "access_level": level})
        m = re.fullmatch(r"/api/v4/projects/(.+?)(/issues(?:/(\d+)(/notes)?)?)?", path)
        if not m:
            return _err(404)
        proj, iid, notes = m.group(1), m.group(3), m.group(4)
        if m.group(2) is None:
            return _ok({"path_with_namespace": proj}) if any(p == proj for p, _ in self.issues) else _err(404)
        if iid is None:
            self.list_params.append(q)
            if int(q.get("page", 1)) > 1:
                return _ok([])
            rows = [d for (p, _), d in self.issues.items() if p == proj]
            if "labels" in q:
                rows = [d for d in rows if q["labels"] in d["labels"]]
            if "assignee_username" in q:
                rows = [d for d in rows if any(a["username"] == q["assignee_username"]
                                               for a in d["assignees"])]
            return _ok(rows)
        k = (proj, int(iid))
        if k not in self.issues:
            return _err(404)
        if notes is None:
            return _ok(self.issues[k])
        if method == "POST":
            n = self.add_note(proj, int(iid), BOT_GL, body["body"], "2030-01-01T11:00:00Z")
            self.posted.append((f"{proj}#{iid}", body["body"]))
            return _ok({"id": n["id"]})
        if int(q.get("page", 1)) > 1:
            return _ok([])
        return _ok(self.notes[k])


# ── GitHub ────────────────────────────────────────────────────────────────
BOT_GH = {"login": "aiforge-bot", "id": 9}


def gh_user(login, uid=60):
    return {"login": login, "id": uid}


class FakeGithub(Fake):
    base = GITHUB

    def __init__(self):
        super().__init__()
        self.issues: dict[tuple[str, int], dict] = {}
        self.comments: dict[tuple[str, int], list[dict]] = {}
        # login -> repo permission; missing = "write". None = 404.
        self.perms: dict[str, "str | None"] = {}

    def add_issue(self, repo, n, *, title="Fix the thing", body="desc", labels=(),
                  assignees=(), updated="2026-12-11T10:00:00Z", pr=False):
        d = {"number": n, "title": title, "body": body,
             "labels": [{"name": x} for x in labels], "assignees": list(assignees),
             "user": gh_user("reporter"), "state": "open", "updated_at": updated,
             "html_url": f"https://github.example.test/{repo}/issues/{n}", "comments": 0}
        if pr:
            d["pull_request"] = {"url": "x"}
        self.issues[(repo, n)] = d
        self.comments.setdefault((repo, n), [])
        return d

    def add_comment(self, repo, n, user, body, created="2030-01-01T10:05:00Z",
                    association="MEMBER"):
        c = {"id": next(_ids), "user": user, "body": body, "created_at": created,
             "author_association": association}
        self.comments.setdefault((repo, n), []).append(c)
        self.issues[(repo, n)]["comments"] = len(self.comments[(repo, n)])
        return c

    def route(self, method, path, q, body):
        if path == "/user":
            return _ok(BOT_GH)
        pm = re.fullmatch(r"/repos/([^/]+/[^/]+)/collaborators/([^/]+)/permission", path)
        if pm:
            perm = self.perms.get(pm.group(2), "write")
            if perm is None:
                return _err(404)
            return _ok({"permission": perm, "user": {"login": pm.group(2)}})
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)(/issues(?:/(\d+)(/comments)?)?)?", path)
        if not m:
            return _err(404)
        repo, n, sub = m.group(1), m.group(3), m.group(4)
        if m.group(2) is None:
            return _ok({"full_name": repo}) if any(r == repo for r, _ in self.issues) else _err(404)
        if n is None:
            if int(q.get("page", 1)) > 1:
                return _ok([])
            rows = [d for (r, _), d in self.issues.items() if r == repo]
            if "labels" in q:
                rows = [d for d in rows if q["labels"] in [x["name"] for x in d["labels"]]]
            if "assignee" in q:
                rows = [d for d in rows if any(a["login"] == q["assignee"] for a in d["assignees"])]
            return _ok(rows)
        k = (repo, int(n))
        if k not in self.issues:
            return _err(404)
        if sub is None:
            return _ok(self.issues[k])
        if method == "POST":
            c = self.add_comment(repo, int(n), BOT_GH, body["body"], "2030-01-01T11:00:00Z")
            self.posted.append((f"{repo}#{n}", body["body"]))
            return _ok({"id": c["id"]})
        if int(q.get("page", 1)) > 1:
            return _ok([])
        return _ok(self.comments[k])


def enable(source: str, **over):
    """Turn ``source`` on with its fake project allowlisted."""
    from aiforge_core.triggers import config
    cfg = {"enabled": True, "projects": {"jira": ["ENG"], "gitlab": ["grp/app"],
                                         "github": ["acme/app"]}[source]}
    cfg.update(over)
    return config.update(source, cfg)
