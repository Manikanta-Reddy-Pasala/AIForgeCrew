"""Confluence source over a fake client: new page, updated page with change
list, comments on my page, mentions answered vs unanswered, inline comments,
bots, a broken page, Cloud vs Server URL building, the comments tool's
backward-compatible ``detail`` mode."""
from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

from aiforge_core.actions import sources as _sources

# Importing the module registers it. Until it is in sources.BUILTIN, keep it
# out of the registry so the scanner / route tests see only their sources.
_sources._load_builtin()
_WAS_BUILTIN = "confluence" in _sources._REGISTRY

from aiforge_core.actions.sources.confluence import (  # noqa: E402
    ConfluenceActionsSource, ConfluenceClient, build_diff_url, diff_storage,
    mention_ids,
)

if not _WAS_BUILTIN:
    _sources.unregister("confluence")

ME = {"type": "known", "accountId": "acc-me", "displayName": "Mani K",
      "email": "mani.k@acme.io"}
ME_SERVER = {"type": "known", "username": "mani.k", "userKey": "8a7f-me",
             "displayName": "Mani K"}
PRIYA = {"accountId": "acc-priya", "displayName": "Priya Raman"}
ARJUN = {"accountId": "acc-arjun", "displayName": "Arjun Mehta"}
BOT = {"accountId": "acc-bot", "displayName": "CI Bot", "accountType": "app"}
COMMON = {"only_involving_me": True, "skip_bots": True, "retention_days": 30}
WIKI = "https://acme.atlassian.net/wiki"


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def ago(minutes: float) -> float:
    return time.time() - minutes * 60


def page(pid, title, *, space="ENG", creator=PRIYA, created_ago=60 * 24 * 30,
         version=1, editor=None, edited_ago=None, message="", parent="Payments"):
    return {"id": pid, "type": "page", "title": title,
            "space": {"key": space, "name": space.title()},
            "history": {"createdBy": creator, "createdDate": iso(ago(created_ago))},
            "version": {"number": version, "by": editor or creator,
                        "when": iso(ago(edited_ago if edited_ago is not None else created_ago)),
                        "message": message},
            "ancestors": [{"id": "1", "title": parent}] if parent else [],
            "_links": {"webui": f"/spaces/{space}/pages/{pid}"}}


def comment(cid, author, minutes_ago, body, *, parents=(), inline=None):
    c = {"id": str(cid), "type": "comment",
         "history": {"createdBy": author, "createdDate": iso(ago(minutes_ago))},
         "version": {"by": author, "when": iso(ago(minutes_ago))},
         "body": {"storage": {"value": body}},
         "ancestors": [{"id": str(p), "type": "comment"} for p in parents],
         "extensions": {"location": "inline" if inline else "footer"}}
    if inline:
        c["extensions"]["inlineProperties"] = {"originalSelection": inline}
    return c


def hit(cid, container):
    """A comment as CQL search returns it (with its container page)."""
    return {"id": str(cid), "type": "comment", "container": container}


def mention(acc="acc-me"):
    return f'<ac:link><ri:user ri:account-id="{acc}" /></ac:link>'


class FakeConf:
    def __init__(self, *, pages=(), mention_hits=(), recent_hits=(), mine=(),
                 comments=None, bodies=None, me=ME, wiki=WIKI, fail_body=False):
        self.pages = list(pages)
        self.mention_hits = list(mention_hits)
        self.recent_hits = list(recent_hits)
        self.mine = set(mine)
        self.cmts = comments or {}
        self.bodies = bodies or {}
        self.me = me
        self.wiki = wiki
        self.fail_body = fail_body
        self.cql: list[str] = []
        self.body_reads: list = []

    def configured(self):
        return True

    def cloud(self):
        return "atlassian.net" in self.wiki

    def wiki_base(self):
        return self.wiki

    def current_user(self):
        return dict(self.me)

    def search(self, cql, expand=""):
        self.cql.append(cql)
        if cql.startswith("id in ("):
            return [{"id": p} for p in self.mine if p in cql]
        if cql.startswith("type = page"):
            return list(self.pages)
        if "mention = currentUser()" in cql:
            return list(self.mention_hits)
        return list(self.recent_hits)

    def page_body(self, pid, version):
        self.body_reads.append((pid, version))
        if self.fail_body:
            raise RuntimeError("http 404")
        return self.bodies[(pid, version)]

    def comments(self, pid):
        return list(self.cmts.get(pid, []))


