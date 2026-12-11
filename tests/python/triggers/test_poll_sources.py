"""Polling: every source × every trigger kind creates exactly one linked
ticket; repeats dedupe; the cursor persists so a restart does not re-trigger;
only allowlisted projects are read."""
from __future__ import annotations

import pytest

from aiforge_core.tickets import store
from aiforge_core.triggers import intake, service, state
from tests.python.triggers import fakes
from tests.python.triggers.fakes import enable


def _make(source):
    return {"jira": fakes.FakeJira, "gitlab": fakes.FakeGitlab,
            "github": fakes.FakeGithub}[source]()


def _seed(fake, source, kind, n=1):
    """One issue on the fake carrying trigger ``kind``."""
    if source == "jira":
        key = f"ENG-{n}"
        fake.add_issue(key, labels=["aiforge"] if kind == "label" else [],
                       assignee=fakes.BOT_JIRA if kind == "assign" else None)
        if kind == "mention":
            fake.add_comment(key, fakes.jira_user("alice"), "@aiforge add a retry")
        return key
    if source == "gitlab":
        fake.add_issue("grp/app", n, labels=["aiforge"] if kind == "label" else [],
                       assignees=[fakes.BOT_GL] if kind == "assign" else [])
        if kind == "mention":
            fake.add_note("grp/app", n, fakes.gl_user("alice"), "@aiforge add a retry")
        return f"grp/app#{n}"
    fake.add_issue("acme/app", n, labels=["aiforge"] if kind == "label" else [],
                   assignees=[fakes.BOT_GH] if kind == "assign" else [])
    if kind == "mention":
        fake.add_comment("acme/app", n, fakes.gh_user("alice"), "@aiforge add a retry")
    return f"acme/app#{n}"


def _external_tickets():
    out = []
    for row in store.list_tickets(None, None, None, 500):
        t = store.get(row["identifier"])
        if (t.metadata or {}).get("external"):
            out.append(t)
    return out


def _second_pass(source):
    """A later pass: past the first sighting so the cursor is used."""
    return service.poll_source(source, force=True)


SOURCES = ["jira", "gitlab", "github"]
KINDS = ["assign", "label", "mention"]


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("kind", KINDS)
def test_each_source_and_trigger_creates_one_linked_ticket(env, wire, source, kind):
    fake = wire(_make(source))
    enable(source)
    if kind == "mention":
        # A mention is only seen on an incremental pass (first sighting reads
        # labelled / assigned issues only), so take the first pass empty.
        service.poll_source(source, force=True)
    key = _seed(fake, source, kind)
    r = service.poll_source(source, force=True)
    assert r["ok"], r
    tickets = _external_tickets()
    assert len(tickets) == 1, [t.identifier for t in tickets]
    t = tickets[0]
    ext = t.metadata["external"]
    assert ext["source"] == source and ext["key"] == key
    assert ext["triggers"] == [kind]
    assert t.status == "todo"
    assert "external" in t.labels and source in t.labels
    if kind == "mention":
        assert "add a retry" in t.body
        assert ext["handled_comments"]
    assert t.identifier in state.linked()
    # Repeat passes never duplicate.
    _second_pass(source)
    _second_pass(source)
    assert len(_external_tickets()) == 1


@pytest.mark.parametrize("source", SOURCES)
def test_issue_without_trigger_is_ignored(env, wire, source):
    fake = wire(_make(source))
    enable(source)
    service.poll_source(source, force=True)
    _seed(fake, source, "none")
    service.poll_source(source, force=True)
    assert _external_tickets() == []


@pytest.mark.parametrize("source", SOURCES)
def test_cursor_persists_and_restart_does_not_retrigger(env, wire, source):
    fake = wire(_make(source))
    enable(source)
    service.poll_source(source, force=True)
    _seed(fake, source, "mention")
    service.poll_source(source, force=True)
    assert state.source(source)["cursor"]
    assert state.source(source)["baseline"]
    first = [t.identifier for t in _external_tickets()]
    assert len(first) == 1
    # "Restart": nothing in memory survives but the state file and the DB.
    import importlib

    import aiforge_core.triggers.service as svc
    importlib.reload(svc)
    svc._spawn = lambda fn, name: fn()
    svc.poll_source(source, force=True)
    assert [t.identifier for t in _external_tickets()] == first
    t = store.get(first[0])
    assert "## Follow-up" not in t.body          # no follow-up appended again


def test_jira_incremental_poll_uses_relative_time_and_allowlist(env, wire):
    fake = wire(fakes.FakeJira())
    enable("jira", projects=["ENG", "OPS"])
    service.poll_source("jira", force=True)
    first = fake.last_jql
    assert 'project in ("ENG", "OPS")' in first
    assert "currentUser()" in first and 'labels = "aiforge"' in first
    service.poll_source("jira", force=True)
    assert "updated >= -" in fake.last_jql and "statusCategory != Done" in fake.last_jql


def test_jira_cloud_uses_search_jql(env, wire, monkeypatch):
    monkeypatch.setenv("AIFORGE_JIRA_CLOUD", "1")
    fake = wire(fakes.FakeJira(cloud=True))
    enable("jira")
    _seed(fake, "jira", "label")
    service.poll_source("jira", force=True)
    assert any("/rest/api/2/search/jql" in u for _, u, _ in fake.calls)
    assert len(_external_tickets()) == 1


def test_gitlab_incremental_poll_sends_updated_after(env, wire):
    fake = wire(fakes.FakeGitlab())
    enable("gitlab")
    service.poll_source("gitlab", force=True)
    firsts = list(fake.list_params)
    assert any("labels" in p for p in firsts)
    assert any(p.get("assignee_username") == "aiforge-bot" for p in firsts)
    service.poll_source("gitlab", force=True)
    assert "updated_after" in fake.list_params[-1]


