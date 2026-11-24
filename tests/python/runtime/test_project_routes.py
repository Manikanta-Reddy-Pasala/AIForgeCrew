"""Config-driven project routing for tickets that arrive without a project.

Without it, a ticket created with no ``project`` blocks with "no target repo".
The routing table is deployment data (AIFORGE_PROJECT_ROUTES); these tests use
made-up project names only.
"""
from __future__ import annotations

import json
import logging
import types as pytypes

import pytest

from aiforge_core.runtime import project_routes as pr
from aiforge_core.runtime.adk_runner import _orchestrate as orc

ROUTES_YAML = """
default_project: web-app
default_also: [docs-site, not-cloned]
rules:
  - project: web-app
    also: [billing-api, not-cloned]
    match:
      keywords: [dashboard, "report builder", checkout page]
      prefixes: ["[web]"]
  - project: billing-api
    match:
      keywords: [invoice, refund, ledger]
  - project: mobile-app
    match:
      keywords: [android, push notification]
"""


@pytest.fixture
def root(tmp_path):
    base = tmp_path / "repos"
    for name in ("web-app", "billing-api", "mobile-app", "docs-site"):
        (base / name / ".git").mkdir(parents=True)
    return base


@pytest.fixture
def routes_file(tmp_path, monkeypatch):
    def write(text: str, name: str = "routes.yaml"):
        p = tmp_path / name
        p.write_text(text, encoding="utf-8")
        monkeypatch.setenv(pr.ENV_VAR, str(p))
        pr._cache.clear()
        return p
    pr._cache.clear()
    yield write
    pr._cache.clear()


def _cfg(text: str = ROUTES_YAML) -> pr.RouteConfig:
    import yaml
    return pr.parse_config(yaml.safe_load(text), "test")


# ─── matching ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("keyword,text,hit", [
    ("dashboard", "The Dashboard is slow", True),
    ("dashboard", "dashboards everywhere", False),       # word boundary
    ("dashboard", "fix (dashboard) tile", True),
    ("report builder", "open the report   builder", True),  # any whitespace
    ("report builder", "reportbuilder", False),
])
def test_keywords_match_case_insensitively_on_word_boundaries(keyword, text, hit):
    assert bool(pr.keyword_pattern(keyword).search(text)) is hit


def test_keywords_with_punctuation_edges_still_match():
    assert pr.keyword_pattern("c++").search("port the c++ module")
    assert not pr.keyword_pattern("c++").search("abc++d")


def test_title_hits_outweigh_body_hits(root):
    # one title hit for billing (3) beats two body hits for web (2)
    d = pr.choose_project(_cfg(), "Refund fails", "dashboard and checkout page",
                          str(root))
    assert d.project == "billing-api"
    assert d.matched == ("refund",)
    assert d.reason == "keywords"
    assert d.score == pr.TITLE_WEIGHT


def test_a_keyword_in_both_title_and_body_scores_both(root):
    rule = _cfg().rules[1]
    score, matched = pr.score_rule(rule, "invoice total", "the invoice is wrong")
    assert score == pr.TITLE_WEIGHT + pr.BODY_WEIGHT
    assert matched == ["invoice"]


def test_a_title_prefix_wins_outright(root):
    d = pr.choose_project(_cfg(), "[web] totals wrong", "invoice refund ledger",
                          str(root))
    assert d.project == "web-app"
    assert d.reason == "prefix"
    assert "prefix:[web]" in d.matched


def test_also_keeps_only_repos_that_exist(root):
    d = pr.choose_project(_cfg(), "dashboard broken", "", str(root))
    assert d.also == ("billing-api",)          # not-cloned dropped


def test_no_hit_uses_the_default_project(root):
    d = pr.choose_project(_cfg(), "Something vague", "please look", str(root))
    assert d.project == "web-app"
    assert d.reason == "default"
    assert d.matched == ()
    assert d.also == ("docs-site",)            # default_also, existing only


def test_a_tie_between_projects_uses_the_default(root):
    d = pr.choose_project(_cfg(), "android invoice", "", str(root))
    assert d.reason == "default"
    assert d.project == "web-app"


def test_no_hit_and_no_default_routes_nowhere(root):
    cfg = _cfg(ROUTES_YAML.replace("default_project: web-app", ""))
    assert pr.choose_project(cfg, "Something vague", "", str(root)) is None


