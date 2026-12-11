"""Writeback: one comment per milestone (started / PR / question / blocked /
done), Jira transitions only when configured, retries after a failed post,
silence while the queue is held, and human replies to a question folded back
into the ticket."""
from __future__ import annotations

import pytest

from aiforge_core.tickets import store
from aiforge_core.triggers import service, state
from aiforge_core.triggers.model import MARKER
from tests.python.triggers import fakes
from tests.python.triggers.fakes import enable


def _ticket():
    rows = store.list_tickets(None, None, None, 50)
    assert len(rows) == 1
    return store.get(rows[0]["identifier"])


def _setup(wire, source="jira", **cfg):
    fake = wire({"jira": fakes.FakeJira, "gitlab": fakes.FakeGitlab,
                 "github": fakes.FakeGithub}[source]())
    enable(source, **cfg)
    if source == "jira":
        fake.add_issue("ENG-1", labels=["aiforge"])
    elif source == "gitlab":
        fake.add_issue("grp/app", 1, labels=["aiforge"])
    else:
        fake.add_issue("acme/app", 1, labels=["aiforge"])
    service.poll_source(source, force=True)
    return fake, _ticket()


def _poll(source="jira"):
    service.poll_source(source, force=True)
    return _ticket()


def _bodies(fake):
    return [b for _, b in fake.posted]


def test_nothing_is_posted_while_the_ticket_waits_in_todo(env, wire):
    """The queue may be held (tickets left in todo): no 'started' until a run
    really claims it."""
    fake, t = _setup(wire)
    _poll()
    _poll()
    assert fake.posted == []


@pytest.mark.parametrize("source", ["jira", "gitlab", "github"])
def test_started_pr_done_each_posted_once(env, wire, source):
    fake, t = _setup(wire, source)
    store.update_status(t.id, "in_progress")
    _poll(source)
    _poll(source)
    assert len(fake.posted) == 1 and "Started work" in _bodies(fake)[0]
    assert t.identifier in _bodies(fake)[0]
    store.patch_fields(t.id, metadata_patch={"pr_url": "https://git.example/pr/7"})
    _poll(source)
    _poll(source)
    assert len(fake.posted) == 2 and "https://git.example/pr/7" in _bodies(fake)[1]
    word = "merge request" if source == "gitlab" else "pull request"
    assert word in _bodies(fake)[1]
    store.update_status(t.id, "done")
    _poll(source)
    _poll(source)
    assert len(fake.posted) == 3 and "Done" in _bodies(fake)[2]
    for b in _bodies(fake):
        assert b.lstrip("\\").startswith(MARKER)
    # Finished → no longer tracked.
    assert t.identifier not in state.linked()


def test_jira_marker_is_escaped_for_wiki(env, wire):
    fake, t = _setup(wire, "jira")
    store.update_status(t.id, "in_progress")
    _poll()
    assert _bodies(fake)[0].startswith("\\" + MARKER)


def test_blocked_reason_posted_once_and_again_when_it_changes(env, wire):
    fake, t = _setup(wire)
    store.update_status(t.id, "blocked", metadata_patch={"blocked_reason": "tests fail"})
    _poll()
    _poll()
    assert len(fake.posted) == 1 and "tests fail" in _bodies(fake)[0]
    store.patch_fields(t.id, metadata_patch={"blocked_reason": "repo missing"})
    _poll()
    assert len(fake.posted) == 2 and "repo missing" in _bodies(fake)[1]


def _ask(t, questions=("Which browser?",)):
    store.update_status(t.id, "blocked", metadata_patch={
        "awaiting_input": True, "clarify_questions": list(questions)})


