"""Cron/webhook deploy, REST routes, the SDK and `aiforge agents`."""
from __future__ import annotations

import json
import os
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.agent_defs import deploy, runner, schema

from .conftest import ADD_FN, fake_chat, write_def, write_evals

HOOKED = ADD_FN + """\
triggers:
  manual: false
  cron: ["0 3 * * *", "30 * * * *"]
  webhook: true
"""


def test_deploy_registers_cron_jobs_idempotently(cfg, repo):
    write_def(repo, "add-fn", HOOKED)
    d = schema.load("add-fn", str(repo))
    res = deploy.deploy(d, inputs={"func": "slug"})
    assert [j["cron"] for j in res["cron_jobs"]] == ["0 3 * * *", "30 * * * *"]
    jobs = deploy.deployed_jobs(d)
    assert len(jobs) == 2 and all(j["kind"] == "agent_def" for j in jobs)
    body = json.loads(jobs[0]["ticket_body"])
    assert body == {"agent": "add-fn", "repo": str(repo), "inputs": {"func": "slug",
                    "module": "mathx.py"}, "source": d.source}
    again = deploy.deploy(d, inputs={"func": "slug"})
    assert again["removed_jobs"] == 2 and len(deploy.deployed_jobs(d)) == 2
    assert deploy.undeploy(d) == 2 and deploy.deployed_jobs(d) == []


def test_deploy_needs_required_inputs(cfg, repo):
    write_def(repo, "add-fn", HOOKED)
    d = schema.load("add-fn", str(repo))
    with pytest.raises(schema.DefError, match="inputs.func: required"):
        deploy.deploy(d)


def test_scheduler_fires_agent_def_job(cfg, repo, monkeypatch):
    from datetime import datetime, timedelta

    from aiforge_core.jobs import scheduler, store
    write_def(repo, "add-fn", HOOKED)
    d = schema.load("add-fn", str(repo))
    deploy.deploy(d, inputs={"func": "slug"})
    started = []
    monkeypatch.setattr(runner, "start",
                        lambda defn, inputs, trigger: started.append(
                            (defn.name, inputs, trigger)) or "rid")
    job = deploy.deployed_jobs(d)[0]
    later = datetime.fromisoformat(job["next_run_at"]) + timedelta(seconds=1)
    assert scheduler.fire(store.get(job["id"]), now=later) is True
    assert started == [("add-fn", {"func": "slug", "module": "mathx.py"}, "cron")]


def test_generated_secret_and_constant_time_check(cfg, repo):
    write_def(repo, "add-fn", HOOKED)
    d = schema.load("add-fn", str(repo))
    assert deploy.verify_secret(d, "anything") is False        # not deployed yet
    res = deploy.deploy(d, inputs={"func": "s"})
    secret = res["webhook"]["secret"]
    assert secret and res["webhook"]["header"] == deploy.SECRET_HEADER
    assert deploy.verify_secret(d, secret) and not deploy.verify_secret(d, secret + "x")
    assert not deploy.verify_secret(d, None)
    f = cfg / "agent_secrets.json"
    assert oct(os.stat(f).st_mode & 0o777) == "0o600"
    # shown once: a redeploy keeps it and does not show it again
    res2 = deploy.deploy(d, inputs={"func": "s"})
    assert res2["webhook"]["secret"] is None and deploy.verify_secret(d, secret)
    res3 = deploy.deploy(d, inputs={"func": "s"}, rotate_secret=True)
    assert res3["webhook"]["secret"] and not deploy.verify_secret(d, secret)


def test_secret_from_env(cfg, repo, monkeypatch):
    write_def(repo, "e", "name: e\ninstructions: x\ntriggers: {webhook: {secret_env: AIFORGE_AGENT_SECRET_E_HOOK}}\n")
    d = schema.load("e", str(repo))
    assert deploy.webhook_secret(d) is None
    monkeypatch.setenv("AIFORGE_AGENT_SECRET_E_HOOK", "s3cret")
    assert deploy.verify_secret(d, "s3cret") and not deploy.verify_secret(d, "s3cre")
    assert deploy.ensure_secret(d) == ("s3cret", False)


# ── REST + SDK ─────────────────────────────────────────────────────────────

