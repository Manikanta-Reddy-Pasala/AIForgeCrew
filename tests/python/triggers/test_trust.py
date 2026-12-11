"""Only people who can write to the repo / project may start work by
@mention — on GitHub (repo permission) and GitLab (access level)."""
from __future__ import annotations

import pytest

from aiforge_core.triggers import service, trust
from aiforge_core.triggers.model import ExternalComment, ExternalUser
from tests.python.triggers import fakes
from tests.python.triggers.fakes import enable
from tests.python.triggers.test_poll_sources import _external_tickets


def _mention_github(fake, login, association, uid=61):
    fake.add_issue("acme/app", 1)
    fake.add_comment("acme/app", 1, fakes.gh_user(login, uid), "@aiforge add a retry",
                     association=association)


def _mention_gitlab(fake, uid):
    fake.add_issue("grp/app", 1)
    fake.add_note("grp/app", 1, fakes.gl_user("dev", uid), "@aiforge add a retry")


def _perm_calls(fake):
    return [u for _, u, _ in fake.calls if "/permission" in u or "/members/all/" in u]


# ── GitHub ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("association,perm,want", [
    ("OWNER", None, 1),            # owner: no lookup needed
    ("MEMBER", "write", 1),
    ("MEMBER", "maintain", 1),
    ("MEMBER", "read", 0),         # org member, read-only on this repo
    ("MEMBER", "triage", 0),
    ("COLLABORATOR", "admin", 1),
    ("COLLABORATOR", "read", 0),   # read-only outside collaborator
    ("COLLABORATOR", None, 0),     # lookup 404
    ("CONTRIBUTOR", "write", 0),   # never asked
    ("NONE", "write", 0),
])
def test_github_mention_needs_write(env, wire, association, perm, want):
    fake = wire(fakes.FakeGithub())
    enable("github")
    service.poll_source("github", force=True)
    fake.perms["eve"] = perm
    _mention_github(fake, "eve", association)
    service.poll_source("github", force=True)
    assert len(_external_tickets()) == want
    asked = _perm_calls(fake)
    if association in ("MEMBER", "COLLABORATOR"):
        assert asked and asked[0].endswith("/repos/acme/app/collaborators/eve/permission")
    else:
        assert asked == []


def test_github_failed_lookup_is_untrusted_and_retried(env, wire):
    fake = wire(fakes.FakeGithub())
    enable("github")
    service.poll_source("github", force=True)
    _mention_github(fake, "eve", "MEMBER")
    orig = fake.route

    def flaky(method, path, q, body):
        if path.endswith("/permission"):
            return {"ok": False, "error": "http 502"}
        return orig(method, path, q, body)
    fake.route = flaky
    service.poll_source("github", force=True)
    assert _external_tickets() == []
    fake.route = orig                       # tracker back: next poll asks again
    service.poll_source("github", force=True)
    assert len(_external_tickets()) == 1


def test_comments_without_a_mention_cost_no_lookup(env, wire):
    fake = wire(fakes.FakeGithub())
    enable("github")
    service.poll_source("github", force=True)
    fake.add_issue("acme/app", 1)
    for i in range(5):
        fake.add_comment("acme/app", 1, fakes.gh_user(f"u{i}", 70 + i), "just chatting")
    service.poll_source("github", force=True)
    assert _perm_calls(fake) == []


# ── GitLab ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("level,want", [
    (50, 1), (40, 1), (30, 1),     # owner / maintainer / developer
    (20, 0), (10, 0), (5, 0),      # reporter / guest / minimal
    (None, 0),                     # not a member (404) — public project
])
def test_gitlab_mention_needs_developer(env, wire, level, want):
    fake = wire(fakes.FakeGitlab())
    enable("gitlab")
    service.poll_source("gitlab", force=True)
    fake.access[77] = level
    _mention_gitlab(fake, 77)
    service.poll_source("gitlab", force=True)
    assert len(_external_tickets()) == want
    asked = _perm_calls(fake)
    assert asked and asked[0].endswith("/projects/grp%2Fapp/members/all/77")


def test_gitlab_answer_is_cached_between_polls(env, wire):
    fake = wire(fakes.FakeGitlab())
    enable("gitlab")
    service.poll_source("gitlab", force=True)
    fake.access[77] = 20
    _mention_gitlab(fake, 77)
    service.poll_source("gitlab", force=True)
    service.poll_source("gitlab", force=True)
    assert len(_perm_calls(fake)) == 1


def test_allowed_authors_still_overrides(env, wire):
    fake = wire(fakes.FakeGitlab())
    enable("gitlab", allowed_authors=["dev"])
    service.poll_source("gitlab", force=True)
    fake.access[77] = None                  # not a member, but named
    _mention_gitlab(fake, 77)
    service.poll_source("gitlab", force=True)
    assert len(_external_tickets()) == 1
    assert _perm_calls(fake) == []


# ── model ─────────────────────────────────────────────────────────────────
def test_trust_check_runs_once_and_errors_mean_no():
    calls = []

    def check():
        calls.append(1)
        return True
    c = ExternalComment(id="1", author=ExternalUser(), body="", trust_check=check)
    assert c.is_trusted() is True and c.is_trusted() is True
    assert calls == [1]

    def boom():
        raise RuntimeError("down")
    assert ExternalComment(id="2", author=ExternalUser(), body="",
                           trust_check=boom).is_trusted() is False
    assert ExternalComment(id="3", author=ExternalUser(), body="").is_trusted() is None


def test_cache_is_bounded():
    trust.clear()
    for i in range(trust._MAX + 10):
        trust._store(("x", i), True)
    assert len(trust._cache) <= trust._MAX
    trust.clear()
