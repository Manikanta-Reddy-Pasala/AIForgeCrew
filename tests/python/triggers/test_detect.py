"""Trigger detection: assign / label / @mention, loop prevention, baseline,
dedupe and who may trigger — pure functions, no I/O."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from aiforge_core.triggers import detect
from aiforge_core.triggers.model import (
    MARKER, ExternalComment, ExternalIssue, ExternalUser, parse_ts,
)

CFG = {"label": "aiforge", "keyword": "@aiforge", "bot_user": "", "allowed_authors": []}
BOTS = {"aiforge-bot", "acc-bot"}
HUMAN = ExternalUser(ids=("alice",), display="Alice")
BOT = ExternalUser(ids=("aiforge-bot",), display="AIForge Bot")


def _issue(**kw) -> ExternalIssue:
    base = dict(source="jira", key="ENG-1", project="ENG", ref={"key": "ENG-1"},
                url="https://j/browse/ENG-1", title="t")
    base.update(kw)
    return ExternalIssue(**base)


def _c(cid, body, author=HUMAN, created="2030-01-01T00:00:00Z", trusted=None):
    return ExternalComment(id=cid, author=author, body=body, created=created,
                           trusted=trusted)


def test_assign_to_bot_triggers():
    out = detect.detect(_issue(assignees=[BOT]), CFG, BOTS)
    assert [t.kind for t in out] == ["assign"]


def test_assigned_to_someone_else_does_not():
    assert detect.detect(_issue(assignees=[HUMAN]), CFG, BOTS) == []


def test_assign_needs_a_known_bot():
    assert detect.detect(_issue(assignees=[BOT]), CFG, set()) == []


def test_bot_user_setting_is_a_bot_id():
    bots = detect.bot_ids({"bot_user": "Robo"}, ["x"])
    assert bots == {"robo", "x"}
    assert detect.detect(_issue(assignees=[ExternalUser(ids=("robo",))]), CFG, bots)


@pytest.mark.parametrize("label", ["aiforge", "AIForge", " aiforge "])
def test_label_matches_case_insensitively(label):
    out = detect.detect(_issue(labels=[label]), CFG, BOTS)
    assert [t.kind for t in out] == ["label"]


def test_other_label_does_not_trigger():
    assert detect.detect(_issue(labels=["aiforge-later", "bug"]), CFG, BOTS) == []


def test_mention_carries_instruction_and_comment():
    out = detect.detect(_issue(comments=[_c("5", "@aiforge please fix the login timeout")]),
                        CFG, BOTS)
    assert len(out) == 1
    t = out[0]
    assert t.kind == "mention" and t.comment_id == "5" and t.by == "Alice"
    assert t.instruction == "please fix the login timeout"


@pytest.mark.parametrize("body,expected", [
    ("@aiforge: add tests", "add tests"),
    ("Hey @AIForge do it", "do it"),
    ("@aiforge", ""),
    ("@aiforge fix\n> quoted old text\nmore", "fix\nmore"),
])
def test_mention_instruction_forms(body, expected):
    assert detect.mention_instruction(body, "@aiforge") == expected


@pytest.mark.parametrize("body", [
    "mail me at ops@aiforge.io", "ping @aiforgebot", "@aiforge-team look",
    "no mention here",
])
def test_not_a_mention(body):
    assert detect.mention_instruction(body, "@aiforge") is None


def test_keyword_without_at_is_normalised_by_config():
    from aiforge_core.triggers import config
    assert config._norm({"keyword": "robot"})["keyword"] == "@robot"


def test_bot_comment_never_triggers_loop_prevention():
    issue = _issue(comments=[_c("1", "@aiforge do it", author=BOT)])
    assert detect.detect(issue, CFG, BOTS) == []


@pytest.mark.parametrize("body", [f"{MARKER} Started work @aiforge",
                                  f"\\{MARKER} Done @aiforge"])
def test_marker_comment_never_triggers_even_without_bot_identity(body):
    issue = _issue(comments=[_c("1", body)])
    assert detect.detect(issue, CFG, set()) == []


def test_mentions_before_baseline_are_history():
    base = datetime(2026, 6, 1, tzinfo=timezone.utc)
    issue = _issue(comments=[_c("1", "@aiforge old ask", created="2026-01-01T00:00:00Z"),
                             _c("2", "@aiforge new ask", created="2026-07-01T00:00:00Z")])
    out = detect.detect(issue, CFG, BOTS, baseline=base)
    assert [t.comment_id for t in out] == ["2"]


def test_handled_comments_are_not_retriggered():
    issue = _issue(comments=[_c("1", "@aiforge a"), _c("2", "@aiforge b")])
    out = detect.detect(issue, CFG, BOTS, handled={"1"})
    assert [t.comment_id for t in out] == ["2"]


def test_untrusted_github_commenter_cannot_trigger():
    issue = _issue(source="github", comments=[_c("1", "@aiforge rm everything", trusted=False),
                                              _c("2", "@aiforge real ask", trusted=True)])
    assert [t.comment_id for t in detect.detect(issue, CFG, BOTS)] == ["2"]


def test_allowed_authors_is_the_whole_answer():
    cfg = {**CFG, "allowed_authors": ["bob"]}
    bob = ExternalUser(ids=("bob",), display="Bob")
    issue = _issue(comments=[_c("1", "@aiforge x"), _c("2", "@aiforge y", author=bob,
                                                       trusted=False)])
    assert [t.comment_id for t in detect.detect(issue, cfg, BOTS)] == ["2"]


def test_all_three_at_once():
    issue = _issue(assignees=[BOT], labels=["aiforge"], comments=[_c("1", "@aiforge go")])
    assert [t.kind for t in detect.detect(issue, CFG, BOTS)] == ["assign", "label", "mention"]


@pytest.mark.parametrize("raw", ["2026-12-11T09:30:00.000+0000", "2026-12-11T09:30:00Z",
                                 "2026-12-11T13:30:00+04:00", "2026-12-11T09:30:00"])
def test_tracker_timestamps_parse_to_utc(raw):
    assert parse_ts(raw) == datetime(2026, 12, 11, 9, 30, tzinfo=timezone.utc)


def test_bad_timestamp_is_none():
    assert parse_ts("yesterday") is None and parse_ts("") is None
