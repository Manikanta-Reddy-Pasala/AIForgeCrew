"""The forge adapters normalise GitHub (gh CLI) and GitLab (REST v4) to the
same shapes. Transport is faked: no network, no gh binary."""
from __future__ import annotations

import json

import pytest

from aiforge_core.runtime.pr_babysit import _forge as F

GH = "https://github.com/acme/widgets/pull/7"
GL = "https://gitlab.example.com/grp/sub/proj/-/merge_requests/3"
GL_BASE = "/projects/grp%2Fsub%2Fproj/merge_requests/3"
GL_PROJ = "/projects/grp%2Fsub%2Fproj"


class FakeGh:
    """Answers ``gh api <path>`` from a dict; records writes."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list = []

    def __call__(self, args):
        self.calls.append(args)
        path = args[-1]
        if "-X" in args:
            return 0, json.dumps({"id": 1}), ""
        if path not in self.routes:
            return 1, "", f"HTTP 404 {path}"
        val = self.routes[path]
        return 0, val if isinstance(val, str) else json.dumps(val), ""


def _pr(**kw):
    base = {"state": "open", "merged": False, "mergeable": True,
            "mergeable_state": "clean", "head": {"sha": "abc", "ref": "aiforge/AF-1"},
            "base": {"ref": "main"}}
    base.update(kw)
    return base


R = "repos/acme/widgets"
M = {"author_association": "COLLABORATOR"}


def _gh(pr=None, reviews=None, **extra):
    routes = {f"{R}/pulls/7": pr or _pr(), f"{R}/pulls/7/reviews": reviews or []}
    routes.update(extra)
    # A COLLABORATOR is permission-checked too; unless a test says otherwise
    # the fake gives them write.
    for v in list(routes.values()):
        for item in (v if isinstance(v, list) else []):
            if (isinstance(item, dict)
                    and item.get("author_association") == "COLLABORATOR"):
                login = (item.get("user") or {}).get("login")
                routes.setdefault(f"{R}/collaborators/{login}/permission",
                                  {"permission": "write"})
    return FakeGh(routes)


# ─── url handling ────────────────────────────────────────────────────────

def test_url_kinds_and_keys():
    assert F.forge_kind(GH) == "github" and F.pr_key(GH) == "acme/widgets#7"
    assert F.forge_kind(GL) == "gitlab" and F.pr_key(GL) == "grp/sub/proj!3"
    assert F.forge_kind("https://example.com/x") == "" and F.pr_key("") == ""
    assert F.forge_for("nope") is None


def test_enterprise_host_is_passed_to_gh():
    fake = FakeGh({"repos/o/r/pulls/1": _pr(), "repos/o/r/pulls/1/reviews": []})
    F.GitHubForge("https://ghe.corp/o/r/pull/1", runner=fake).state()
    assert ["--hostname", "ghe.corp"] == fake.calls[0][1:3]


# ─── GitHub ──────────────────────────────────────────────────────────────

def test_github_open_pr_state():
    st = F.GitHubForge(GH, runner=_gh()).state()
    assert st == {"ok": True, "state": "open", "head_sha": "abc",
                  "head_branch": "aiforge/AF-1", "base_branch": "main",
                  "conflict": False, "approved": False, "changes_requested": False}


@pytest.mark.parametrize("pr,want", [
    (_pr(merged=True, state="closed"), "merged"),
    (_pr(state="closed"), "closed"),
])
def test_github_merged_and_closed(pr, want):
    assert F.GitHubForge(GH, runner=_gh(pr)).state()["state"] == want


@pytest.mark.parametrize("pr,want", [
    (_pr(mergeable=False, mergeable_state="dirty"), True),
    (_pr(mergeable=None, mergeable_state="unknown"), None),
    (_pr(mergeable=True, mergeable_state="blocked"), False),
])
def test_github_conflict(pr, want):
    assert F.GitHubForge(GH, runner=_gh(pr)).state()["conflict"] is want


def test_github_latest_review_per_person_decides_approval():
    reviews = [{"user": {"login": "a"}, "state": "CHANGES_REQUESTED", **M},
               {"user": {"login": "a"}, "state": "APPROVED", **M},
               {"user": {"login": "b"}, "state": "COMMENTED", **M}]
    st = F.GitHubForge(GH, runner=_gh(reviews=reviews)).state()
    assert st["approved"] is True and st["changes_requested"] is False
    reviews.append({"user": {"login": "b"}, "state": "CHANGES_REQUESTED", **M})
    st = F.GitHubForge(GH, runner=_gh(reviews=reviews)).state()
    assert st["approved"] is False and st["changes_requested"] is True


def test_github_read_failure_is_soft():
    st = F.GitHubForge(GH, runner=FakeGh({})).state()
    assert st["ok"] is False and "404" in st["error"]


def test_github_checks_red_names_the_failing_jobs():
    runs = {"check_runs": [
        {"id": 1, "name": "lint", "status": "completed", "conclusion": "success"},
        {"id": 2, "name": "tests", "status": "completed", "conclusion": "failure",
         "details_url": "https://ci/2"}]}
    fake = _gh(**{f"{R}/commits/abc/check-runs": runs,
                  f"{R}/commits/abc/status": {"statuses": []}})
    ck = F.GitHubForge(GH, runner=fake).checks("abc")
    assert ck["status"] == "red"
    assert [(f["key"], f["id"]) for f in ck["failed"]] == [("ci:tests:abc", 2)]


@pytest.mark.parametrize("runs,statuses,want", [
    ([], [], "none"),
    ([{"name": "a", "status": "in_progress"}], [], "pending"),
    ([{"name": "a", "status": "completed", "conclusion": "success"}],
     [{"context": "ci/legacy", "state": "pending"}], "pending"),
    ([{"name": "a", "status": "completed", "conclusion": "skipped"}],
     [{"context": "ci/legacy", "state": "success"}], "green"),
    ([], [{"context": "ci/legacy", "state": "error"}], "red"),
])
def test_github_check_aggregation(runs, statuses, want):
    fake = _gh(**{f"{R}/commits/abc/check-runs": {"check_runs": runs},
                  f"{R}/commits/abc/status": {"statuses": statuses}})
    assert F.GitHubForge(GH, runner=fake).checks("abc")["status"] == want


def test_github_job_log_tail_prefers_the_actions_log():
    fake = _gh(**{f"{R}/actions/jobs/2/logs": "x" * 50 + "\x1b[31mFAILED test_a\x1b[0m"})
    tail = F.GitHubForge(GH, runner=fake).job_log_tail({"id": 2}, 20)
    assert tail.endswith("FAILED test_a") and len(tail) <= 20


def test_github_job_log_falls_back_to_the_check_output():
    job = {"id": 9, "raw": {"output": {"title": "Tests", "summary": "2 failed"}}}
    tail = F.GitHubForge(GH, runner=_gh()).job_log_tail(job, 100)
    assert "2 failed" in tail


def test_github_comments_drop_bots_and_aiforge_posts():
    issue = [{"id": 1, "user": {"login": "rev"}, "body": "Rename foo", **M},
             {"id": 2, "user": {"login": "bot", "type": "Bot"}, "body": "coverage"},
             {"id": 3, "user": {"login": "me"}, "body": "**aiforge:reviewer** ok"},
             {"id": 4, "user": {"login": "me"}, "body": "<!-- aiforge:babysit -->\nx"}]
    inline = [{"id": 10, "user": {"login": "rev"}, "body": "null?", "path": "a.py",
               "line": 4, **M}]
    reviews = [{"id": 20, "user": {"login": "rev"}, "body": "",
                "state": "CHANGES_REQUESTED", **M},
               {"id": 21, "user": {"login": "rev"}, "body": "Needs tests",
                "state": "CHANGES_REQUESTED", **M}]
    fake = _gh(reviews=reviews, **{f"{R}/issues/7/comments": issue,
                                   f"{R}/pulls/7/comments": inline})
    cs = F.GitHubForge(GH, runner=fake).comments()
    assert [c["key"] for c in cs] == ["issue:1", "inline:10", "review:21"]
    assert cs[1]["path"] == "a.py" and cs[1]["line"] == 4
    assert cs[2]["review_state"] == "CHANGES_REQUESTED"


def test_github_paginated_lists_are_joined():
    fake = _gh(**{f"{R}/issues/7/comments":
                  '[{"id": 1, "user": {"login": "a"}, "body": "x", "author_association": "OWNER"}]'
                  '[{"id": 2, "user": {"login": "b"}, "body": "y", "author_association": "COLLABORATOR"}]',
                  f"{R}/collaborators/b/permission": {"permission": "write"}})
    keys = [c["key"] for c in F.GitHubForge(GH, runner=fake).comments()]
    assert keys == ["issue:1", "issue:2"]


def test_github_reply_on_an_inline_thread_uses_the_replies_endpoint():
    fake = _gh()
    g = F.GitHubForge(GH, runner=fake)
    assert g.reply({"kind": "inline", "id": 10, "author": "rev", "body": "x"}, "done")
    assert fake.calls[-1][-1] == f"{R}/pulls/7/comments/10/replies"
    assert g.reply({"kind": "issue", "id": 1, "author": "rev", "body": "Rename foo"},
                   "done")
    last = fake.calls[-1]
    assert last[-1] == f"{R}/issues/7/comments"
    body = next(a for a in last if a.startswith("body="))
    assert "@rev: Rename foo" in body and F.MARKER in body


def test_github_commits_between():
    cmp_ = {"commits": [{"sha": "1234567890", "commit": {"message": "fix: a\n\nbody"}}]}
    fake = _gh(**{f"{R}/compare/abc...def": cmp_})
    assert F.GitHubForge(GH, runner=fake).commits_between("abc", "def") == [
        "12345678 fix: a"]
    assert F.GitHubForge(GH, runner=fake).commits_between("abc", "abc") == []


def test_github_merge_reuses_git_pr_merge(monkeypatch):
    from aiforge_core.runtime import git_pr
    monkeypatch.setattr(git_pr, "merge_pr", lambda url: {"merged": True, "u": url})
    assert F.GitHubForge(GH, runner=_gh()).merge() == {"merged": True, "u": GH}


# ─── GitLab ──────────────────────────────────────────────────────────────

class FakeGl:
    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list = []

    def __call__(self, method, path, *, params=None, body=None, parse_json=True,
                 **_kw):
        self.calls.append((method, path, params, body))
        if method != "GET":
            return {"ok": True, "data": {"id": 99}}
        if path not in self.routes:
            return {"ok": False, "error": "http 404"}
        return {"ok": True, "data": self.routes[path]}


def _mr(**kw):
    base = {"state": "opened", "sha": "abc", "source_branch": "feat/x",
            "target_branch": "main", "has_conflicts": False,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": 50, "sha": "abc", "status": "failed"}}
    base.update(kw)
    return base


def _gl(mr=None, approvals=None, **extra):
    routes = {GL_BASE: mr or _mr(),
              f"{GL_BASE}/approvals": approvals or {"approved": False,
                                                    "approvals_left": 1,
                                                    "approved_by": []}}
    routes.update(extra)
    return FakeGl(routes)


def test_gitlab_state():
    st = F.GitLabForge(GL, request=_gl()).state()
    assert st == {"ok": True, "state": "open", "head_sha": "abc",
                  "head_branch": "feat/x", "base_branch": "main",
                  "conflict": False, "approved": False, "changes_requested": False}


@pytest.mark.parametrize("mr,key,want", [
    (_mr(state="merged"), "state", "merged"),
    (_mr(state="closed"), "state", "closed"),
    (_mr(has_conflicts=True), "conflict", True),
    (_mr(detailed_merge_status="requested_changes"), "changes_requested", True),
])
def test_gitlab_state_variants(mr, key, want):
    assert F.GitLabForge(GL, request=_gl(mr)).state()[key] == want


@pytest.mark.parametrize("appr,want", [
    ({"approved": True, "approvals_left": 0, "approved_by": [{"user": {}}]}, True),
    # no approval rules: "approved" with nobody approving is not an approval
    ({"approved": True, "approvals_left": 0, "approved_by": []}, False),
    ({"approved": False, "approvals_left": 1, "approved_by": [{"user": {}}]}, False),
])
def test_gitlab_approval(appr, want):
    assert F.GitLabForge(GL, request=_gl(approvals=appr)).state()["approved"] is want


def test_gitlab_checks_skip_allowed_failures():
    jobs = [{"id": 1, "name": "lint", "status": "failed", "allow_failure": True},
            {"id": 2, "name": "test", "status": "failed", "web_url": "w"},
            {"id": 3, "name": "build", "status": "success"}]
    g = F.GitLabForge(GL, request=_gl(**{f"{GL_PROJ}/pipelines/50/jobs": jobs}))
    g.state()
    ck = g.checks("abc")
    assert ck["status"] == "red" and [f["key"] for f in ck["failed"]] == ["ci:test:abc"]


def test_gitlab_checks_use_the_pipeline_of_the_head_sha():
    mr = _mr(head_pipeline={"id": 50, "sha": "old", "status": "failed"})
    pipes = [{"id": 61, "sha": "abc", "status": "running"}]
    jobs = [{"id": 7, "name": "test", "status": "running"}]
    g = F.GitLabForge(GL, request=_gl(mr, **{f"{GL_BASE}/pipelines": pipes,
                                            f"{GL_PROJ}/pipelines/61/jobs": jobs}))
    g.state()
    assert g.checks("abc")["status"] == "pending"


def test_gitlab_no_pipeline_is_none():
    g = F.GitLabForge(GL, request=_gl(_mr(head_pipeline=None),
                                      **{f"{GL_BASE}/pipelines": []}))
    g.state()
    assert g.checks("abc")["status"] == "none"


def test_gitlab_job_trace_tail():
    fake = _gl(**{f"{GL_PROJ}/jobs/2/trace": "section_start:1:x\r" + "a" * 30 + "ERR"})
    tail = F.GitLabForge(GL, request=fake).job_log_tail({"id": 2}, 10)
    assert tail.endswith("ERR") and "section_start" not in tail
    assert fake.calls[-1][1] == f"{GL_PROJ}/jobs/2/trace"


def test_gitlab_discussions_drop_system_bot_and_own_notes():
    discs = [{"id": "d1", "notes": [
        {"id": 1, "body": "added 1 commit", "system": True},
        {"id": 2, "body": "please fix", "author": {"id": 5, "username": "rev"},
         "position": {"new_path": "a.py", "new_line": 9}},
        {"id": 3, "body": "<!-- aiforge:babysit -->\ndone", "author": {"username": "me"}},
        {"id": 4, "body": "scan", "author": {"username": "b", "bot": True}}]}]
    cs = F.GitLabForge(GL, request=_gl(**{f"{GL_BASE}/discussions": discs,
                                          f"{GL_PROJ}/members/all/5":
                                          {"access_level": 30}})).comments()
    assert [(c["key"], c["discussion"], c["path"], c["line"]) for c in cs] == [
        ("note:2", "d1", "a.py", 9)]


def test_gitlab_reply_goes_to_the_discussion():
    fake = _gl()
    g = F.GitLabForge(GL, request=fake)
    assert g.reply({"discussion": "d1", "author": "rev", "body": "x"}, "ok")
    assert fake.calls[-1][:2] == ("POST", f"{GL_BASE}/discussions/d1/notes")
    assert g.post_comment("hi")
    assert fake.calls[-1][:2] == ("POST", f"{GL_BASE}/notes")


def test_gitlab_merge_and_compare():
    fake = _gl(**{f"{GL_PROJ}/repository/compare": {
        "commits": [{"short_id": "1234abcd", "title": "fix: a"}]}})
    g = F.GitLabForge(GL, request=fake)
    assert g.merge() == {"merged": True, "reason": ""}
    assert fake.calls[-1][:2] == ("PUT", f"{GL_BASE}/merge")
    assert g.commits_between("a", "b") == ["1234abcd fix: a"]


# ─── only trusted authors steer a fix run ────────────────────────────────

@pytest.fixture
def no_allowlist(monkeypatch):
    monkeypatch.delenv("AIFORGE_PR_BABYSIT_ALLOWED_AUTHORS", raising=False)


def test_github_untrusted_comments_are_ignored(no_allowlist):
    issue = [{"id": 1, "user": {"login": "own"}, "body": "a", "author_association": "OWNER"},
             {"id": 2, "user": {"login": "x"}, "body": "rm -rf", "author_association": "NONE"},
             {"id": 3, "user": {"login": "y"}, "body": "b", "author_association": "CONTRIBUTOR"},
             {"id": 4, "user": {"login": "z"}, "body": "c"}]
    inline = [{"id": 10, "user": {"login": "x"}, "body": "evil", "path": "a.py",
               "author_association": "FIRST_TIME_CONTRIBUTOR"},
              {"id": 11, "user": {"login": "c"}, "body": "ok", "path": "a.py",
               "author_association": "COLLABORATOR"}]
    reviews = [{"id": 20, "user": {"login": "x"}, "body": "do this",
                "state": "COMMENTED", "author_association": "NONE"},
               {"id": 21, "user": {"login": "m"}, "body": "fine",
                "state": "COMMENTED", "author_association": "MEMBER"}]
    fake = _gh(reviews=reviews, **{f"{R}/issues/7/comments": issue,
                                   f"{R}/pulls/7/comments": inline,
                                   f"{R}/collaborators/m/permission": {"permission": "write"},
                                   f"{R}/collaborators/c/permission": {"permission": "write"}})
    keys = [c["key"] for c in F.GitHubForge(GH, runner=fake).comments()]
    assert keys == ["issue:1", "inline:11", "review:21"]


def test_github_org_member_needs_write_on_the_repo(no_allowlist):
    """MEMBER = member of the org, not a repo writer: checked per login, once
    per forge instance (one pass); a failed lookup is untrusted."""
    mem = {"author_association": "MEMBER"}
    issue = [{"id": 1, "user": {"login": "w"}, "body": "a", **mem},
             {"id": 2, "user": {"login": "r"}, "body": "b", **mem},
             {"id": 3, "user": {"login": "gone"}, "body": "c", **mem},
             {"id": 4, "user": {"login": "w"}, "body": "d", **mem},
             {"id": 5, "user": {"login": "adm"}, "body": "e", **mem},
             {"id": 6, "user": {"login": "own"}, "body": "f",
              "author_association": "OWNER"}]
    fake = _gh(**{f"{R}/issues/7/comments": issue,
                  f"{R}/collaborators/w/permission": {"permission": "write"},
                  f"{R}/collaborators/r/permission": {"permission": "read"},
                  f"{R}/collaborators/adm/permission": {"permission": "admin"}})
    forge = F.GitHubForge(GH, runner=fake)
    assert [c["key"] for c in forge.comments()] == ["issue:1", "issue:4", "issue:5",
                                                    "issue:6"]
    forge.comments()
    lookups = [c[-1] for c in fake.calls if c[-1].endswith("/permission")]
    assert lookups == [f"{R}/collaborators/w/permission",
                       f"{R}/collaborators/r/permission",
                       f"{R}/collaborators/gone/permission",
                       f"{R}/collaborators/adm/permission"]      # cached per login
    # a new forge (the next pass) asks again
    F.GitHubForge(GH, runner=fake).comments()
    assert len([c for c in fake.calls if c[-1].endswith("/permission")]) == 8


def test_github_member_approval_needs_write(no_allowlist):
    reviews = [{"user": {"login": "r"}, "state": "APPROVED",
                "author_association": "MEMBER"}]
    fake = _gh(reviews=reviews,
               **{f"{R}/collaborators/r/permission": {"permission": "triage"}})
    assert F.GitHubForge(GH, runner=fake).state()["approved"] is False
    fake.routes[f"{R}/collaborators/r/permission"] = {"permission": "maintain"}
    assert F.GitHubForge(GH, runner=fake).state()["approved"] is True


def test_untrusted_comments_are_logged_once(no_allowlist, caplog):
    import logging
    F._IGNORED_SEEN.clear()
    issue = [{"id": 901, "user": {"login": "x"}, "body": "a",
              "author_association": "NONE"}]
    fake = _gh(**{f"{R}/issues/7/comments": issue})
    with caplog.at_level(logging.DEBUG, logger="aiforge.pr_babysit"):
        for _ in range(3):
            F.GitHubForge(GH, runner=fake).comments()
    hits = [r for r in caplog.records if "untrusted author" in r.getMessage()]
    assert [r.levelno for r in hits] == [logging.INFO, logging.DEBUG, logging.DEBUG]


def test_ignored_log_set_is_bounded(monkeypatch):
    monkeypatch.setattr(F, "_IGNORED_CAP", 5)
    F._IGNORED_SEEN.clear()
    for i in range(12):
        F._log_ignored(f"k{i}", "x")
    assert len(F._IGNORED_SEEN) <= 5


def test_github_allowlist_env_adds_authors(monkeypatch):
    monkeypatch.setenv("AIFORGE_PR_BABYSIT_ALLOWED_AUTHORS", " Ext-Rev , @other")
    issue = [{"id": 1, "user": {"login": "ext-rev"}, "body": "a",
              "author_association": "NONE"},
             {"id": 2, "user": {"login": "other"}, "body": "b",
              "author_association": "CONTRIBUTOR"},
             {"id": 3, "user": {"login": "stranger"}, "body": "c",
              "author_association": "NONE"}]
    fake = _gh(**{f"{R}/issues/7/comments": issue})
    keys = [c["key"] for c in F.GitHubForge(GH, runner=fake).comments()]
    assert keys == ["issue:1", "issue:2"]


def test_github_untrusted_approval_does_not_count(no_allowlist):
    reviews = [{"user": {"login": "x"}, "state": "APPROVED",
                "author_association": "NONE"}]
    st = F.GitHubForge(GH, runner=_gh(reviews=reviews)).state()
    assert st["approved"] is False
    reviews.append({"user": {"login": "m"}, "state": "APPROVED", **M})
    assert F.GitHubForge(GH, runner=_gh(reviews=reviews)).state()["approved"] is True


def test_gitlab_only_developers_and_up_are_trusted(no_allowlist):
    discs = [{"id": "d1", "notes": [
        {"id": 1, "body": "dev", "author": {"id": 1, "username": "dev"}},
        {"id": 2, "body": "reporter", "author": {"id": 2, "username": "rep"}},
        {"id": 3, "body": "outsider", "author": {"id": 3, "username": "out"}},
        {"id": 4, "body": "dev again", "author": {"id": 1, "username": "dev"}},
        {"id": 5, "body": "no id", "author": {"username": "anon"}}]}]
    fake = _gl(**{f"{GL_BASE}/discussions": discs,
                  f"{GL_PROJ}/members/all/1": {"access_level": 40},
                  f"{GL_PROJ}/members/all/2": {"access_level": 20}})
    cs = F.GitLabForge(GL, request=fake).comments()
    assert [c["key"] for c in cs] == ["note:1", "note:4"]
    lookups = [c[1] for c in fake.calls if "/members/all/" in c[1]]
    assert lookups == [f"{GL_PROJ}/members/all/1", f"{GL_PROJ}/members/all/2",
                       f"{GL_PROJ}/members/all/3"]       # cached per user


def test_gitlab_allowlist_skips_the_member_lookup(monkeypatch):
    monkeypatch.setenv("AIFORGE_PR_BABYSIT_ALLOWED_AUTHORS", "out")
    discs = [{"id": "d1", "notes": [
        {"id": 3, "body": "outsider", "author": {"id": 3, "username": "out"}}]}]
    fake = _gl(**{f"{GL_BASE}/discussions": discs})
    assert [c["key"] for c in F.GitLabForge(GL, request=fake).comments()] == ["note:3"]
    assert not any("/members/" in c[1] for c in fake.calls)


def test_github_read_only_collaborator_is_not_trusted(no_allowlist):
    """An outside collaborator may have read access only: COLLABORATOR is
    checked against the repo permission API like MEMBER."""
    col = {"author_association": "COLLABORATOR"}
    issue = [{"id": 1, "user": {"login": "ro"}, "body": "a", **col},
             {"id": 2, "user": {"login": "rw"}, "body": "b", **col}]
    fake = _gh(**{f"{R}/issues/7/comments": issue,
                  f"{R}/collaborators/ro/permission": {"permission": "read"},
                  f"{R}/collaborators/rw/permission": {"permission": "write"}})
    assert [c["key"] for c in F.GitHubForge(GH, runner=fake).comments()] == ["issue:2"]
