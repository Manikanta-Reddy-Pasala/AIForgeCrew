"""Webhooks: authentication per tracker (constant-time, refused without a
secret), loop prevention, allowlist, and a valid delivery creating the ticket
from a FRESH read of the issue (the payload is never trusted for content)."""
from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from aiforge_core.tickets import store
from aiforge_core.triggers import service, webhook
from tests.python.triggers import fakes
from tests.python.triggers.fakes import enable

SECRET = "s3cret-value"


def _sig(raw: bytes, secret=SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


# ── verify() ─────────────────────────────────────────────────────────────
def test_github_signature():
    raw = b'{"a":1}'
    assert webhook.verify("github", {"X-Hub-Signature-256": _sig(raw)}, raw, {}, SECRET)
    assert not webhook.verify("github", {"X-Hub-Signature-256": _sig(raw, "wrong")}, raw, {}, SECRET)
    assert not webhook.verify("github", {"X-Hub-Signature-256": _sig(b"other")}, raw, {}, SECRET)
    assert not webhook.verify("github", {}, raw, {}, SECRET)
    assert not webhook.verify("github", {"X-Hub-Signature-256": "sha1=abc"}, raw, {}, SECRET)


def test_gitlab_token():
    assert webhook.verify("gitlab", {"X-Gitlab-Token": SECRET}, b"{}", {}, SECRET)
    assert not webhook.verify("gitlab", {"X-Gitlab-Token": SECRET + "x"}, b"{}", {}, SECRET)
    assert not webhook.verify("gitlab", {"X-Gitlab-Token": ""}, b"{}", {}, SECRET)


def test_jira_signature_or_query_secret():
    raw = b'{"x":2}'
    assert webhook.verify("jira", {"X-Hub-Signature": _sig(raw)}, raw, {}, SECRET)
    assert webhook.verify("jira", {}, raw, {"secret": SECRET}, SECRET)
    assert not webhook.verify("jira", {}, raw, {"secret": "nope"}, SECRET)
    assert not webhook.verify("jira", {}, raw, {}, SECRET)


@pytest.mark.parametrize("source", ["jira", "gitlab", "github"])
def test_generic_header_and_no_secret(source):
    assert webhook.verify(source, {"x-aiforge-secret": SECRET}, b"{}", {}, SECRET)
    # No secret configured: nothing passes, not even an empty header.
    assert not webhook.verify(source, {"x-aiforge-secret": ""}, b"{}", {}, "")


def test_comparisons_are_constant_time(monkeypatch):
    seen = []
    real = hmac.compare_digest
    monkeypatch.setattr(hmac, "compare_digest", lambda a, b: seen.append(1) or real(a, b))
    webhook.verify("gitlab", {"X-Gitlab-Token": "x"}, b"{}", {}, SECRET)
    webhook.verify("github", {"X-Hub-Signature-256": _sig(b"{}")}, b"{}", {}, SECRET)
    assert len(seen) >= 2


# ── process_webhook() ───────────────────────────────────────────────────
def _payload(source, *, sender="alice", project=None, event=None):
    if source == "github":
        p = {"action": "labeled", "issue": {"number": 1, "title": "IGNORED TITLE"},
             "repository": {"full_name": project or "acme/app"}, "sender": {"login": sender}}
        return p, {"X-GitHub-Event": event or "issues"}
    if source == "gitlab":
        p = {"object_kind": "issue", "object_attributes": {"iid": 1, "title": "IGNORED"},
             "project": {"path_with_namespace": project or "grp/app"},
             "user": {"username": sender}}
        return p, {"X-Gitlab-Event": "Issue Hook"}
    p = {"webhookEvent": "jira:issue_updated", "user": {"name": sender},
         "issue": {"key": f"{project or 'ENG'}-1",
                   "fields": {"project": {"key": project or "ENG"}, "summary": "IGNORED"}}}
    return p, {}


def _auth(source, raw, headers):
    h = dict(headers)
    if source == "github":
        h["X-Hub-Signature-256"] = _sig(raw)
    elif source == "gitlab":
        h["X-Gitlab-Token"] = SECRET
    else:
        h["X-Hub-Signature"] = _sig(raw)
    return h


def _fake_with_issue(wire, source):
    if source == "jira":
        f = wire(fakes.FakeJira())
        f.add_issue("ENG-1", summary="Real title", labels=["aiforge"])
    elif source == "gitlab":
        f = wire(fakes.FakeGitlab())
        f.add_issue("grp/app", 1, title="Real title", labels=["aiforge"])
    else:
        f = wire(fakes.FakeGithub())
        f.add_issue("acme/app", 1, title="Real title", labels=["aiforge"])
    return f


SOURCES = ["jira", "gitlab", "github"]


@pytest.mark.parametrize("source", SOURCES)
def test_valid_delivery_creates_ticket_from_fresh_read(env, wire, source):
    _fake_with_issue(wire, source)
    enable(source, webhook_secret=SECRET)
    p, h = _payload(source)
    raw = json.dumps(p).encode()
    code, body = service.process_webhook(source, _auth(source, raw, h), raw, {})
    assert code == 202, body
    rows = store.list_tickets(None, None, None, 10)
    assert len(rows) == 1
    t = store.get(rows[0]["identifier"])
    assert t.title == "Real title"                 # not the payload's title
    # A second delivery of the same event never duplicates.
    service.process_webhook(source, _auth(source, raw, h), raw, {})
    assert len(store.list_tickets(None, None, None, 10)) == 1


@pytest.mark.parametrize("source", SOURCES)
def test_bad_signature_is_401_and_creates_nothing(env, wire, source):
    _fake_with_issue(wire, source)
    enable(source, webhook_secret=SECRET)
    p, h = _payload(source)
    raw = json.dumps(p).encode()
    h = {**h, "X-Hub-Signature-256": _sig(raw, "bad"), "X-Gitlab-Token": "bad",
         "X-Hub-Signature": _sig(raw, "bad")}
    code, _ = service.process_webhook(source, h, raw, {})
    assert code == 401
    assert store.list_tickets(None, None, None, 10) == []


@pytest.mark.parametrize("source", SOURCES)
def test_no_secret_configured_is_403(env, wire, source):
    _fake_with_issue(wire, source)
    enable(source)
    p, h = _payload(source)
    raw = json.dumps(p).encode()
    code, _ = service.process_webhook(source, _auth(source, raw, h), raw, {})
    assert code == 403


@pytest.mark.parametrize("source", SOURCES)
def test_event_from_the_bot_is_ignored(env, wire, source):
    f = _fake_with_issue(wire, source)
    enable(source, webhook_secret=SECRET)
    p, h = _payload(source, sender="aiforge-bot")
    raw = json.dumps(p).encode()
    code, body = service.process_webhook(source, _auth(source, raw, h), raw, {})
    assert code == 200 and "bot" in body["ignored"]
    assert store.list_tickets(None, None, None, 10) == []
    assert not any(m == "POST" for m, _, _ in f.calls)


@pytest.mark.parametrize("source", SOURCES)
def test_not_allowlisted_project_is_ignored(env, wire, source):
    _fake_with_issue(wire, source)
    enable(source, webhook_secret=SECRET)
    other = {"jira": "OPS", "gitlab": "evil/repo", "github": "evil/repo"}[source]
    p, h = _payload(source, project=other)
    raw = json.dumps(p).encode()
    code, body = service.process_webhook(source, _auth(source, raw, h), raw, {})
    assert code == 200 and "allowlisted" in body["ignored"]
    assert store.list_tickets(None, None, None, 10) == []


def test_global_off_and_disabled(env, wire, monkeypatch):
    _fake_with_issue(wire, "github")
    enable("github", webhook_secret=SECRET, enabled=False)
    p, h = _payload("github")
    raw = json.dumps(p).encode()
    assert service.process_webhook("github", _auth("github", raw, h), raw, {})[0] == 404
    monkeypatch.setenv("AIFORGE_TRIGGERS", "0")
    assert service.process_webhook("github", _auth("github", raw, h), raw, {})[0] == 503


def test_github_ping_and_pr_events_ignored(env, wire):
    _fake_with_issue(wire, "github")
    enable("github", webhook_secret=SECRET)
    raw = b'{"zen":"hi"}'
    code, body = service.process_webhook("github", _auth("github", raw, {"X-GitHub-Event": "ping"}), raw, {})
    assert code == 200 and body["ignored"] == "ping"
    p = {"issue": {"number": 2, "pull_request": {}}, "repository": {"full_name": "acme/app"},
         "sender": {"login": "alice"}}
    raw = json.dumps(p).encode()
    code, body = service.process_webhook("github", _auth("github", raw, {"X-GitHub-Event": "issue_comment"}), raw, {})
    assert "pull request" in body["ignored"]


def test_gitlab_note_on_merge_request_ignored(env, wire):
    _fake_with_issue(wire, "gitlab")
    enable("gitlab", webhook_secret=SECRET)
    p = {"object_kind": "note", "object_attributes": {"noteable_type": "MergeRequest"},
         "project": {"path_with_namespace": "grp/app"}, "user": {"username": "alice"}}
    raw = json.dumps(p).encode()
    code, body = service.process_webhook("gitlab", _auth("gitlab", raw, {}), raw, {})
    assert code == 200 and "not on an issue" in body["ignored"]


def test_bad_json_is_400(env, wire):
    _fake_with_issue(wire, "gitlab")
    enable("gitlab", webhook_secret=SECRET)
    code, _ = service.process_webhook("gitlab", {"X-Gitlab-Token": SECRET}, b"not json", {})
    assert code == 400


def test_webhook_comment_answer_is_folded(env, wire):
    """A reply arriving by webhook resumes the ticket without waiting for a
    poll."""
    f = _fake_with_issue(wire, "gitlab")
    enable("gitlab", webhook_secret=SECRET)
    p, h = _payload("gitlab")
    raw = json.dumps(p).encode()
    service.process_webhook("gitlab", _auth("gitlab", raw, h), raw, {})
    t = store.get(store.list_tickets(None, None, None, 5)[0]["identifier"])
    store.update_status(t.id, "blocked", metadata_patch={
        "awaiting_input": True, "clarify_questions": ["Which env?"]})
    service.process_webhook("gitlab", _auth("gitlab", raw, h), raw, {})
    assert "Which env?" in f.posted[-1][1]
    f.add_note("grp/app", 1, fakes.gl_user("alice"), "staging", created="2030-01-01T12:00:00Z")
    p2 = {"object_kind": "note", "object_attributes": {"noteable_type": "Issue"},
          "issue": {"iid": 1}, "project": {"path_with_namespace": "grp/app"},
          "user": {"username": "alice"}}
    raw2 = json.dumps(p2).encode()
    code, _ = service.process_webhook("gitlab", _auth("gitlab", raw2, {}), raw2, {})
    assert code == 202
    t = store.get(t.identifier)
    assert t.status == "todo" and "staging" in t.body