@pytest.mark.parametrize("source", ["jira", "gitlab", "github"])
def test_question_posted_and_human_reply_requeues_ticket(env, wire, source):
    fake, t = _setup(wire, source)
    _ask(t, ["Which browser?", "Prod or staging?"])
    _poll(source)
    assert len(fake.posted) == 1
    q = _bodies(fake)[0]
    assert "Which browser?" in q and "Prod or staging?" in q
    t = _ticket()
    assert t.metadata["external"]["wb"]["asked_id"]
    # The human answers on the issue.
    if source == "jira":
        fake.add_comment("ENG-1", fakes.jira_user("alice"), "Safari, prod",
                         created="2030-01-01T12:00:00.000+0000")
    elif source == "gitlab":
        fake.add_note("grp/app", 1, fakes.gl_user("alice"), "Safari, prod",
                      created="2030-01-01T12:00:00Z")
    else:
        fake.add_comment("acme/app", 1, fakes.gh_user("alice"), "Safari, prod",
                         created="2030-01-01T12:00:00Z")
    t = _poll(source)
    assert t.status == "todo"
    assert t.metadata["clarified"] is True and t.metadata["awaiting_input"] is False
    assert "## Clarification" in t.body and "Safari, prod" in t.body
    events = [e["kind"] for e in store.comments(t.id, 100)]
    assert "clarification_answer" in events
    # The same reply is not folded twice, and nothing re-asks.
    _poll(source)
    assert _ticket().body.count("Safari, prod") == 1
    assert len(fake.posted) == 1


def test_bot_reply_is_not_an_answer(env, wire):
    fake, t = _setup(wire)
    _ask(t)
    _poll()
    fake.add_comment("ENG-1", fakes.BOT_JIRA, "[AIForge] still waiting",
                     created="2030-01-01T12:00:00.000+0000")
    t = _poll()
    assert t.status == "blocked" and t.metadata["awaiting_input"] is True


def test_reply_with_mention_counts_as_the_answer_not_a_new_ticket(env, wire):
    fake, t = _setup(wire)
    _ask(t)
    _poll()
    fake.add_comment("ENG-1", fakes.jira_user("alice"), "@aiforge use Safari",
                     created="2030-01-01T12:00:00.000+0000")
    t = _poll()
    assert t.status == "todo" and "use Safari" in t.body
    assert t.body.count("use Safari") == 1
    assert len(store.list_tickets(None, None, None, 50)) == 1


def test_failed_post_is_retried_next_pass(env, wire):
    fake, t = _setup(wire)
    store.update_status(t.id, "in_progress")
    fake.fail_writes = True
    _poll()
    assert fake.posted == []
    assert _ticket().metadata["external"]["wb"].get("last_error")
    fake.fail_writes = False
    _poll()
    assert len(fake.posted) == 1


def test_writeback_off_posts_nothing(env, wire):
    fake, t = _setup(wire, writeback=False)
    store.update_status(t.id, "in_progress")
    _poll()
    assert fake.posted == []


def test_jira_transitions_off_by_default(env, wire):
    fake, t = _setup(wire)
    store.update_status(t.id, "in_progress")
    _poll()
    assert fake.transitions_done == []


def test_jira_transitions_follow_the_mapping(env, wire):
    fake, t = _setup(wire, transitions={"enabled": True, "started": "In Progress",
                                        "done": "Finish"})
    store.update_status(t.id, "in_progress")
    _poll()
    store.update_status(t.id, "done")
    _poll()
    assert fake.transitions_done == [("ENG-1", "11"), ("ENG-1", "31")]


def test_follow_up_mention_requeues_a_done_ticket_and_says_so_again(env, wire):
    fake, t = _setup(wire)
    store.update_status(t.id, "in_progress")
    _poll()
    store.update_status(t.id, "done")
    _poll()
    assert len(fake.posted) == 2
    fake.add_comment("ENG-1", fakes.jira_user("alice"), "@aiforge also cover the API",
                     created="2030-01-02T00:00:00.000+0000")
    t = _poll()
    assert t.status == "todo"
    assert "## Follow-up from" in t.body and "also cover the API" in t.body
    assert t.identifier in state.linked()
    store.update_status(t.id, "in_progress")
    _poll()
    assert "Started work" in _bodies(fake)[-1]
    assert len(store.list_tickets(None, None, None, 50)) == 1


class _PrForge:
    def __init__(self, state="open", ok=True, boom=False):
        self.s, self.ok, self.boom = state, ok, boom

    def state(self):
        if self.boom:
            raise RuntimeError("forge down")
        return {"ok": self.ok, "state": self.s}


