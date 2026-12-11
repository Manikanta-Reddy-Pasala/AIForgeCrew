"""PR babysitter: each cause path, the bounds, the dedupe and the stop rules.

The forge is a fake (no GitHub/GitLab calls); the ticket store is a real
SQLite file per test.
"""
from __future__ import annotations

import pytest

from aiforge_core.runtime import pr_babysit as pb
from aiforge_core.runtime.pr_babysit import _watch

GH = "https://github.com/acme/widgets/pull/7"
GL = "https://gitlab.example.com/grp/sub/proj/-/merge_requests/3"


@pytest.fixture
def store(tmp_path, monkeypatch):
    from aiforge_core.tickets import backend_factory as bf
    from aiforge_core.tickets import store as st
    from aiforge_core.tickets.backends.sqlite_backend import SqliteBackend
    be = SqliteBackend(str(tmp_path / "t.db"))
    be.ensure_schema()
    monkeypatch.setattr(bf, "_BACKEND", be)
    for k in ("AIFORGE_PR_BABYSIT", "AIFORGE_PR_BABYSIT_AUTO_MERGE",
              "AIFORGE_PR_BABYSIT_REQUIRE_APPROVAL",
              "AIFORGE_PR_BABYSIT_MAX_ATTEMPTS", "AIFORGE_PR_BABYSIT_MAX_ERRORS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AIFORGE_PR_BABYSIT_CHATS", "1")
    return st


class FakeForge:
    kind = "github"

    def __init__(self, url=GH):
        self.url = url
        self.st = {"ok": True, "state": "open", "head_sha": "sha1",
                   "head_branch": "aiforge/AF-1", "base_branch": "main",
                   "conflict": False, "approved": False,
                   "changes_requested": False}
        self.ck = {"ok": True, "status": "pending", "failed": []}
        self.cmts: list = []
        self.posted: list = []
        self.replies: list = []
        self.merges = 0
        self.calls = 0

    def state(self):
        self.calls += 1
        return dict(self.st)

    def checks(self, sha):
        return {**self.ck, "failed": [dict(f) for f in self.ck["failed"]]}

    def job_log_tail(self, job, tail):
        return f"LOG OF {job['name']}: AssertionError boom"[-tail:]

    def comments(self):
        return [dict(c) for c in self.cmts]

    def commits_between(self, a, b):
        return [f"{b[:8]} fix it"]

    def post_comment(self, body):
        self.posted.append(body)
        return True

    def reply(self, c, body):
        self.replies.append((c.get("key"), body))
        return True

    def merge(self):
        self.merges += 1
        self.st["state"] = "merged"
        return {"merged": True}

    def red(self, name="tests", sha=None):
        sha = sha or self.st["head_sha"]
        self.ck = {"ok": True, "status": "red",
                   "failed": [{"key": f"ci:{name}:{sha}", "name": name,
                               "id": 11, "url": "u"}]}


def _deps(forge, merge_base=None):
    return _watch.Deps(forge_factory=lambda url: forge,
                       merge_base=merge_base or (lambda t, bs: {"ok": False,
                                                                "error": "no_worktree"}))


def _pr_ticket(store, url=GH):
    t = store.create(title="add widget", project="widgets", branch="aiforge/AF-1")
    status, patch = pb.after_run(t, "done", {"pr_url": url, "branch_pushed": True},
                                 {"pr_url": url})
    store.update_status(t.id, status, metadata_patch=patch)
    return store.get(t.id)


def _check(store, t, forge, **kw):
    pb.check_ticket(store.get(t.id), _deps(forge, **kw))
    return store.get(t.id)


def _bs(t):
    return t.metadata["babysit"]


def _finish_fix_run(store, t, forge, *, new_sha="sha2", status="done"):
    """What the ticket runner does for a fix run: claim, push, after_run."""
    cur = store.get(t.id)
    store.update_status(cur.id, "in_progress")
    if new_sha:
        forge.st["head_sha"] = new_sha
    st, patch = pb.after_run(store.get(t.id), status, {"pr_url": forge.url}, {})
    store.update_status(cur.id, st, metadata_patch=patch)
    return store.get(t.id)


# ─── registration (the runner hook) ─────────────────────────────────────

