"""Being @tagged in an email makes an item wherever my address is, and the AI
read says who tagged me, what is asked and what to note."""
from __future__ import annotations

import json

import pytest

from aiforge_core.actions import enrich
from aiforge_core.actions.sources.email import tag_re
from tests.python.actions.test_email_source import FakeIMAP, ago, mail, make

SINCE = ago(7 * 24 * 60)
GROUP = ", ".join(f"p{i}@acme.io" for i in range(8))


def scan(*raws, sent=None):
    return make(FakeIMAP({"INBOX": dict(enumerate(raws, 1)), "Sent": sent or {}})).scan(SINCE, None)[0]


@pytest.mark.parametrize("text,hit", [
    ("@Ravi Sharma<mailto:ravi.sharma@acme.io> please check", True),
    ("@Sharma, Ravi can you", True), ("@ravi please check", True), ("hi @Ravi, ok?", True),
    ("@Ravi Kumar please check", False), ("@Ravindra ok", False),
    ("ravi.sharma@acme.io", False), ("mail x@ravi.com", False),
    ("@Ravi Kumar<mailto:ravi.kumar@acme.io> check", False),
])
def test_tag_forms(text, hit):
    assert bool(tag_re(["ravi.sharma@acme.io"]).search(text)) is hit


@pytest.mark.parametrize("body,ctype", [
    ("Team, @Mani P<mailto:mani@acme.io> please approve.", "text/plain; charset=utf-8"),
    ('<p>Team, <a href="mailto:mani@acme.io"><span>@Mani P</span></a> please approve.</p>',
     "text/html; charset=utf-8"),
])
def test_tag_in_group_mail_waits_on_me(body, ctype):
    (it,) = scan(mail("t1@x", to=GROUP, body=body, ctype=ctype))
    assert it.needs_reply and it.detail["mentioned"] is True
    assert "tagged (@) in it: yes" in enrich.item_text(it.to_dict())


def test_untagged_group_mail_and_a_quoted_tag_make_no_item():
    tag = "@Mani P<mailto:mani@acme.io> old"
    assert scan(mail("t1@x", to=GROUP, body="no tag")) == []
    assert scan(mail("t2@x", to=GROUP, body=f"fine\r\n\r\nOn Monday Bob wrote:\r\n> {tag}")) == []


def test_answered_tag_no_longer_waits():
    (it,) = scan(mail("t1@x", to=GROUP, body="@Mani P<mailto:mani@acme.io> ok?", at=ago(50)))
    assert it.needs_reply
    assert scan(mail("t1@x", to=GROUP, body="@Mani P<mailto:mani@acme.io> ok?", at=ago(50)),
                sent={1: mail("t2@x", frm="mani@acme.io", to="diego@vendor.com", at=ago(5),
                              irt="t1@x", refs="t1@x")}) == []


def test_automated_tag_is_important_not_waiting():
    (it,) = scan(mail("t1@x", frm="noreply@tool.io", to=GROUP,
                      body="Bob: @Mani P<mailto:mani@acme.io> look"))
    assert not it.needs_reply and it.detail["reason"] == "you are tagged"


def test_ai_reads_far_into_the_mail_and_gives_a_note(monkeypatch):
    seen = []
    monkeypatch.setattr(enrich, "llm_fn", lambda m, **k: seen.append(m) or json.dumps(
        {"summary": "Bob tagged you.", "note": "Server is down on Sunday", "ask": None}))
    (it,) = scan(mail("t1@x", body="word " * 250 + "FAR-AWAY"))
    out = enrich.enrich(it.to_dict())
    assert out["note"] == "Server is down on Sunday" and out["ask"] is None
    assert "FAR-AWAY" in seen[0][1]["content"] and '"note"' in seen[0][1]["content"]


def test_waiting_mail_gets_a_draft_when_the_model_left_it_out(monkeypatch):
    outs = [json.dumps({"summary": "Diego asks.", "reply_expected": False}), "Yes, that works."]
    monkeypatch.setattr(enrich, "llm_fn", lambda m, **k: outs.pop(0))
    (it,) = scan(mail("t1@x"))
    assert enrich.enrich(it.to_dict())["draft_reply"] == "Yes, that works."


def test_a_failed_draft_keeps_the_summary(monkeypatch):
    def llm(m, **k):
        if "Return this JSON" in m[-1]["content"]:
            return json.dumps({"summary": "Diego asks."})
        raise RuntimeError("busy")
    monkeypatch.setattr(enrich, "llm_fn", llm)
    (it,) = scan(mail("t1@x"))
    out = enrich.enrich(it.to_dict())
    assert out["summary"] == "Diego asks." and out["draft_reply"] is None
