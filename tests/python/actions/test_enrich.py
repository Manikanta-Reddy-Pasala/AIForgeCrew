"""AI enrichment: parsing, contract clamping, context, background pass
(bounded, skips unchanged), store migration, /enrich + /draft endpoints.
A fake LLM is injected through ``enrich.llm_fn`` — no model is called."""
from __future__ import annotations

import json
import sqlite3
import time
import urllib.parse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.actions import enrich, scanner, settings, store
from aiforge_core.actions.model import ActionItem, person
from aiforge_core.api.routes import actions as routes

GOOD = {
    "summary": "Arjun asks whether the productTxn migration needs a backfill.",
    "ask": "Confirm if a backfill is needed before Friday",
    "reply_expected": True, "due": "Friday", "priority": "high",
    "why": "Release is blocked until answered",
    "key_points": ["migration touches productTxn", "release on Friday"],
    "decision_needed": "Backfill now or after release?",
    "options": [{"label": "Backfill now", "detail": "safer, 1 day"},
                {"label": "After release", "detail": "faster"}],
    "suggested_actions": [{"label": "Reply", "kind": "reply"},
                          {"label": "Ship it", "kind": "deploy"}],
    "draft_reply": "Yes, let's backfill now.\n\nBest regards,\n[Your Name]",
    "context": [{"title": "evil", "url": "https://evil.example/x", "source": "jira"}],
}


class FakeLLM:
    def __init__(self, out):
        self.out = out
        self.calls = []

    def __call__(self, messages, *, max_tokens, timeout_s):
        self.calls.append(messages)
        out = self.out(messages) if callable(self.out) else self.out
        if isinstance(out, Exception):
            raise out
        return out


@pytest.fixture
def llm(monkeypatch):
    f = FakeLLM(json.dumps(GOOD))
    monkeypatch.setattr(enrich, "llm_fn", f)
    return f


def item(native="AF-512#7", kind="mention", *, source="jira", needs_reply=True,
         text="@Mani the migration touches productTxn — backfill? see AF-519",
         at=None, **detail):
    d = {"issue_key": native.split("#")[0], "comment_id": "7",
         "thread": [{"who": "Arjun Mehta", "at": time.time() - 100,
                     "text": text, "mine": False, "target": True}], **detail}
    return ActionItem(id=f"{source}:{native}:{kind}", source=source, kind=kind,
                      section="New comments", title=f"{native} · DC stock",
                      url=f"https://jira.example/browse/{native.split('#')[0]}",
                      author=person("Arjun Mehta"),
                      occurred_at=at if at is not None else time.time() - 100,
                      needs_reply=needs_reply,
                      waiting_since=time.time() - 100 if needs_reply else None,
                      snippet=text, detail=d)


# ── parse ────────────────────────────────────────────────────────────────
def test_parse_plain_fenced_and_prose():
    assert enrich.parse(json.dumps({"summary": "a"})) == {"summary": "a"}
    fenced = "Here you go:\n```json\n{\"summary\": \"b\", \"priority\": \"low\",}\n```\nthanks"
    assert enrich.parse(fenced) == {"summary": "b", "priority": "low"}
    think = "<think>hmm {not json}</think>{\"summary\": \"c\"}"
    assert enrich.parse(think) == {"summary": "c"}


def test_parse_truncated_and_broken():
    cut = '{"summary": "Cut off reply", "key_points": ["one", "tw'
    got = enrich.parse(cut)
    assert got["summary"] == "Cut off reply" and got["key_points"][0] == "one"
    broken = '{"summary": "Only summary survives", "ask": ??? }'
    assert enrich.parse(broken) == {"summary": "Only summary survives"}
    assert enrich.parse("The thread asks for a backfill decision by Friday.") == {
        "summary": "The thread asks for a backfill decision by Friday."}
    assert enrich.parse("") is None and enrich.parse("{{{") is None


