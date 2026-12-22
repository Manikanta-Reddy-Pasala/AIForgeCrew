"""Recent mail by topic: grouping by number, nothing invented or lost, kept
until the mail changes."""
from __future__ import annotations

import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.actions import enrich, mail_topics, store
from aiforge_core.api.routes import actions as routes


def thread(subject, *, hours=1.0, frm="Bob", mine=False, text="hello"):
    at = time.time() - hours * 3600
    return {"subject": subject, "last_at": at,
            "msgs": [{"from_name": frm, "from": "b@x.io", "at": at, "text": text, "mine": mine}]}


def put(**threads):
    store.patch_source("email", cursor={"threads": threads})


def rows(n):
    put(**{f"k{i}": thread(f"S{i}", hours=i) for i in range(1, n + 1)})
    return mail_topics.threads("7d")


def topic(name, *mails, **kw):
    return {"topic": name, "summary": f"About {name}.", "mails": list(mails), **kw}


@pytest.fixture
def llm(monkeypatch):
    calls, outs = [], []

    def fn(messages, **_k):
        calls.append(messages[-1]["content"])
        out = outs.pop(0)
        if isinstance(out, Exception):
            raise out
        return json.dumps({"topics": out})
    monkeypatch.setattr(enrich, "llm_fn", fn)
    fn.calls, fn.outs = calls, outs
    return fn


def test_threads_are_recent_incoming_newest_first():
    put(a=thread("old", hours=24 * 9), b=thread("two", hours=2), c=thread("one"),
        d=thread("only mine", mine=True))
    assert [r["subject"] for r in mail_topics.threads("7d")] == ["one", "two"]


def test_wrong_repeated_and_missing_numbers(llm):
    llm.outs.append([topic("Release", 1, "#2", 99, "x", action="null", note="Friday"),
                     topic("Copy", 2), topic("", 3)])
    topics, error = mail_topics.build(rows(4))
    assert not error
    assert [(t["topic"], [m["subject"] for m in t["mails"]]) for t in topics] == [
        ("Release", ["S1", "S2"]), ("Other", ["S3", "S4"])]
    assert topics[0]["action"] is None and topics[0]["note"] == "Friday"
    assert "text" not in topics[0]["mails"][0]


def test_batches_share_topics_and_one_may_fail(llm, monkeypatch):
    monkeypatch.setattr(mail_topics, "_BATCH_CHARS", 60)      # one mail each
    llm.outs += [[topic("Release", 1)], RuntimeError("busy"), [topic("release", 3)]]
    topics, error = mail_topics.build(rows(3))
    assert error == "busy" and "Release" in llm.calls[2]
    assert [(t["topic"], len(t["mails"])) for t in topics] == [("Release", 2), ("Other", 1)]


def test_view_goes_stale_with_new_mail_and_routes(llm, monkeypatch):
    app = FastAPI()
    app.include_router(routes.router)
    c = TestClient(app)
    monkeypatch.setattr("aiforge_core.runtime.background.spawn", lambda fn, **k: fn() or True)
    url = "/api/actions/mail-topics"
    rows(1)
    assert c.get(url).json()["stale"] is True
    llm.outs.append([topic("Release", 1)])
    assert c.post(url).json() == {"started": True}
    got = c.get(url).json()
    assert got["topics"][0]["topic"] == "Release" and not got["stale"] and not got["running"]
    rows(2)
    assert c.get(url).json()["stale"] is True
    assert c.get(url + "?window=year").status_code == 400
    monkeypatch.setattr(enrich, "llm_fn", None)
    monkeypatch.setattr(enrich, "model_role", lambda: None)
    assert c.post(url).status_code == 409


def test_no_mail_calls_no_model(llm):
    assert mail_topics.build([]) == ([], "") and not llm.calls