def test_a_new_pr_puts_the_ticket_in_review_and_starts_watching(store):
    t = _pr_ticket(store)
    assert t.status == "in_review"
    bs = _bs(t)
    assert bs["status"] == "watching" and bs["pr_url"] == GH
    assert bs["forge"] == "github" and bs["pr_key"] == "acme/widgets#7"
    assert bs["attempts"] == 0 and bs["max_attempts"] == 5


def test_registration_is_off_with_the_flag(store, monkeypatch):
    monkeypatch.setenv("AIFORGE_PR_BABYSIT", "0")
    t = store.create(title="x")
    assert pb.after_run(t, "done", {"pr_url": GH}, {"a": 1}) == ("done", {"a": 1})


@pytest.mark.parametrize("meta", [{}, {"pr_url": GH, "pr_merged": True},
                                  {"pr_url": "https://example.com/not/a/pr"}])
def test_no_pr_or_merged_pr_is_not_watched(store, meta):
    t = store.create(title="x")
    assert pb.after_run(t, "done", meta, {}) == ("done", {})


def test_a_failed_run_keeps_its_own_status(store):
    t = store.create(title="x")
    st, patch = pb.after_run(t, "blocked", {"pr_url": GH}, {})
    assert st == "blocked" and patch["babysit"]["status"] == "watching"


def test_a_follow_up_run_keeps_the_existing_record(store):
    t = _pr_ticket(store)
    bs = _bs(t)
    bs["attempts"] = 3
    store.patch_fields(t.id, metadata_patch={"babysit": bs})
    st, patch = pb.after_run(store.get(t.id), "done", {"pr_url": GH}, {})
    assert st == "in_review" and "babysit" not in patch


def test_gitlab_mr_registers_too(store):
    t = _pr_ticket(store, GL)
    assert _bs(t)["forge"] == "gitlab" and _bs(t)["pr_key"] == "grp/sub/proj!3"


# ─── (a) CI failed ───────────────────────────────────────────────────────