# ── clamp ────────────────────────────────────────────────────────────────
def test_clamp_contract_shape_and_limits():
    raw = dict(GOOD, key_points=[f"p{i}" for i in range(9)],
               options=[{"label": f"o{i}", "detail": "d"} for i in range(7)],
               priority="URGENT", summary="x" * 5000, due="null",
               reply_expected="yes")
    a = enrich.clamp(raw, item().to_dict())
    assert set(a) == {"summary", "ask", "note", "reply_expected", "due", "priority", "why",
                      "key_points", "decision_needed", "options",
                      "suggested_actions", "draft_reply", "context", "enriched_at"}
    assert len(a["summary"]) <= 700 and a["priority"] == "high"
    assert a["due"] is None and a["reply_expected"] is True
    assert len(a["key_points"]) == 5 and len(a["options"]) == 4
    assert a["suggested_actions"] == [{"label": "Reply", "kind": "reply"}]
    assert a["draft_reply"] == "Yes, let's backfill now."
    # the model's own "context" is ignored; nothing invented
    assert all("evil" not in c["url"] for c in a["context"])


def test_clamp_defaults_and_no_options_without_decision():
    a = enrich.clamp({"summary": "s", "options": [{"label": "x"}]},
                     item(needs_reply=False).to_dict())
    assert a["options"] == [] and a["decision_needed"] is None
    assert a["priority"] == "medium" and a["reply_expected"] is False
    assert a["draft_reply"] is None and a["key_points"] == []
    assert [x["kind"] for x in a["suggested_actions"]] == ["open", "done"]


def test_context_only_from_text_and_store():
    other = item("AF-519", "assigned", needs_reply=False, text="x")
    other.title = "AF-519 · Scan comments"
    store.upsert([other])
    it = item(text="see AF-519 and AF-999 and https://wiki.example/wiki/spaces/X/pages/1 .")
    ctx = enrich.context_for(it.to_dict())
    assert {"title": "AF-519 · Scan comments",
            "url": "https://jira.example/browse/AF-519", "source": "jira"} in ctx
    assert {"title": "https://wiki.example/wiki/spaces/X/pages/1",
            "url": "https://wiki.example/wiki/spaces/X/pages/1",
            "source": "confluence"} in ctx
    assert not any("AF-999" in c["url"] for c in ctx)      # unknown key: no link
    assert not any(c["url"].endswith("/AF-512") for c in ctx)   # not itself


def test_prompt_has_thread_identity_and_today():
    store.patch_source("jira", identity={"display": "Mani K", "emails": ["m@x.io"]})
    msgs = enrich.build_messages(item().to_dict(), today="Tuesday 2026-12-15")
    u = msgs[-1]["content"]
    assert "Tuesday 2026-12-15" in u and "Mani K" in u and "m@x.io" in u
    assert "Arjun Mehta" in u and "backfill?" in u and "message to act on" in u