def _open_pr(monkeypatch, **kw):
    from aiforge_core.runtime.pr_babysit import _watch
    monkeypatch.setattr(_watch, "forge_for", lambda url: _PrForge(**kw))


def _babysat(t, status="in_review", pr="https://github.com/acme/app/pull/4",
             head="aiforge/ENG-1"):
    from aiforge_core.runtime.pr_babysit import initial_state
    bs = initial_state(pr, head_branch=head)
    bs["head_sha"] = "abc123"
    store.patch_fields(t.id, metadata_patch={"babysit": bs, "pr_url": pr})
    store.update_status(t.id, status)
    return store.get(t.id)


@pytest.mark.parametrize("status,bs_status", [("in_review", "watching"),
                                              ("done", "ready")])
def test_follow_up_on_a_babysat_pr_builds_on_the_pr_branch(env, wire, status,
                                                           bs_status, monkeypatch):
    _open_pr(monkeypatch)
    fake, t = _setup(wire)
    store.update_status(t.id, "in_progress")
    t = _babysat(t, status)
    if bs_status != "watching":
        bs = dict(t.metadata["babysit"], status=bs_status)
        store.patch_fields(t.id, metadata_patch={"babysit": bs})
    fake.add_comment("ENG-1", fakes.jira_user("alice"), "@aiforge also cover the API",
                     created="2030-01-02T00:00:00.000+0000")
    t = _poll()
    assert t.status == "todo"
    fix = t.metadata.get("babysit_fix")
    assert fix and fix["head_branch"] == "aiforge/ENG-1"
    assert fix["pr_url"] == "https://github.com/acme/app/pull/4"
    assert fix["cause"] == "follow_up" and "also cover the API" in fix["brief"]
    bs = t.metadata["babysit"]
    assert bs["status"] == "fixing" and bs["pending"]["before_sha"] == "abc123"
    assert bs["attempts"] == 0          # a human ask spends no fix budget


@pytest.mark.parametrize("forge", [{"state": "merged"}, {"state": "closed"},
                                   {"ok": False}, {"boom": True}])
def test_follow_up_when_the_forge_says_the_pr_is_not_open_is_a_plain_requeue(
        env, wire, monkeypatch, forge):
    _open_pr(monkeypatch, **forge)
    fake, t = _setup(wire)
    store.update_status(t.id, "in_progress")
    t = _babysat(t, "in_review")
    fake.add_comment("ENG-1", fakes.jira_user("alice"), "@aiforge one more",
                     created="2030-01-02T00:00:00.000+0000")
    t = _poll()
    assert t.status == "todo" and not t.metadata.get("babysit_fix")
    assert t.metadata["babysit"]["status"] == "watching"


def test_follow_up_after_the_pr_merged_is_a_plain_requeue(env, wire):
    fake, t = _setup(wire)
    store.update_status(t.id, "in_progress")
    t = _babysat(t, "done")
    bs = dict(t.metadata["babysit"], status="merged")
    store.patch_fields(t.id, metadata_patch={"babysit": bs})
    fake.add_comment("ENG-1", fakes.jira_user("alice"), "@aiforge next step",
                     created="2030-01-02T00:00:00.000+0000")
    t = _poll()
    assert t.status == "todo" and not t.metadata.get("babysit_fix")
    assert t.metadata["babysit"]["status"] == "merged"


def test_follow_up_on_running_ticket_appends_without_requeue(env, wire):
    fake, t = _setup(wire)
    store.update_status(t.id, "in_progress")
    fake.add_comment("ENG-1", fakes.jira_user("alice"), "@aiforge and log it",
                     created="2030-01-02T00:00:00.000+0000")
    t = _poll()
    assert t.status == "in_progress" and "and log it" in t.body


def test_deleted_ticket_is_unlinked(env, wire):
    fake, t = _setup(wire)
    assert t.identifier in state.linked()
    store.delete(t.identifier)
    fake.issues["ENG-1"]["fields"]["labels"] = []      # or it is re-created
    service.poll_source("jira", force=True)
    assert t.identifier not in state.linked()