@pytest.fixture
def api(cfg, repo, monkeypatch):
    from aiforge_core.api.routes import agent_defs as routes
    monkeypatch.setattr(runner, "_default_chat",
                        fake_chat({"mathx.py": "def slug(): pass"}, final="added slug"))
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def _wait(c, run_id, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        rec = c.get(f"/api/agent-defs/runs/{run_id}").json()
        if rec.get("status") in ("succeeded", "failed", "stopped", "timeout", "needs_input"):
            return rec
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def test_routes_list_get_validate(api, repo):
    write_def(repo, "add-fn", ADD_FN)
    write_evals(repo, "add-fn", "cases:\n  - {name: a, inputs: {func: x}}\n")
    write_def(repo, "bad", "name: bad\n")
    rows = api.get("/api/agent-defs", params={"repo": str(repo)}).json()["agents"]
    by = {r["name"]: r for r in rows}
    assert by["add-fn"]["valid"] and by["add-fn"]["evals"] and not by["bad"]["valid"]
    one = api.get("/api/agent-defs/add-fn", params={"repo": str(repo)}).json()
    assert one["inputs"]["func"]["required"] is True and one["evals_file"]
    assert api.get("/api/agent-defs/nope", params={"repo": str(repo)}).status_code == 404
    assert api.get("/api/agent-defs/bad", params={"repo": str(repo)}).status_code == 422
    v = api.post("/api/agent-defs/validate", json={"repo": str(repo)}).json()
    assert v["ok"] is False
    v2 = api.post("/api/agent-defs/validate",
                  json={"yaml": "name: x\ninstructions: hi\ntools: [file_reed]"}).json()
    assert not v2["ok"] and "unknown tool 'file_reed'" in v2["results"][0]["errors"][0]


def test_route_run_and_sse_events(api, repo):
    write_def(repo, "add-fn", ADD_FN)
    r = api.post("/api/agent-defs/add-fn/run",
                 json={"repo": str(repo), "inputs": {"func": "slug"}})
    assert r.status_code == 200, r.text
    rid = r.json()["run_id"]
    rec = _wait(api, rid)
    assert rec["status"] == "succeeded" and rec["final"] == "added slug"
    with api.stream("GET", f"/api/agent-defs/runs/{rid}/events") as s:
        evs = [json.loads(ln[5:]) for ln in s.iter_lines() if ln.startswith("data:")]
    types = [e["type"] for e in evs]
    assert types[0] == "run_start" and "run_end" in types and types[-1] == "done"
    assert api.get("/api/agent-defs/runs", params={"agent": "add-fn"}).json()["runs"]
    bad = api.post("/api/agent-defs/add-fn/run", json={"repo": str(repo), "inputs": {}})
    assert bad.status_code == 422 and "inputs.func: required" in json.dumps(bad.json())
    assert api.get("/api/agent-defs/runs/not-a-run").status_code == 404


def test_route_webhook_secret(api, repo):
    write_def(repo, "add-fn", HOOKED)
    url = "/api/agent-defs/add-fn/run"
    body = {"repo": str(repo), "inputs": {"func": "slug"}}
    assert api.post(url, json=body).status_code == 403             # manual: false
    assert api.post(url, json=body, headers={deploy.SECRET_HEADER: "x"}).status_code == 403
    dep = api.post("/api/agent-defs/add-fn/deploy", json={"repo": str(repo),
                                                         "inputs": {"func": "slug"}}).json()
    secret = dep["webhook"]["secret"]
    assert len(dep["cron_jobs"]) == 2
    ok = api.post(url, json=body, headers={deploy.SECRET_HEADER: secret})
    assert ok.status_code == 200
    assert _wait(api, ok.json()["run_id"])["trigger"] == "webhook"
    write_def(repo, "plain", "name: plain\ninstructions: x\n")
    r = api.post("/api/agent-defs/plain/run", json={"repo": str(repo)},
                 headers={deploy.SECRET_HEADER: "x"})
    assert r.status_code == 403 and "no webhook" in r.text


@pytest.fixture
def token_api(api, monkeypatch):
    """The route behind a configured API token, called from a non-loopback
    client with no token: the webhook secret is its only credential."""
    monkeypatch.setenv("AIFORGE_API_TOKEN", "api-tok")
    monkeypatch.setenv("AIFORGE_TRUST_LOOPBACK", "0")
    return api


def _deploy_hooked(api, repo, name="add-fn"):
    write_def(repo, name, HOOKED.replace("name: add-fn", f"name: {name}"))
    dep = api.post(f"/api/agent-defs/{name}/deploy",
                   json={"repo": str(repo), "inputs": {"func": "slug"}},
                   headers={"Authorization": "Bearer api-tok"}).json()
    return dep["webhook"]["secret"]


def test_secret_only_webhook_cannot_pick_an_unregistered_repo(token_api, repo, cfg):
    secret = _deploy_hooked(token_api, repo)
    url = "/api/agent-defs/add-fn/run"
    body = {"repo": str(repo), "inputs": {"func": "slug"}}
    # repo not in repos.json -> ignored -> global lookup -> uniform 403
    r = token_api.post(url, json=body, headers={deploy.SECRET_HEADER: secret})
    assert r.status_code == 403 and r.json()["detail"] == "bad webhook secret"
    # with the API token the caller is a full API client: repo honoured
    r = token_api.post(url, json=body, headers={deploy.SECRET_HEADER: secret,
                                                "Authorization": "Bearer api-tok"})
    assert r.status_code == 200, r.text
    _wait(token_api, r.json()["run_id"])
    # registered -> allowed with the secret alone
    from aiforge_core.config import repo_map
    repo_map.set_path("repo", str(repo))
    r = token_api.post(url, json=body, headers={deploy.SECRET_HEADER: secret})
    assert r.status_code == 200, r.text
    assert _wait(token_api, r.json()["run_id"])["trigger"] == "webhook"


def test_secret_only_webhook_failures_are_all_the_same_403(token_api, repo, cfg):
    from aiforge_core.config import repo_map
    repo_map.set_path("repo", str(repo))
    secret = _deploy_hooked(token_api, repo)
    write_def(repo, "broken", "name: broken\n")
    write_def(repo, "plain", "name: plain\ninstructions: x\n")
    seen = set()
    for name, sec in (("nope", secret), ("broken", secret), ("plain", secret),
                      ("add-fn", "wrong"), ("add-fn", "")):
        r = token_api.post(f"/api/agent-defs/{name}/run",
                           json={"repo": str(repo), "inputs": {"func": "slug"}},
                           headers={deploy.SECRET_HEADER: sec})
        assert r.status_code == 403, (name, r.text)
        seen.add(r.text)
    assert seen == {'{"detail":"bad webhook secret"}'}


def test_request_authenticated_mirrors_the_middleware(monkeypatch):
    from types import SimpleNamespace

    from aiforge_core.api import _bind_security as bs

    def req(headers, host="203.0.113.9"):
        return SimpleNamespace(headers=headers, client=SimpleNamespace(host=host))
    monkeypatch.delenv("AIFORGE_API_TOKEN", raising=False)
    assert bs.request_authenticated(req({}))
    monkeypatch.setenv("AIFORGE_API_TOKEN", "tok")
    monkeypatch.setenv("AIFORGE_TRUST_LOOPBACK", "0")
    assert not bs.request_authenticated(req({}))
    assert not bs.request_authenticated(req({"authorization": "Bearer nope"}))
    assert bs.request_authenticated(req({"authorization": "Bearer tok"}))
    assert bs.request_authenticated(req({"x-aiforge-token": "tok"}))


def test_sdk_against_testclient(api, repo):
    from aiforge_sdk import AIForge, AIForgeError
    write_def(repo, "add-fn", ADD_FN)
    write_evals(repo, "add-fn", """\
        repeat: 2
        cases:
          - {name: a, inputs: {func: slug}, checks: [{file: mathx.py, contains: "def slug"}]}
        """)
    af = AIForge(client=api)
    assert [a["name"] for a in af.agents.list(repo=str(repo))] == ["add-fn"]
    run = af.agents.run("add-fn", {"func": "slug"}, repo=str(repo))
    evs = list(run.events())
    assert evs[0]["type"] == "run_start" and evs[-1]["type"] == "run_end"
    rec = run.wait(timeout=10, poll=0.05)
    assert rec["status"] == "succeeded" and run.status == "succeeded"
    rep = af.agents.eval("add-fn", repo=str(repo)).wait(timeout=20, poll=0.05)
    assert rep["runs"] == 2 and rep["pass_rate"] == 1.0
    with pytest.raises(AIForgeError) as ei:
        af.agents.run("add-fn", {}, repo=str(repo))
    assert ei.value.status == 422
    assert af.agents.validate(repo=str(repo))["ok"] is True


# ── `aiforge agents` (CLI, over a fake API client) ─────────────────────────

class _FakeClient:
    def __init__(self, tc):
        self.tc = tc

    def _json(self, method, path, **kw):
        from aiforge_cli import client as api
        r = self.tc.request(method, path, **kw)
        if r.status_code >= 400:
            raise api.ApiDown(f"{r.status_code} {r.text}")
        return r.json()

    def _sse(self, method, path, **kw):
        with self.tc.stream(method, path) as s:
            for ln in s.iter_lines():
                if ln.startswith("data:"):
                    yield json.loads(ln[5:])

    def close(self):
        pass


def test_cli_agents_verbs(api, repo, monkeypatch, capsys):
    from aiforge_cli import agents as cli
    monkeypatch.setattr(cli, "box_repo", lambda r, cwd: str(repo))
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    write_def(repo, "add-fn", ADD_FN)
    write_evals(repo, "add-fn", """\
        cases:
          - {name: a, inputs: {func: slug}, checks: [{file: mathx.py}]}
        """)
    fc = _FakeClient(api)
    assert cli.main(["list"], client=fc) == 0
    assert "add-fn" in capsys.readouterr().out
    assert cli.main(["validate"], client=fc) == 0
    assert cli.main(["run", "add-fn", "--input", "func=slug"], client=fc) == 0
    assert "succeeded" in capsys.readouterr().out
    assert cli.main(["run", "add-fn"], client=fc) == 2               # 422 → usage
    assert cli.main(["eval", "add-fn", "--repeat", "2"], client=fc) == 0
    assert "PASS" in capsys.readouterr().out
    assert cli.main(["runs", "add-fn", "--json"], client=fc) == 0
    assert cli.main(["run"], client=fc) == 2
    assert cli.main(["frob"], client=fc) == 2
    assert cli.main(["run", "add-fn", "--input", "bad"], client=fc) == 2
    write_def(repo, "bad", "name: bad\n")
    assert cli.main(["validate"], client=fc) == 2


def test_cli_entry_routes_agents(monkeypatch):
    from aiforge_cli import agents, cli
    seen = []
    monkeypatch.setattr(agents, "main", lambda argv: seen.append(argv) or 0)
    assert cli.main(["agents", "eval", "x", "--repeat", "3"]) == 0
    assert seen == [["eval", "x", "--repeat", "3"]]