# ── store ────────────────────────────────────────────────────────────────
def test_store_migrates_old_db(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""CREATE TABLE items (id TEXT PRIMARY KEY, source TEXT NOT NULL,
      kind TEXT NOT NULL, section TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
      url TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '{}',
      container TEXT NOT NULL DEFAULT '', occurred_at REAL NOT NULL DEFAULT 0,
      needs_reply INTEGER NOT NULL DEFAULT 0, waiting_since REAL,
      snippet TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '{}',
      ai_summary TEXT, state TEXT NOT NULL DEFAULT 'new', prev_state TEXT,
      snoozed_until REAL, first_seen REAL NOT NULL, updated_at REAL NOT NULL);
      INSERT INTO items (id, source, kind, first_seen, updated_at)
      VALUES ('jira:A-1:assigned', 'jira', 'assigned', 1, 1);""")
    con.commit()
    con.close()
    monkeypatch.setenv("AIFORGE_ACTIONS_DB_PATH", str(path))
    got = store.get("jira:A-1:assigned")
    assert got["ai"] is None and got["ai_error"] is None
    assert store.set_ai("jira:A-1:assigned", {"summary": "s"}, "h")
    got = store.get("jira:A-1:assigned")
    assert got["ai"] == {"summary": "s"} and got["ai_summary"] == "s"
    assert "ai_hash" not in got


def test_replied_detail_survives_rescan():
    a = item()
    store.upsert([a])
    store.patch_detail(a.id, {"replied": {"at": 1.0, "url": "u"}})
    store.upsert([a])
    assert store.get(a.id)["detail"]["replied"] == {"at": 1.0, "url": "u"}


# ── run ──────────────────────────────────────────────────────────────────
def test_enrich_item_stores_and_skips_unchanged(llm):
    a = item()
    store.upsert([a])
    got = enrich.enrich_item(a.id)
    assert got["ai"]["summary"].startswith("Arjun asks") and len(llm.calls) == 1
    assert got["ai"]["context"] == [] or all(c["url"] for c in got["ai"]["context"])
    enrich.enrich_item(a.id)
    assert len(llm.calls) == 1                 # unchanged content: no call
    enrich.enrich_item(a.id, force=True)
    assert len(llm.calls) == 2


def test_enrich_error_lands_on_item(monkeypatch):
    monkeypatch.setattr(enrich, "llm_fn", FakeLLM(RuntimeError("model down")))
    a = item()
    store.upsert([a])
    got = enrich.enrich_item(a.id)
    assert got["ai"] is None and "model down" in got["ai_error"]


def test_background_bounded_and_skips_unchanged(llm, monkeypatch):
    monkeypatch.setenv("AIFORGE_ACTIONS_ENRICH_MAX", "3")
    items = [item(f"AF-{i}#1", at=time.time() - i) for i in range(5)]
    items.append(item("AF-90#1", "status_change", needs_reply=False))  # not a candidate
    store.upsert(items)
    r1 = enrich.enrich_pending()
    assert r1["enriched"] == 3 and len(llm.calls) == 3
    r2 = enrich.enrich_pending()
    assert r2["enriched"] == 2 and r2["skipped"] == 3
    r3 = enrich.enrich_pending()
    assert r3["enriched"] == 0 and len(llm.calls) == 5
    # changed content → enriched again
    changed = items[0]
    changed.detail = dict(changed.detail, thread=changed.detail["thread"]
                          + [{"who": "Arjun Mehta", "at": time.time(), "text": "ping?"}])
    store.upsert([changed])
    assert enrich.enrich_pending()["enriched"] == 1
    assert store.get("jira:AF-90#1:status_change")["ai"] is None


def test_background_failed_item_not_retried_at_once(monkeypatch):
    f = FakeLLM(RuntimeError("boom"))
    monkeypatch.setattr(enrich, "llm_fn", f)
    store.upsert([item()])
    assert enrich.enrich_pending()["failed"] == 1
    assert enrich.enrich_pending()["skipped"] == 1 and len(f.calls) == 1


def test_background_off_by_setting_or_no_model(llm, monkeypatch):
    store.upsert([item()])
    settings.put({"ai_enrich": False})
    assert enrich.enrich_pending().get("off") and not llm.calls
    assert enrich.kick() is None
    settings.put({"ai_enrich": True})
    monkeypatch.setattr(enrich, "llm_fn", None)
    monkeypatch.setattr(enrich, "model_role", lambda: None)
    assert enrich.enrich_pending().get("off")


def test_scan_kicks_background_enrich(llm, monkeypatch):
    from aiforge_core.actions.sources import Source, register

    @register
    class Fake(Source):
        name = "email"
        label = "Email"

        def configured(self):
            return True

        def identity(self):
            return {"ok": True, "ids": ["me"], "display": "Me"}

        def scan(self, since, cursor):
            return [item("m1", "needs_reply", source="email")], None

    started = []
    real = enrich.kick
    monkeypatch.setattr(enrich, "kick", lambda: started.append(real()) or started[-1])
    res = scanner.scan_one("email")
    assert res["ok"] and started and started[0] is not None
    started[0].join(10)
    assert store.get("email:m1:needs_reply")["ai"]["priority"] == "high"


# ── routes ───────────────────────────────────────────────────────────────
@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def q(i: str) -> str:
    return urllib.parse.quote(i, safe="")


def test_enrich_endpoint(client, llm):
    a = item()
    store.upsert([a])
    r = client.post(f"/api/actions/items/{q(a.id)}/enrich", params={"force": 1})
    assert r.status_code == 200
    ai = r.json()["ai"]
    assert ai["ask"].startswith("Confirm") and ai["options"][0]["label"] == "Backfill now"
    assert client.post(f"/api/actions/items/{q('jira:nope:x')}/enrich").status_code == 404


def test_enrich_endpoint_no_model(client, monkeypatch):
    monkeypatch.setattr(enrich, "llm_fn", None)
    monkeypatch.setattr(enrich, "model_role", lambda: None)
    store.upsert([item()])
    r = client.post(f"/api/actions/items/{q(item().id)}/enrich")
    assert r.status_code == 409


def test_draft_endpoint(client, monkeypatch):
    f = FakeLLM("```\nSure — backfill now, I'll run it today.\n\nThanks,\n[Your Name]\n```")
    monkeypatch.setattr(enrich, "llm_fn", f)
    a = item()
    store.upsert([a])
    r = client.post(f"/api/actions/items/{q(a.id)}/draft",
                    json={"tone": "formal", "instructions": "say today"})
    assert r.status_code == 200
    assert r.json() == {"draft": "Sure — backfill now, I'll run it today."}
    prompt = f.calls[0][-1]["content"]
    assert "Formal" in prompt and "say today" in prompt and "backfill?" in prompt
    assert client.post(f"/api/actions/items/{q(a.id)}/draft",
                       json={"tone": "angry"}).status_code == 400


# ── grounding: no invented promises / dates / numbers ─────────────────────
INVENTED = ("Thanks Arjun. Yes, a backfill is needed. "
            "I'll share the detailed schedule by Thursday EOD.")


def test_ungrounded_finds_invented_dates_and_numbers():
    src = enrich._source_text(store_item())
    assert enrich.ungrounded("Yes, backfill AF-519 first.", src) == []
    bad = enrich.ungrounded(INVENTED, src)
    assert "thursday" in bad and "eod" in bad
    assert enrich.ungrounded("It takes 3 days.", src) == ["3"]
    assert enrich.ungrounded("by Thursday", src + "\nsay Thursday") == []


def store_item():
    a = item()
    store.upsert([a])
    return store.get(a.id)


def test_draft_regenerates_once_with_stricter_note(monkeypatch):
    outs = iter([INVENTED, "Thanks Arjun. Yes, a backfill is needed."])
    f = FakeLLM(lambda m: next(outs))
    monkeypatch.setattr(enrich, "llm_fn", f)
    text = enrich.draft(store_item())
    assert text == "Thanks Arjun. Yes, a backfill is needed."
    assert len(f.calls) == 2
    first, second = f.calls[0][-1]["content"], f.calls[1][-1]["content"]
    assert "Never add a commitment" in first           # grounding rule in prompt
    assert "STRICT" in second and "thursday" in second.lower()


def test_draft_strips_sentence_when_regeneration_still_invents(monkeypatch):
    f = FakeLLM(INVENTED)
    monkeypatch.setattr(enrich, "llm_fn", f)
    text = enrich.draft(store_item())
    assert text == "Thanks Arjun. Yes, a backfill is needed."
    assert len(f.calls) == 2                            # one regeneration, no more


def test_draft_keeps_dates_the_user_gave(monkeypatch):
    f = FakeLLM("Yes — I'll run the backfill on Thursday.")
    monkeypatch.setattr(enrich, "llm_fn", f)
    text = enrich.draft(store_item(), instructions="tell him I run it Thursday")
    assert text == "Yes — I'll run the backfill on Thursday." and len(f.calls) == 1


def test_draft_only_invented_is_an_error(monkeypatch):
    monkeypatch.setattr(enrich, "llm_fn", FakeLLM("Done by Friday 5pm."))
    with pytest.raises(ValueError):
        enrich.draft(store_item())


def test_enrich_draft_reply_is_grounded(monkeypatch):
    raw = dict(GOOD, draft_reply=INVENTED)
    outs = iter([json.dumps(raw), "I'll confirm the schedule tomorrow 10 am."])
    f = FakeLLM(lambda m: next(outs))
    monkeypatch.setattr(enrich, "llm_fn", f)
    res = enrich.enrich(store_item())
    assert res["draft_reply"] == "Thanks Arjun. Yes, a backfill is needed."
    assert "Never add a commitment" in f.calls[0][0]["content"]
    assert len(f.calls) == 2


def test_day_abbreviation_grounds_full_day_name_and_back():
    src = "Please send 3 bullet points by Wed. Review is Thursday 14:00."
    assert enrich.ungrounded("Bullets by Wednesday; see you Thu.", src) == []
    assert enrich.ungrounded("Bullets by Friday.", src) == ["friday"]


def test_insert_placeholder_line_is_dropped():
    assert enrich.clean_draft("Thanks.\nThe answer: [insert decision here].") == "Thanks."