def src(client, *, spaces=("ENG",), common=None):
    s = ConfluenceActionsSource({"enabled": True, "spaces": list(spaces)},
                                {**COMMON, **(common or {})}, client=client)
    s.me = s.identity()
    return s


def kinds(items):
    out = {}
    for i in items:
        out.setdefault(i.kind, []).append(i)
    return out


# ── identity ─────────────────────────────────────────────────────────────
def test_identity_cloud_and_server():
    s = src(FakeConf())
    assert s.me["ok"] and "acc-me" in s.me["ids"] and s.me["display"] == "Mani K"
    assert s.me["emails"] == ["mani.k@acme.io"]
    s2 = src(FakeConf(me=ME_SERVER))
    assert {"8a7f-me", "mani.k"} <= set(s2.me["ids"])
    assert s2.me["account_id"] == "8a7f-me"
    anon = src(FakeConf(me={"type": "anonymous"}))
    assert anon.me["ok"] is False


# ── pages ────────────────────────────────────────────────────────────────
def test_new_page():
    p = page("101", "Agent sandbox: network policy", space="SEC", creator=ARJUN,
             created_ago=20, parent="Policies")
    s = src(FakeConf(pages=[p]))
    items, cur = s.scan(ago(60), None)
    n = kinds(items)["new_page"][0]
    assert n.id == "confluence:101:new_page" and n.section == "New pages"
    assert n.title == "Agent sandbox: network policy"
    assert n.author["name"] == "Arjun Mehta" and n.container == "SEC"
    assert n.url == WIKI + "/spaces/SEC/pages/101"
    assert n.detail["where"] == "SEC · Policies"
    assert abs(n.occurred_at - ago(20)) < 5
    assert cur["versions"]["101"] == [1, 1] and cur["t"] > 0


def test_own_and_bot_new_pages_skipped():
    s = src(FakeConf(pages=[page("1", "Mine", creator=ME, created_ago=5),
                            page("2", "Release notes", creator=BOT, created_ago=5)]))
    assert "new_page" not in kinds(s.scan(ago(60), None)[0])


OLD = """<p>Retry design for payments.</p>
<h2>Backoff schedule</h2>
<table><tbody><tr><th>Key</th><th>Value</th></tr>
<tr><td>Max attempts</td><td>5</td></tr>
<tr><td>Backoff</td><td>5s / 30s / 120s</td></tr></tbody></table>
<h2>Notes</h2><p>Note: payments retry forever.</p><p>Owner: payments team.</p>"""
NEW = """<p>Retry design for payments.</p>
<h2>Backoff schedule</h2>
<table><tbody><tr><th>Key</th><th>Value</th></tr>
<tr><td>Max attempts</td><td>3</td></tr>
<tr><td>Backoff</td><td>5s / 30s / 120s</td></tr></tbody></table>
<h2>Notes</h2><p>Owner: payments team.</p>
<h2>Dead letter queue</h2><p>After the last try the event goes to changestream-dlq.</p>
<h2>Retry metrics</h2><p>Three Grafana panels.</p>"""


def test_updated_page_with_change_list_from_cursor_version():
    p = page("200", "Payments retry design v2", creator=ME, version=17,
             editor=PRIYA, edited_ago=10, message="DLQ + metrics, backoff table fix")
    c = FakeConf(pages=[p], bodies={("200", 14): OLD, ("200", 17): NEW})
    s = src(c)
    items, cur = s.scan(ago(60), {"versions": {"200": [13, 14]}})
    u = kinds(items)["updated_page"][0]
    assert u.id == "confluence:200:updated_page" and u.section == "Updated pages"
    d = u.detail
    assert (d["version_from"], d["version_to"]) == (14, 17)
    assert d["relation"] == "you are the author" and d["editor"] == "Priya Raman"
    assert d["edit_message"] == "DLQ + metrics, backoff table fix"
    assert d["diff_url"] == (WIKI + "/pages/diffpagesbyversion.action?pageId=200"
                             "&selectedPageVersions=14&selectedPageVersions=17")
    ch = d["changes"]
    assert ["add", 'Section "Dead letter queue" (After the last try the event goes '
                   'to changestream-dlq.)'] in ch
    assert any(op == "add" and "Retry metrics" in t for op, t in ch)
    assert any(op == "edit" and "Backoff schedule" in t and "| Max attempts | 5 |" in t
               and "| Max attempts | 3 |" in t for op, t in ch)
    assert any(op == "del" and "retry forever" in t and '"Notes"' in t for op, t in ch)
    st = d["stats"]
    assert st["sections_added"] == 2 and st["tables_changed"] == 1
    assert st["lines_added"] >= 4 and st["lines_removed"] >= 2
    assert ["d", "| Max attempts | 5 |"] in d["difflines"]
    assert ["a", "## Dead letter queue"] in d["difflines"]
    assert u.snippet.startswith("v14 → v17 · +2 sections")
    assert d["thread"][0]["text"].startswith("Edited the page (3 versions)")
    assert c.body_reads == [("200", 14), ("200", 17)]
    assert cur["versions"]["200"] == [14, 17]
    # Re-reading the same edit in the overlap window keeps the same pair.
    items2, cur2 = s.scan(ago(60), cur)
    assert kinds(items2)["updated_page"][0].detail["version_from"] == 14
    assert cur2["versions"]["200"] == [14, 17]