def test_gitlab_system_notes_are_not_comments(env, wire):
    fake = wire(fakes.FakeGitlab())
    enable("gitlab")
    service.poll_source("gitlab", force=True)
    fake.add_issue("grp/app", 3)
    fake.add_note("grp/app", 3, fakes.gl_user("alice"), "@aiforge do it", system=True)
    service.poll_source("gitlab", force=True)
    assert _external_tickets() == []


def test_github_pull_requests_are_skipped(env, wire):
    fake = wire(fakes.FakeGithub())
    enable("github")
    fake.add_issue("acme/app", 4, labels=["aiforge"], pr=True)
    service.poll_source("github", force=True)
    assert _external_tickets() == []


def test_github_incremental_poll_sends_since(env, wire):
    fake = wire(fakes.FakeGithub())
    enable("github")
    service.poll_source("github", force=True)
    service.poll_source("github", force=True)
    assert any("since=" in u for _, u, _ in fake.calls)


def test_not_allowlisted_project_is_never_read_or_ticketed(env, wire):
    fake = wire(fakes.FakeGitlab())
    enable("gitlab", projects=["grp/app"])
    fake.add_issue("other/secret", 1, labels=["aiforge"])
    service.poll_source("gitlab", force=True)
    assert not any("other%2Fsecret" in u or "other/secret" in u for _, u, _ in fake.calls)
    assert _external_tickets() == []


def test_disabled_source_does_nothing(env, wire):
    fake = wire(fakes.FakeJira())
    enable("jira", enabled=False)
    assert service.poll_source("jira", force=True)["skipped"] == "disabled"
    assert fake.calls == []


def test_empty_allowlist_does_nothing(env, wire):
    fake = wire(fakes.FakeJira())
    enable("jira", projects=[])
    assert "no projects" in service.poll_source("jira", force=True)["skipped"]
    assert fake.calls == []


def test_global_off_switch(env, wire, monkeypatch):
    fake = wire(fakes.FakeJira())
    enable("jira")
    monkeypatch.setenv("AIFORGE_TRIGGERS", "0")
    assert service.poll_source("jira", force=True)["skipped"] == "AIFORGE_TRIGGERS=0"
    service.tick()
    assert fake.calls == []


def test_interval_respected_without_force(env, wire):
    fake = wire(fakes.FakeJira())
    enable("jira", interval_s=600)
    service.poll_source("jira")
    n = len(fake.calls)
    assert service.poll_source("jira")["skipped"] == "not due"
    assert len(fake.calls) == n


def test_failed_poll_keeps_cursor(env, wire):
    fake = wire(fakes.FakeJira())
    enable("jira")
    service.poll_source("jira", force=True)
    cur = state.source("jira")["cursor"]
    orig = fake.route
    fake.route = lambda m, p, q, b: ({"ok": False, "error": "http 503"}
                                     if "search" in p else orig(m, p, q, b))
    r = service.poll_source("jira", force=True)
    assert not r["ok"] and state.source("jira")["cursor"] == cur
    assert state.source("jira")["last_error"]


def test_project_map_sets_ticket_project_else_left_for_routing(env, wire):
    fake = wire(fakes.FakeJira())
    enable("jira", project_map={"ENG": "BackendRepo"})
    _seed(fake, "jira", "label")
    service.poll_source("jira", force=True)
    assert _external_tickets()[0].project == "BackendRepo"


def test_unmapped_project_has_no_project_so_runner_routes_it(env, wire):
    fake = wire(fakes.FakeGithub())
    enable("github")
    _seed(fake, "github", "label")
    service.poll_source("github", force=True)
    assert _external_tickets()[0].project is None


def test_jira_attachments_downloaded_same_host_only(env, wire):
    fake = wire(fakes.FakeJira())
    enable("jira")
    fake.add_issue("ENG-9", labels=["aiforge"], attachments=[
        {"filename": "shot.png", "content": f"{fakes.JIRA}/secure/attachment/1/shot.png", "size": 7},
        {"filename": "evil.png", "content": "https://elsewhere.test/x.png", "size": 7},
    ])
    service.poll_source("jira", force=True)
    t = _external_tickets()[0]
    files = t.metadata.get("attached_files") or []
    assert [f["name"] for f in files] == ["shot.png"]
    from pathlib import Path
    assert Path(files[0]["abs_path"]).read_bytes() == b"PNGDATA"
    assert "## Attachments on the issue" in t.body


def test_body_pulls_in_comments_but_not_bot_comments(env, wire):
    fake = wire(fakes.FakeJira())
    enable("jira")
    fake.add_issue("ENG-5", description="The login times out.", labels=["aiforge"])
    fake.add_comment("ENG-5", fakes.jira_user("bob"), "Happens on Safari only")
    fake.add_comment("ENG-5", fakes.BOT_JIRA, "[AIForge] earlier status")
    service.poll_source("jira", force=True)
    body = _external_tickets()[0].body
    assert "The login times out." in body and "Happens on Safari only" in body
    assert "earlier status" not in body
    assert "ENG-5" in body


def test_identifier_is_stable_per_issue_and_matches_old_resolver():
    from aiforge_core.runtime.resolver import _identifier_for
    from aiforge_core.triggers.model import ExternalIssue
    url = "https://github.com/o/r/issues/12"
    gh = ExternalIssue(source="github", key="o/r#12", project="o/r", ref={}, url=url, title="")
    assert intake.identifier_for(gh) == _identifier_for(url)
    gl = ExternalIssue(source="gitlab", key="g/p#3", project="g/p", ref={},
                       url="https://gl/g/p/-/issues/3", title="")
    assert intake.identifier_for(gl).startswith("GL-g-p-3-")
