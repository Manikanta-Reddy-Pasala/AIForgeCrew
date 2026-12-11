"""End to end with fake trackers: the periodic tick polls all three sources,
tickets are created, the real ticket claim + the real clarify gate run as the
runner would, and every milestone shows up as a comment on the right issue —
including a human's answer resuming the ticket."""
from __future__ import annotations

from aiforge_core.runtime import clarify
from aiforge_core.tickets import store
from aiforge_core.triggers import service, state
from tests.python.triggers import fakes
from tests.python.triggers.fakes import enable


def _by_source():
    out = {}
    for row in store.list_tickets(None, None, None, 100):
        t = store.get(row["identifier"])
        out[t.metadata["external"]["source"]] = t
    return out


def _tick():
    # tick() honours each source's interval; force a pass for each instead.
    for s in ("jira", "gitlab", "github"):
        service.poll_source(s, force=True)


def test_three_trackers_full_lifecycle(env, wire, monkeypatch):
    jira, gitlab, github = wire(fakes.FakeJira(), fakes.FakeGitlab(), fakes.FakeGithub())
    for s in ("jira", "gitlab", "github"):
        enable(s)
    _tick()                                         # first sighting: nothing yet
    assert store.list_tickets(None, None, None, 10) == []

    # (a) assigned in Jira, (b) labelled in GitLab, (c) @mention on GitHub.
    jira.add_issue("ENG-7", summary="Login times out", description="Fix login",
                   assignee=fakes.BOT_JIRA)
    gitlab.add_issue("grp/app", 3, title="Add CSV export", labels=["aiforge"],
                     description="Export the report table as CSV with the same filters "
                                 "the screen uses, header row included, UTF-8, comma separated, "
                                 "dates in ISO format, numbers without thousands separators, "
                                 "and a download button next to print.")
    github.add_issue("acme/app", 5, title="Typo on pricing page", body="There is a typo.")
    github.add_comment("acme/app", 5, fakes.gh_user("carol"), "@aiforge fix the typo in the header")

    for s in ("jira", "gitlab", "github"):          # each source now due
        state.patch_source(s, {"last_poll": 0})
    service.tick()                                  # the periodic entry point
    tickets = _by_source()
    assert set(tickets) == {"jira", "gitlab", "github"}
    assert tickets["github"].metadata["external"]["triggers"] == ["mention"]
    assert "fix the typo in the header" in tickets["github"].body
    assert all(t.status == "todo" for t in tickets.values())
    assert jira.posted == gitlab.posted == github.posted == []   # queued, not started

    # ── the runner claims the Jira ticket; its thin body gets a question ──
    monkeypatch.setattr(clarify, "_ask_llm", lambda t, amb=None: ["Which identity provider?"])
    monkeypatch.setattr(clarify, "_ambiguous_candidates", lambda t: [])
    claimed = store.claim_next_any()
    claimed_ids = {claimed.identifier}
    while claimed.identifier != tickets["jira"].identifier:
        store.update_status(claimed.id, "todo")      # put the others back
        claimed = store.claim_next_any()
        claimed_ids.add(claimed.identifier)
    assert clarify.maybe_clarify(claimed) is True
    _tick()
    assert len(jira.posted) == 1 and "Which identity provider?" in jira.posted[0][1]

    # ── a human answers on the Jira issue → the ticket resumes ──
    jira.add_comment("ENG-7", fakes.jira_user("dave"), "Okta, via SAML",
                     created="2030-01-01T12:00:00.000+0000")
    _tick()
    t = store.get(tickets["jira"].identifier)
    assert t.status == "todo" and t.metadata["clarified"] is True
    assert "Okta, via SAML" in t.body

    # ── second claim: the gate lets it through; work starts, PR, done ──
    t = store.claim_ticket(t.id)
    assert clarify.maybe_clarify(t) is False
    _tick()
    assert "Started work" in jira.posted[-1][1]
    store.update_status(t.id, "done", metadata_patch={"pr_url": "https://git.example/pr/42"})
    _tick()
    texts = [b for _, b in jira.posted]
    assert any("pull request: https://git.example/pr/42" in b for b in texts)
    assert "Done" in texts[-1]
    assert t.identifier not in state.linked()

    # ── GitLab: substantive body, no question; started → blocked ──
    g = store.claim_ticket(tickets["gitlab"].id)
    assert clarify.maybe_clarify(g) is False
    _tick()
    store.update_status(g.id, "blocked", metadata_patch={"error": "tests failed twice"})
    _tick()
    assert [b.split(" ", 2)[1] for _, b in gitlab.posted] == ["Started", "Blocked"]
    assert gitlab.posted[0][0] == "grp/app#3"

    # Nothing leaked across trackers; GitHub still untouched (never claimed).
    assert github.posted == []
    assert len(store.list_tickets(None, None, None, 10)) == 3