def test_updated_page_defaults_and_skips():
    edited = page("300", "Onboarding runbook", space="PLAT", version=9,
                  editor=ARJUN, edited_ago=5)
    by_me = page("301", "My edit", version=4, editor=ME, edited_ago=5)
    old_edit = page("302", "Stale", version=4, editor=ARJUN, edited_ago=600)
    c = FakeConf(pages=[edited, by_me, old_edit], fail_body=True)
    items, cur = src(c, spaces=("PLAT",)).scan(ago(60), None)
    ups = kinds(items)["updated_page"]
    assert [u.detail["page_id"] for u in ups] == ["300"]
    u = ups[0]
    assert (u.detail["version_from"], u.detail["version_to"]) == (8, 9)
    assert u.detail["changes"] == [] and "diff_error" in u.detail
    assert u.detail["relation"] == "watched space"
    assert cur["versions"]["301"] == [3, 4]          # remembered even when skipped


def test_bad_page_skipped():
    broken = page("400", "Broken")
    broken["ancestors"] = 5                            # not a list → TypeError
    good = page("401", "Good", creator=ARJUN, created_ago=5)
    items, _ = src(FakeConf(pages=[None, broken, good])).scan(ago(60), None)
    assert [i.detail["page_id"] for i in items] == ["401"]


def test_page_cql_scopes():
    c = FakeConf()
    s = src(c, spaces=("ENG", "PLAT"))
    now = time.time()
    q = s.page_cql(now - 1800, now)
    assert q.startswith('type = page AND lastmodified >= now("-30m")')
    assert 'space in ("ENG", "PLAT") OR creator = currentUser()' in q
    assert "mention = currentUser()" in q and "watcher = currentUser()" in q
    s2 = src(c, spaces=(), common={"only_involving_me": False})
    q2 = s2.page_cql(now - 1800, now)
    assert "space" not in q2 and "currentUser" not in q2
    s3 = src(c, spaces=("ENG",), common={"only_involving_me": False})
    assert s3.comment_cqls(ago(30), time.time())[1].count('space in ("ENG")') == 1
    assert s.scope() == "ENG, PLAT" and s2.scope() == "all visible spaces"


# ── comments ─────────────────────────────────────────────────────────────
MY_PAGE = {"id": "500", "type": "page", "title": "AIForge triggers how-to",
           "space": {"key": "ENG"}, "history": {"createdBy": ME},
           "_links": {"webui": "/spaces/ENG/pages/500"}}
HER_PAGE = {"id": "600", "type": "page", "title": "Payments retry design v2",
            "space": {"key": "ENG"}, "history": {"createdBy": PRIYA},
            "_links": {"webui": "/spaces/ENG/pages/600"}}


def test_comment_on_my_page():
    c = FakeConf(recent_hits=[hit(1, MY_PAGE), hit(9, HER_PAGE)], comments={
        "500": [comment(1, PRIYA, 10, "<p>Nice guide! The webhook secret moved.</p>"),
                comment(2, ARJUN, 60 * 24 * 3, "<p>old one</p>")],
        "600": [comment(9, ARJUN, 10, "<p>not about me</p>")]})
    items, _ = src(c).scan(ago(60), None)
    pc = kinds(items)["page_comment"]
    assert len(pc) == 1 and len(items) == 1
    i = pc[0]
    assert i.id == "confluence:500#1:page_comment"
    assert i.section == "Comments on your pages"
    assert i.title == 'Comment on "AIForge triggers how-to"'
    assert i.snippet == "Nice guide! The webhook secret moved."
    assert i.detail["relation"] == "your page" and not i.needs_reply
    assert i.url == WIKI + "/spaces/ENG/pages/500?focusedCommentId=1#comment-1"
    assert i.detail["inline"] is False