def test_a_project_missing_from_the_root_is_never_chosen(root, tmp_path):
    cfg = _cfg(ROUTES_YAML.replace("project: mobile-app", "project: gone-app"))
    d = pr.choose_project(cfg, "android crash", "", str(root))
    assert d.project == "web-app" and d.reason == "default"


def test_a_missing_default_project_is_not_used(root):
    cfg = _cfg(ROUTES_YAML.replace("default_project: web-app",
                                   "default_project: gone-app"))
    assert pr.choose_project(cfg, "vague", "", str(root)) is None


def test_min_score_filters_weak_hits(root):
    cfg = _cfg("min_score: 2\n" + ROUTES_YAML.replace("default_project: web-app", ""))
    assert pr.choose_project(cfg, "x", "an invoice", str(root)) is None   # body = 1
    assert pr.choose_project(cfg, "invoice", "", str(root)).project == "billing-api"


# ─── loading and validation ────────────────────────────────────────────


def test_unset_env_and_no_default_file_means_no_routing(monkeypatch, tmp_path):
    monkeypatch.delenv(pr.ENV_VAR, raising=False)
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert pr.config_path() is None
    assert pr.load_config() is None


def test_a_file_in_the_config_dir_is_picked_up(monkeypatch, tmp_path):
    monkeypatch.delenv(pr.ENV_VAR, raising=False)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "project_routes.yaml").write_text(ROUTES_YAML)
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(cfg_dir))
    assert pr.config_path() == cfg_dir / "project_routes.yaml"


@pytest.mark.parametrize("value", ["off", "0", "false", "None"])
def test_routing_can_be_switched_off(monkeypatch, value):
    monkeypatch.setenv(pr.ENV_VAR, value)
    assert pr.config_path() is None


def test_yaml_and_json_files_both_load(routes_file):
    routes_file(ROUTES_YAML)
    assert [r.project for r in pr.load_config().rules] == [
        "web-app", "billing-api", "mobile-app"]
    routes_file(json.dumps({"rules": [{"project": "docs-site",
                                       "match": {"keywords": ["readme"]}}]}),
                name="routes.json")
    cfg = pr.load_config()
    assert [r.project for r in cfg.rules] == ["docs-site"]
    assert cfg.default_project is None


@pytest.mark.parametrize("text", [
    "rules: [",                                   # unparsable
    "- just\n- a list\n",                         # wrong top level
    "rules: {project: web-app}\n",                # rules not a list
    "rules: []\n",                                # nothing usable
    "default_project: ../escape\nrules: []\n",    # bad default
    "min_score: 0\ndefault_project: web-app\nrules: []\n",
    "default_project: web-app\ndefault_also: [../x]\nrules: []\n",
])
def test_a_bad_file_turns_routing_off_with_a_warning(routes_file, text, caplog):
    routes_file(text)
    with caplog.at_level(logging.WARNING, logger=pr.__name__):
        assert pr.load_config() is None
    assert "routing off" in caplog.text


