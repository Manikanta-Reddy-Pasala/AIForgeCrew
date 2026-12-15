"""AI drafts may agree to a deadline the item itself asks for (setting
``draft_accept_deadlines``, default on) — never a new or different one."""
from __future__ import annotations

from aiforge_core.actions import enrich, settings


ITEM = {"id": "email:t1:needs_reply", "source": "email", "kind": "needs_reply",
        "title": "Review", "snippet": "Can you review the plan by Wednesday?",
        "detail": {}, "author": {"name": "Priya"}}


def _user_text(msgs):
    return "\n".join(m["content"] for m in msgs)


def test_default_on_allows_the_asked_deadline():
    assert settings.get()["draft_accept_deadlines"] is True
    txt = _user_text(enrich._draft_messages(ITEM))
    assert "may agree to do it by THAT deadline" in txt
    assert "Never move, shorten or invent a deadline" in txt
    sys_txt = enrich.build_messages(ITEM)[0]["content"] if hasattr(enrich, "build_messages") else ""
    assert "THAT deadline" in sys_txt


def test_off_keeps_the_strict_rule():
    settings.put({"draft_accept_deadlines": False})
    assert settings.get()["draft_accept_deadlines"] is False
    txt = _user_text(enrich._draft_messages(ITEM))
    assert "THAT deadline" not in txt and "Never add a commitment" in txt


def test_grounding_check_still_strips_a_new_date():
    src = "Can you review the plan by Wednesday?"
    assert enrich.ungrounded("Yes, I'll have it reviewed by Wednesday.", src) == []
    assert enrich.ungrounded("Yes, I'll have it reviewed by Friday.", src)


def test_off_regenerates_a_draft_that_agrees_to_the_asked_deadline():
    settings.put({"draft_accept_deadlines": False})
    notes = []

    def regen(note):
        notes.append(note)
        return "Thanks, I'll look at it and confirm the timing."
    out = enrich.guard_deadlines("Yes, I'll review it by Wednesday.", "", regen)
    assert out == "Thanks, I'll look at it and confirm the timing."
    assert "wednesday" in notes[0].lower()


def test_off_strips_when_regenerate_still_agrees():
    settings.put({"draft_accept_deadlines": False})
    out = enrich.guard_deadlines("Got it. I'll review it by Wednesday.", "",
                                 lambda note: "Sure, by Wednesday EOD.")
    assert out == ""  or out is None or "wednesday" not in out.lower()


def test_off_allows_a_time_from_the_users_instructions():
    settings.put({"draft_accept_deadlines": False})
    t = "Yes, I'll review it by Wednesday."
    assert enrich.guard_deadlines(t, "say yes, Wednesday is fine", lambda n: "x") == t


def test_on_leaves_draft_alone():
    t = "Yes, I'll review it by Wednesday."
    assert enrich.guard_deadlines(t, "", lambda n: "x") == t