def test_comment_on_page_i_contributed_to():
    c = FakeConf(recent_hits=[hit(9, HER_PAGE)], mine={"600"},
                 comments={"600": [comment(9, ARJUN, 10, "<p>question for owners</p>")]})
    items, _ = src(c).scan(ago(60), None)
    assert [i.kind for i in items] == ["page_comment"]
    assert any(q.startswith("id in (600)") and "contributor = currentUser()" in q
               for q in c.cql)


def test_mention_unanswered_waits():
    c = FakeConf(mention_hits=[hit(11, HER_PAGE)], comments={"600": [
        comment(10, PRIYA, 120, "<p>Page updated: backoff 5s / 30s / 120s.</p>"),
        comment(11, PRIYA, 30, f"<p>{mention()} can you confirm the retry cap?</p>",
                parents=(10,))]})
    items, _ = src(c).scan(ago(60), None)
    m = kinds(items)["mention"]
    assert len(m) == 1
    i = m[0]
    assert i.id == "confluence:600#11:mention"
    assert i.needs_reply and abs(i.waiting_since - ago(30)) < 5
    assert i.detail["mentioned"] is True
    assert i.snippet == "@Mani K can you confirm the retry cap?"
    th = i.detail["thread"]
    assert [t["target"] for t in th] == [False, True]
    assert th[1]["text"].startswith("@Mani K")


def test_mention_answered_by_me():
    c = FakeConf(mention_hits=[hit(12, HER_PAGE)], comments={"600": [
        comment(11, PRIYA, 60 * 24 * 2, f"<p>{mention()} retry cap 5 or 3?</p>"),
        comment(12, ME, 5, "<p>It is 3.</p>", parents=(11,))]})
    items, _ = src(c).scan(ago(60), None)
    m = kinds(items)["mention"]
    assert len(m) == 1 and m[0].needs_reply is False and m[0].waiting_since is None
    assert m[0].detail["thread"][-1]["mine"] is True


def test_server_userkey_mention_and_reply_to_me():
    c = FakeConf(me=ME_SERVER, mention_hits=[hit(21, HER_PAGE), hit(23, HER_PAGE)],
                 comments={"600": [
                     comment(20, {"userKey": "8a7f-me", "username": "mani.k",
                                  "displayName": "Mani K"}, 90, "<p>Shipped.</p>"),
                     comment(21, ARJUN, 20, "<p>Which version?</p>", parents=(20,)),
                     comment(23, PRIYA, 10,
                             '<p><ac:link><ri:user ri:userkey="8a7f-me"/></ac:link> ping</p>')]})
    items, _ = src(c).scan(ago(60), None)
    k = kinds(items)
    assert k["page_comment"][0].detail["relation"] == "reply to you"
    assert k["page_comment"][0].needs_reply is True          # Direct to you
    assert "mentioned" not in k["page_comment"][0].detail
    assert k["mention"][0].needs_reply is True
    assert k["mention"][0].detail["comment_id"] == "23"


def test_inline_comment_carries_highlight():
    c = FakeConf(mention_hits=[hit(31, HER_PAGE)], comments={"600": [
        comment(31, PRIYA, 15, f"<p>{mention()} is this still true?</p>",
                inline="payments retry forever")]})
    items, _ = src(c).scan(ago(60), None)
    i = items[0]
    assert i.kind == "mention" and i.detail["inline"] is True
    assert i.detail["highlight"] == "payments retry forever"


def test_bot_comments_and_bad_comments_skipped():
    c = FakeConf(recent_hits=[hit(1, MY_PAGE)], comments={"500": [
        comment(1, BOT, 10, "<p>build passed</p>"),
        {"id": "2", "history": "nonsense"},
        comment(3, ARJUN, 5, "<p>real</p>")]})
    items, _ = src(c).scan(ago(60), None)
    assert [i.detail["comment_id"] for i in items] == ["3"]


def test_all_comment_searches_failing_raises():
    class Boom(FakeConf):
        def search(self, cql, expand=""):
            if "type = comment" in cql:
                raise RuntimeError("http 500")
            return []
    with pytest.raises(RuntimeError):
        src(Boom()).scan(ago(60), None)