def test_a_missing_file_turns_routing_off(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv(pr.ENV_VAR, str(tmp_path / "nope.yaml"))
    with caplog.at_level(logging.WARNING, logger=pr.__name__):
        assert pr.load_config() is None
        assert pr.route("dashboard", "", str(tmp_path)) is None
    assert "routing off" in caplog.text


def test_bad_rules_are_skipped_and_the_rest_still_route(routes_file, caplog):
    routes_file("""
rules:
  - project: ../outside
    match: {keywords: [x]}
  - project: billing-api
    match: {}
  - project: web-app
    also: ["a/b"]
    match: {keywords: [y]}
  - "not a mapping"
  - project: mobile-app
    match: {keywords: [android]}
""")
    with caplog.at_level(logging.WARNING, logger=pr.__name__):
        cfg = pr.load_config()
    assert [r.project for r in cfg.rules] == ["mobile-app"]
    assert sum("skipped:" in r.getMessage() for r in caplog.records) == 4


def test_an_edited_file_is_reloaded(routes_file):
    import os
    p = routes_file(ROUTES_YAML)
    assert pr.load_config().default_project == "web-app"
    p.write_text(ROUTES_YAML.replace("default_project: web-app",
                                     "default_project: docs-site"))
    st = p.stat()
    os.utime(p, (st.st_atime, st.st_mtime + 5))
    assert pr.load_config().default_project == "docs-site"


# ─── the runner ────────────────────────────────────────────────────────


def _ticket(**kw):
    base = {"id": 1, "identifier": "T-1", "title": "Refund fails",
            "body": "customers see an error", "project": None,
            "parent_id": None, "metadata": {}}
    base.update(kw)
    return pytypes.SimpleNamespace(**base)


@pytest.fixture
def runner(root, routes_file, monkeypatch):
    from aiforge_core.config import repo_map
    monkeypatch.setattr(repo_map, "default_root", lambda: str(root))
    routes_file(ROUTES_YAML)
    got = {"project": [], "events": []}
    monkeypatch.setattr(orc.tickets_mod, "set_project",
                        lambda tid, p, metadata_patch=None:
                        got["project"].append((tid, p, metadata_patch)))
    monkeypatch.setattr(orc.tickets_mod, "add_event",
                        lambda tid, role, kind, body, meta=None:
                        got["events"].append((kind, body, meta)))
    return got


def test_an_unassigned_ticket_is_routed_and_the_choice_recorded(runner):
    t = _ticket()
    orc._route_project(t)
    assert t.project == "billing-api"
    tid, project, patch = runner["project"][0]
    assert (tid, project) == (1, "billing-api")
    assert patch["project_route"] == {
        "project": "billing-api", "also": [], "matched": ["refund"],
        "score": pr.TITLE_WEIGHT, "reason": "keywords", "source": "routes"}
    assert t.metadata["project_route"]["project"] == "billing-api"
    kind, body, _ = runner["events"][0]
    assert kind == "project_routed"
    assert "billing-api" in body and "refund" in body


def test_a_ticket_with_a_project_is_left_alone(runner):
    t = _ticket(project="mobile-app")
    orc._route_project(t)
    assert t.project == "mobile-app"
    assert runner["project"] == [] and runner["events"] == []


def test_a_child_of_a_routed_root_is_not_rerouted(runner, monkeypatch):
    from aiforge_core.runtime import workspace
    parent = _ticket(id=9, project="web-app")
    monkeypatch.setattr(workspace, "_root_ticket", lambda t: parent)
    t = _ticket(parent_id=9)
    orc._route_project(t)
    assert t.project is None and runner["project"] == []


def test_a_ticket_naming_a_repo_dir_keeps_that_over_the_default(runner):
    t = _ticket(title="vague", body="something in docs-site is off")
    orc._route_project(t)
    assert t.project is None and runner["project"] == []


def test_no_routing_file_changes_nothing(runner, monkeypatch):
    monkeypatch.setenv(pr.ENV_VAR, "off")
    t = _ticket()
    orc._route_project(t)
    assert t.project is None and runner["project"] == []


def test_a_store_failure_never_escapes(runner, monkeypatch):
    monkeypatch.setattr(orc.tickets_mod, "set_project",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    orc._route_project(_ticket())               # no raise


def test_the_no_repo_error_mentions_the_routing_setting():
    err = orc._no_repo_metadata(_ticket())["error"]
    assert "no target repo" in err and "AIFORGE_PROJECT_ROUTES" in err


def test_the_seed_prompt_names_the_route_and_related_repos():
    t = _ticket(metadata={"project_route": {
        "project": "web-app", "also": ["billing-api"], "matched": ["dashboard"],
        "source": "routes"}})
    out = orc._related_repos_block(t)
    assert "`web-app`" in out and "dashboard" in out and "`billing-api`" in out
    assert orc._related_repos_block(_ticket()) == ""


def test_set_project_persists_column_and_metadata(tmp_path, monkeypatch):
    from aiforge_core.tickets import store
    calls = {}

    class _Backend:
        def patch_fields(self, tid, *, fields, metadata_patch=None):
            calls.update(tid=tid, fields=fields, meta=metadata_patch)
            return None

    monkeypatch.setattr(store, "get_backend", lambda: _Backend())
    store.set_project(4, "web-app", {"project_route": {"project": "web-app"}})
    assert calls == {"tid": 4, "fields": {"project": "web-app"},
                     "meta": {"project_route": {"project": "web-app"}}}
