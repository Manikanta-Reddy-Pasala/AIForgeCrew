"""The one "waiting on you" rule every source uses."""
from __future__ import annotations

from aiforge_core.actions.unanswered import Me, needs_reply

ME = {"ids": ["acc-me", "mani.k"], "names": ["Mani K", "mani.k"],
      "emails": ["mani.k@acme.io"], "display": "Mani K"}


def m(author, at, text="", **kw):
    return {"author": author, "at": at, "text": text, **kw}


def test_mention_not_answered_waits_since_the_mention():
    t = [m("priya", 1, "context"), m("arjun", 2, "@Mani can you confirm?"),
         m("priya", 3, "bump")]
    assert needs_reply(t, ME) == (True, 2)


def test_answered_mention_does_not_wait():
    t = [m("arjun", 1, "@Mani ?"), m("acc-me", 2, "yes")]
    assert needs_reply(t, ME) == (False, None)


def test_last_message_mine_never_waits():
    t = [m("arjun", 1, "[~accountid:acc-me] ping"), m({"accountId": "acc-me"}, 5)]
    assert needs_reply(t, ME) == (False, None)


def test_new_question_after_my_answer_waits_from_the_new_one():
    t = [m("arjun", 1, "@Mani K one"), m("mani.k", 2, "done"),
         m("arjun", 3, "thanks"), m("arjun", 4, "[~mani.k] another one?")]
    assert needs_reply(t, ME) == (True, 4)


def test_not_involving_me_does_not_wait():
    t = [m("arjun", 1, "@Priya please check"), m("priya", 2, "ok")]
    assert needs_reply(t, ME) == (False, None)


def test_reply_to_me_and_direct_mail():
    assert needs_reply([m("mani.k", 1), m("x", 2, reply_to="acc-me")], ME) == (True, 2)
    assert needs_reply([m("x", 3, to=["mani.k@acme.io"])], ME) == (True, 3)
    assert needs_reply([m("x", 4, direct=True)], ME) == (True, 4)
    assert needs_reply([m("x", 5, mentions=["acc-me"])], ME) == (True, 5)


def test_word_boundary_and_no_identity():
    assert not Me(ME).mentioned_in("@Manish please")
    assert Me(ME).mentioned_in("hey @mani, ok?")
    assert needs_reply([m("x", 1, "@Mani")], {}) == (False, None)
    assert needs_reply([], ME) == (False, None)


def test_email_handle_is_not_an_at_mention_but_matches_author():
    me = Me(ME)
    assert me.is_me({"emailAddress": "MANI.K@acme.io"})
    assert not me.mentioned_in("write to mani.k@acme.io.backup")  # no '@mani.k@…'