# ── diff helpers ─────────────────────────────────────────────────────────
def test_diff_storage_caps_and_mentions():
    old = "".join(f"<h2>S{i}</h2><p>x</p>" for i in range(30))
    d = diff_storage(old, "<p>gone</p>")
    assert len(d["changes"]) == 15 and d["changes_truncated"] is True
    assert len(d["difflines"]) == 12
    assert mention_ids('<ri:user ri:account-id="a1"/><ri:user ri:userkey="k2" />') == ["a1", "k2"]


# ── real client: Cloud vs Server URL building ───────────────────────────
@pytest.mark.parametrize("base, path, wiki", [
    ("https://conf.internal", "/rest/api/user/current", "https://conf.internal"),
    ("https://acme.atlassian.net", "/wiki/rest/api/user/current",
     "https://acme.atlassian.net/wiki"),
    ("https://acme.atlassian.net/wiki", "/rest/api/user/current",
     "https://acme.atlassian.net/wiki"),
])
def test_client_urls_cloud_vs_server(monkeypatch, base, path, wiki):
    from aiforge_core.runtime.tools import confluence
    seen = []

    def fake(method, p, params=None, body=None):
        seen.append((p, params))
        if p.endswith("/user/current"):
            return {"ok": True, "data": {"displayName": "Mani K", "accountId": "a"}}
        if p.endswith("/content/search"):
            return {"ok": True, "data": {"results": [{"id": "1"}], "size": 1}}
        if p.endswith("/child/comment"):
            return {"ok": True, "data": {"results": [{"id": "c1"}]}}
        return {"ok": True, "data": {"body": {"storage": {"value": "<p>v</p>"}},
                                     "version": {"number": 3}}}
    monkeypatch.setattr(confluence, "_base", lambda: base)
    monkeypatch.setattr(confluence, "_request", fake)
    cl = ConfluenceClient()
    assert cl.current_user()["displayName"] == "Mani K"
    assert seen[-1][0] == path
    assert cl.wiki_base() == wiki
    assert cl.cloud() is ("atlassian" in base)
    prefix = path[: -len("/rest/api/user/current")]
    assert cl.search("type = page", "space") == [{"id": "1"}]
    assert seen[-1][0] == prefix + "/rest/api/content/search"
    assert seen[-1][1]["cql"] == "type = page" and seen[-1][1]["expand"] == "space"
    assert cl.page_body("7", 3) == "<p>v</p>"
    assert seen[-1][0] == prefix + "/rest/api/content/7"
    assert seen[-1][1]["status"] == "historical" and seen[-1][1]["version"] == 3
    assert cl.comments("7") == [{"id": "c1"}]
    p, params = seen[-1]
    assert p == prefix + "/rest/api/content/7/child/comment"
    assert ("depth", "all") in params and ("location", "inline") in params
    assert build_diff_url(cl.wiki_base(), "7", 2, 3).startswith(
        wiki + "/pages/diffpagesbyversion.action?pageId=7")


def test_client_raises_on_soft_error(monkeypatch):
    from aiforge_core.runtime.tools import confluence
    monkeypatch.setattr(confluence, "_base", lambda: "https://conf.internal")
    monkeypatch.setattr(confluence, "_request",
                        lambda *a, **k: {"ok": False, "error": "http 401"})
    with pytest.raises(RuntimeError, match="http 401"):
        ConfluenceClient().current_user()


def test_comments_tool_detail_mode_is_opt_in(monkeypatch):
    from aiforge_core.runtime.tools import confluence
    monkeypatch.setattr(confluence, "_base", lambda: "https://conf.internal")
    raw = comment(5, PRIYA, 10, "<p>see here</p>", parents=(4,), inline="sel")

    def fake(method, p, params=None, body=None):
        return {"ok": True, "data": {"results": [raw]}}
    monkeypatch.setattr(confluence, "_request", fake)
    plain = confluence.confluence_comments({"id": "1"})
    assert plain["comments"] == [{"id": "5", "body": "<p>see here</p>"}]
    det = confluence.confluence_comments({"id": "1", "detail": True})
    c = det["comments"][0]
    assert c["author"] == "Priya Raman" and c["author_id"] == "acc-priya"
    assert c["parent_id"] == "4" and c["location"] == "inline" and c["highlight"] == "sel"
    assert c["created"]