def test_ci_red_starts_a_fix_run_with_the_log_tail(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.red()
    t = _check(store, t, f)
    assert t.status == "todo"
    bs = _bs(t)
    assert bs["status"] == "fixing" and bs["attempts"] == 1
    assert "ci:tests:sha1" in bs["handled"]
    assert bs["pending"]["cause"] == "ci" and bs["pending"]["before_sha"] == "sha1"
    fix = t.metadata["babysit_fix"]
    assert fix["cause"] == "ci" and fix["head_branch"] == "aiforge/AF-1"
    assert "AssertionError boom" in fix["brief"] and GH in fix["brief"]


def test_nothing_happens_while_the_fix_run_is_queued_or_running(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.red()
    t = _check(store, t, f)
    calls = f.calls
    t = _check(store, t, f)
    store.update_status(t.id, "in_progress")
    t = _check(store, t, f)
    assert f.calls == calls and t.status == "in_progress"
    assert _bs(t)["attempts"] == 1


def test_the_same_failing_job_on_the_same_sha_is_never_retried(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.red()
    t = _check(store, t, f)
    t = _finish_fix_run(store, t, f, new_sha=None)    # fix run pushed nothing
    t = _check(store, t, f)
    bs = _bs(t)
    assert bs["status"] == "gave_up" and t.status == "blocked"
    assert bs["attempts"] == 1
    assert "CI still failing" in t.metadata["blocked_reason"]
    assert f.posted and "stopped working on this PR" in f.posted[-1]
    assert "<!-- aiforge:babysit -->" in f.posted[-1]


def test_the_same_job_failing_on_a_new_sha_is_a_new_cause(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.red()
    t = _check(store, t, f)
    t = _finish_fix_run(store, t, f, new_sha="sha2")
    assert t.status == "in_review"
    f.red(sha="sha2")
    t = _check(store, t, f)
    assert t.status == "todo" and _bs(t)["attempts"] == 2
    assert "ci:tests:sha2" in _bs(t)["handled"]


def test_the_attempt_cap_ends_the_watch(store, monkeypatch):
    monkeypatch.setenv("AIFORGE_PR_BABYSIT_MAX_ATTEMPTS", "2")
    t = _pr_ticket(store)
    f = FakeForge()
    for i in range(1, 3):
        f.red(sha=f"sha{i}")
        t = _check(store, t, f)
        assert t.status == "todo"
        t = _finish_fix_run(store, t, f, new_sha=f"sha{i + 1}")
    f.red(sha="sha3")
    t = _check(store, t, f)
    assert _bs(t)["status"] == "gave_up" and t.status == "blocked"
    assert _bs(t)["attempts"] == 2
    assert "limit" in _bs(t)["reason"]


def test_pending_ci_waits(store):
    t = _pr_ticket(store)
    f = FakeForge()
    t = _check(store, t, f)
    assert t.status == "in_review" and _bs(t)["status"] == "watching"
    assert _bs(t)["attempts"] == 0 and _bs(t)["ci"] == "pending"


# ─── (b) review comments ─────────────────────────────────────────────────

def _comment(cid=5, body="Please guard against a null id here.", kind="inline"):
    return {"key": f"{kind}:{cid}", "kind": kind, "id": cid, "author": "rev",
            "body": body, "path": "src/a.py", "line": 3}


def test_a_review_comment_starts_a_fix_run_and_gets_a_reply(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.cmts = [_comment()]
    t = _check(store, t, f)
    assert t.status == "todo"
    fix = t.metadata["babysit_fix"]
    assert fix["cause"] == "review" and "null id" in fix["brief"]
    assert "src/a.py" in fix["brief"]
    t = _finish_fix_run(store, t, f, new_sha="sha2")
    t = _check(store, t, f)
    assert f.replies and f.replies[0][0] == "inline:5"
    assert "sha2" in f.replies[0][1] and "Addressed" in f.replies[0][1]
    assert t.metadata.get("babysit_fix") is None
    # the same comment is never acted on twice
    assert _bs(t)["attempts"] == 1 and t.status == "in_review"


def test_a_review_fix_with_no_new_commit_says_so(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.cmts = [_comment()]
    t = _check(store, t, f)
    t = _finish_fix_run(store, t, f, new_sha=None)
    _check(store, t, f)
    assert "no code change" in f.replies[0][1]


def test_several_new_comments_share_one_fix_run(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.cmts = [_comment(1), _comment(2, kind="issue", body="Rename foo")]
    t = _check(store, t, f)
    assert _bs(t)["attempts"] == 1
    assert {"inline:1", "issue:2"} <= set(_bs(t)["handled"])


def test_comments_win_over_ci_in_one_pass(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.red()
    f.cmts = [_comment()]
    t = _check(store, t, f)
    assert t.metadata["babysit_fix"]["cause"] == "review"


# ─── (c) merge conflict ──────────────────────────────────────────────────

def test_a_clean_local_merge_of_base_is_pushed_without_a_fix_run(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.st["conflict"] = True
    seen = []

    def merge(tk, bs):
        seen.append((bs["head_branch"], bs["base_branch"]))
        return {"ok": True, "pushed": True, "sha": "merged1"}
    t = _check(store, t, f, merge_base=merge)
    assert seen == [("aiforge/AF-1", "main")]
    assert t.status == "in_review" and _bs(t)["attempts"] == 1
    assert _bs(t)["last_action"]["kind"] == "merged_base"
    assert "babysit_fix" not in t.metadata or not t.metadata["babysit_fix"]


def test_a_real_conflict_goes_to_a_fix_run_then_gives_up_if_it_stays(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.st["conflict"] = True
    merge = lambda tk, bs: {"ok": False, "conflict_files": ["src/a.py"]}  # noqa: E731
    t = _check(store, t, f, merge_base=merge)
    assert t.status == "todo"
    brief = t.metadata["babysit_fix"]["brief"]
    assert "src/a.py" in brief and "origin/main" in brief
    t = _finish_fix_run(store, t, f, new_sha=None)
    t = _check(store, t, f, merge_base=merge)
    assert _bs(t)["status"] == "gave_up" and t.status == "blocked"
    assert "conflict" in _bs(t)["reason"]


def test_a_busy_worktree_just_waits(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.st["conflict"] = True
    t = _check(store, t, f, merge_base=lambda tk, bs: {"ok": False,
                                                        "error": "worktree_busy"})
    assert t.status == "in_review" and _bs(t)["attempts"] == 0
    assert _bs(t)["handled"] == []


# ─── (d) green + approved ────────────────────────────────────────────────

def test_green_and_approved_marks_the_ticket_done_without_merging(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.ck = {"ok": True, "status": "green", "failed": []}
    f.st["approved"] = True
    t = _check(store, t, f)
    assert t.status == "done" and _bs(t)["status"] == "ready"
    assert f.merges == 0


def test_green_without_approval_waits(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.ck = {"ok": True, "status": "green", "failed": []}
    t = _check(store, t, f)
    assert t.status == "in_review" and _bs(t)["status"] == "watching"
    assert _bs(t)["last_action"]["kind"] == "waiting_review"


def test_approval_can_be_made_optional(store, monkeypatch):
    monkeypatch.setenv("AIFORGE_PR_BABYSIT_REQUIRE_APPROVAL", "0")
    t = _pr_ticket(store)
    f = FakeForge()
    f.ck = {"ok": True, "status": "none", "failed": []}
    t = _check(store, t, f)
    # no CI seen once may just be checks not registered yet after the push
    assert t.status == "in_review"
    t = _check(store, t, f)
    assert t.status == "done"


def test_changes_requested_is_never_ready(store, monkeypatch):
    monkeypatch.setenv("AIFORGE_PR_BABYSIT_REQUIRE_APPROVAL", "0")
    t = _pr_ticket(store)
    f = FakeForge()
    f.ck = {"ok": True, "status": "green", "failed": []}
    f.st["changes_requested"] = True
    t = _check(store, t, f)
    assert t.status == "in_review"


def test_auto_merge_only_with_the_flag(store, monkeypatch):
    monkeypatch.setenv("AIFORGE_PR_BABYSIT_AUTO_MERGE", "1")
    t = _pr_ticket(store)
    f = FakeForge()
    f.ck = {"ok": True, "status": "green", "failed": []}
    f.st["approved"] = True
    t = _check(store, t, f)
    assert f.merges == 1 and t.status == "done"
    assert _bs(t)["status"] == "merged"


def test_ready_then_new_comment_reopens_the_work(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.ck = {"ok": True, "status": "green", "failed": []}
    f.st["approved"] = True
    t = _check(store, t, f)
    assert t.status == "done"
    f.cmts = [_comment()]
    t = _check(store, t, f)
    assert t.status == "todo"


# ─── stop conditions ─────────────────────────────────────────────────────

def test_merged_pr_finishes_the_ticket_and_the_watch(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.st["state"] = "merged"
    t = _check(store, t, f)
    assert t.status == "done" and _bs(t)["status"] == "merged"
    calls = f.calls
    assert pb.check_ticket(store.get(t.id), _deps(f)) is None
    assert f.calls == calls


def test_closed_pr_stops_without_touching_the_ticket_status(store):
    t = _pr_ticket(store)
    f = FakeForge()
    f.st["state"] = "closed"
    t = _check(store, t, f)
    assert t.status == "in_review" and _bs(t)["status"] == "closed"
    f.red()
    t = _check(store, t, f)
    assert t.status == "in_review"


def test_a_cancelled_ticket_stops_the_watch(store):
    t = _pr_ticket(store)
    store.update_status(t.id, "cancelled")
    f = FakeForge()
    t = _check(store, t, f)
    assert _bs(t)["status"] == "stopped" and f.calls == 0


def test_read_errors_are_counted_then_stop(store, monkeypatch):
    monkeypatch.setenv("AIFORGE_PR_BABYSIT_MAX_ERRORS", "2")
    t = _pr_ticket(store)
    f = FakeForge()
    f.st = {"ok": False, "error": "http 500"}
    t = _check(store, t, f)
    assert _bs(t)["errors"] == 1 and _bs(t)["status"] == "watching"
    t = _check(store, t, f)
    assert _bs(t)["status"] == "stopped"


# ─── the periodic pass + scope ───────────────────────────────────────────

def test_tick_only_touches_babysat_tickets(store):
    t = _pr_ticket(store)
    other = store.create(title="human PR", metadata={"pr_url": GH})
    store.update_status(other.id, "in_review")
    seen = []
    f = FakeForge()
    f.red()

    def factory(url):
        seen.append(url)
        return f
    out = pb.tick(_watch.Deps(forge_factory=factory))
    assert out["checked"] == 1 and seen == [GH]
    assert out["acted"][0]["ticket"] == t.identifier
    assert store.get(other.id).status == "in_review"


def test_tick_is_a_no_op_when_disabled(store, monkeypatch):
    _pr_ticket(store)
    monkeypatch.setenv("AIFORGE_PR_BABYSIT", "0")
    assert pb.tick(_deps(FakeForge()))["checked"] == 0


def test_tracked_keys_feed_the_comment_loop(store, monkeypatch):
    _pr_ticket(store)
    assert pb.tracked_pr_keys() == {"acme/widgets#7"}
    from aiforge_core.runtime import pr_comments_loop as P
    processed = []
    monkeypatch.setattr(P.shutil, "which", lambda _n: "/usr/bin/gh")
    monkeypatch.setattr(P, "_load_state", lambda: {})
    monkeypatch.setattr(P, "_save_state", lambda s: None)
    prs = [{"number": 7, "headRepository": {"name": "widgets"},
            "headRepositoryOwner": {"login": "acme"}},
           {"number": 8, "headRepository": {"name": "widgets"},
            "headRepositoryOwner": {"login": "acme"}}]
    monkeypatch.setattr(P, "_gh_json", lambda args: prs if args[0] == "pr" else [])
    monkeypatch.setattr(P, "_process_pr_comments",
                        lambda pr, seen, tally: processed.append(pr["number"]))
    out = P.run()
    assert processed == [8] and out["prs_babysat"] == 1


# ─── chat-opened PRs ─────────────────────────────────────────────────────

def test_a_chat_pr_gets_an_unclaimable_tracking_ticket(store):
    ident = pb.register_chat_pr(GL, head_branch="feat/x", title="Fix y",
                                session_id="s1")
    t = store.get(ident)
    assert t.status == "in_review" and t.branch == f"aiforge/{ident}-pr"
    bs = _bs(t)
    assert bs["source"] == "chat" and bs["head_branch"] == "feat/x"
    assert t.metadata["chat_session"] == "s1"
    assert store.claim_next_any() is None
    assert pb.register_chat_pr(GL) is None              # already tracked


def test_chat_registration_respects_its_flag(store, monkeypatch):
    monkeypatch.setenv("AIFORGE_PR_BABYSIT_CHATS", "0")
    assert pb.register_chat_pr(GH) is None
    assert pb.register_chat_pr("https://example.com/x") is None


def test_the_chat_tool_names_the_tracking_ticket(store, monkeypatch, tmp_path):
    from aiforge_core.runtime.chat_agent._tools import _gitlab as tools
    from aiforge_core.runtime.tools import gitlab
    monkeypatch.setattr(gitlab, "gitlab_mr_create",
                        lambda args, cwd: {"ok": True, "iid": 3, "url": GL})
    out = tools._t_gitlab_mr_create({"title": "T", "source_branch": "feat/x"},
                                    str(tmp_path))
    assert out["ok"] and out["babysit_ticket"]
    assert _bs(store.get(out["babysit_ticket"]))["head_branch"] == "feat/x"


def test_get_state(store):
    t = _pr_ticket(store)
    out = pb.get_state(t.identifier)
    assert out["babysit"]["pr_url"] == GH and out["ticket_status"] == "in_review"
    assert pb.get_state("NOPE-1") is None


# ─── the API ─────────────────────────────────────────────────────────────

def test_babysit_routes(store, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from aiforge_core.api.routes import tickets as tk
    app = FastAPI()
    app.include_router(tk.router)
    c = TestClient(app)
    t = _pr_ticket(store)
    r = c.get(f"/api/tickets/{t.identifier}/babysit")
    assert r.status_code == 200
    assert r.json()["babysit"]["pr_url"] == GH and r.json()["enabled"] is True
    assert c.get("/api/tickets/NOPE-9/babysit").status_code == 404
    rows = c.get("/api/pr-babysit").json()["watching"]
    assert [x["identifier"] for x in rows] == [t.identifier]
    calls = []

    def fake_tick(deps=None, only=None):
        calls.append(only)
        return {"ok": True, "checked": 1}
    monkeypatch.setattr(pb, "tick", fake_tick)
    assert c.post("/api/pr-babysit/check", json={"pr_url": GH}).json()["checked"] == 1
    assert c.post("/api/pr-babysit/check", json={"ticket": "X-1"}).status_code == 200
    assert c.post("/api/pr-babysit/check").status_code == 200
    assert calls == [t.identifier, "X-1", None]
    assert c.post("/api/pr-babysit/check",
                  json={"pr_url": "https://github.com/a/b/pull/1"}).status_code == 404


# ─── follow-up requests vs. the watcher ─────────────────────────────────

def test_follow_up_patch_needs_the_babysitter_on(store, monkeypatch):
    t = _pr_ticket(store)
    f = FakeForge()
    assert _watch.follow_up_patch(t, "more", forge_factory=lambda u: f)
    monkeypatch.setenv("AIFORGE_PR_BABYSIT", "0")
    assert _watch.follow_up_patch(t, "more", forge_factory=lambda u: f) is None


@pytest.mark.parametrize("st", [{"ok": True, "state": "merged"},
                                {"ok": True, "state": "closed"},
                                {"ok": False, "error": "404"}])
def test_follow_up_patch_needs_an_open_pr(store, st):
    t = _pr_ticket(store)
    f = FakeForge()
    f.st = st
    assert _watch.follow_up_patch(t, "more", forge_factory=lambda u: f) is None


def test_follow_up_patch_forge_error_means_plain_requeue(store):
    t = _pr_ticket(store)

    def boom(url):
        raise RuntimeError("forge down")
    assert _watch.follow_up_patch(t, "more", forge_factory=boom) is None


def test_every_babysit_write_bumps_rev(store):
    t = _pr_ticket(store)
    f = FakeForge()
    r0 = int(_bs(t).get("rev") or 0)
    t = _check(store, t, f)
    assert _bs(t)["rev"] == r0 + 1
    t = _check(store, t, f)
    assert _bs(t)["rev"] == r0 + 2
    patch = _watch.follow_up_patch(t, "more", forge_factory=lambda u: f)
    assert patch["babysit"]["rev"] == r0 + 3


def test_a_requeue_during_a_pass_is_not_overwritten(store):
    """A follow-up requeue lands while a pass is reading the forge: the pass
    must not save its stale record/status over it."""
    t = _pr_ticket(store)
    f = FakeForge()
    f.red()                               # this pass would start a CI fix run
    real_state = f.state

    def state_with_requeue():
        cur = store.get(t.id)
        patch = _watch.follow_up_patch(cur, "please also add docs",
                                       forge_factory=lambda u: FakeForge())
        store.update_status(t.id, "todo", metadata_patch=patch)
        return real_state()
    f.state = state_with_requeue
    stale = store.get(t.id)
    pb.check_ticket(stale, _deps(f))
    got = store.get(t.id)
    assert got.status == "todo"
    assert got.metadata["babysit_fix"]["cause"] == "follow_up"
    assert "please also add docs" in got.metadata["babysit_fix"]["brief"]
    assert _bs(got)["pending"]["cause"] == "follow_up"
    assert _bs(got)["attempts"] == 0      # the stale CI fix was not saved


def test_a_status_change_during_a_pass_is_not_overwritten(store):
    t = _pr_ticket(store)
    f = FakeForge()
    real_state = f.state

    def state_with_cancel():
        store.update_status(t.id, "cancelled")
        return real_state()
    f.state = state_with_cancel
    pb.check_ticket(store.get(t.id), _deps(f))
    got = store.get(t.id)
    assert got.status == "cancelled"
    assert _bs(got)["status"] == "watching"   # the next pass stops it cleanly
    pb.check_ticket(got, _deps(FakeForge()))
    assert _bs(store.get(t.id))["status"] == "stopped"


def test_ticket_lock_is_shared_per_ticket():
    assert pb.ticket_lock(5) is pb.ticket_lock("5")
    assert pb.ticket_lock(5) is not pb.ticket_lock(6)
