"""Agents-as-code routes (/api/agent-defs/*).

    GET  /api/agent-defs                      list definitions (?repo=)
    POST /api/agent-defs/validate             validate defs (or a YAML body)
    GET  /api/agent-defs/runs                 recent runs (?agent=)
    GET  /api/agent-defs/runs/{id}            one run record
    GET  /api/agent-defs/runs/{id}/events     the run's events (SSE)
    POST /api/agent-defs/runs/{id}/stop       stop a live run
    GET  /api/agent-defs/evals/{id}           an eval's status + report
    GET  /api/agent-defs/{name}               one definition (?repo=)
    POST /api/agent-defs/{name}/run           start a run (manual, or webhook
                                              with X-AIForge-Agent-Secret)
    POST /api/agent-defs/{name}/eval          start the evals in the background
    POST /api/agent-defs/{name}/deploy        register cron / webhook triggers

The engine lives in ``aiforge_core.agent_defs``; this module only maps HTTP.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from aiforge_core.api.routes._sse import sse_response

router = APIRouter()

_EVALS: dict[str, dict] = {}
_EVALS_LOCK = threading.Lock()


class ValidateBody(BaseModel):
    repo: str | None = None
    names: list[str] | None = None
    yaml: str | None = None          # validate this text instead of files


class RunBody(BaseModel):
    repo: str | None = None
    inputs: dict = Field(default_factory=dict)


class EvalBody(BaseModel):
    repo: str | None = None
    repeat: int | None = Field(None, ge=1, le=50)
    threshold: float | None = Field(None, ge=0, le=1)
    cases: list[str] | None = None


class DeployBody(BaseModel):
    repo: str | None = None
    inputs: dict = Field(default_factory=dict)
    rotate_secret: bool = False


def _load(name: str, repo: str | None):
    from aiforge_core.agent_defs import schema
    try:
        return schema.load(name, repo)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except schema.DefError as exc:
        raise HTTPException(422, {"error": "invalid definition", "errors": exc.errors}) from exc


@router.get("/api/agent-defs")
def list_defs(repo: str | None = None):
    from aiforge_core.agent_defs import schema
    out = []
    for name, path in sorted(schema.discover(repo).items()):
        try:
            d = schema.load(name, repo)
            out.append({"name": name, "description": d.description, "source": str(path),
                        "scope": "repo" if d.base_dir else "global", "valid": True,
                        "evals": schema.evals_path(d).exists()})
        except schema.DefError as exc:
            out.append({"name": name, "source": str(path), "valid": False,
                        "errors": exc.errors})
    return {"agents": out}


@router.post("/api/agent-defs/validate")
def validate(body: ValidateBody):
    from aiforge_core.agent_defs import schema
    if body.yaml is not None:
        import yaml
        try:
            data = yaml.safe_load(body.yaml)
        except yaml.YAMLError as exc:
            return {"ok": False, "results": [{"name": None, "ok": False,
                                              "errors": [f"not valid YAML: {exc}"]}]}
        try:
            d = schema.parse(data, source="<body>", base_dir=body.repo or "",
                             def_dir=body.repo)
            return {"ok": True, "results": [{"name": d.name, "ok": True, "errors": []}]}
        except schema.DefError as exc:
            name = data.get("name") if isinstance(data, dict) else None
            return {"ok": False, "results": [{"name": name, "ok": False, "errors": exc.errors}]}
    from aiforge_core.agent_defs.__main__ import validate_all
    rows = validate_all(body.repo, body.names)
    return {"ok": bool(rows) and all(r["ok"] for r in rows), "results": rows}


@router.get("/api/agent-defs/runs")
def list_runs(agent: str | None = None, limit: int = 50):
    from aiforge_core.agent_defs import runs
    return {"runs": runs.list_runs(agent, max(1, min(500, limit)))}


def _run_or_404(run_id: str) -> dict:
    from aiforge_core.agent_defs import runs
    if not runs.valid_id(run_id):
        raise HTTPException(404, "no such run")
    rec = runs.get(run_id)
    if rec is None:
        raise HTTPException(404, "no such run")
    return rec


@router.get("/api/agent-defs/runs/{run_id}")
def get_run(run_id: str):
    from aiforge_core.agent_defs import runner
    rec = _run_or_404(run_id)
    rec["live"] = runner.is_live(run_id)
    return rec


@router.get("/api/agent-defs/runs/{run_id}/events")
def run_events(run_id: str, offset: int = 0):
    """SSE: every event of the run from ``offset`` (bytes into the transcript),
    pings while it is quiet, then ``run_end``."""
    from aiforge_core.agent_defs import runs
    _run_or_404(run_id)

    def _gen():
        for ev, _off in runs.tail(run_id, offset=max(0, offset)):
            yield f"data: {json.dumps(ev, default=str)}\n\n"
        yield f"data: {json.dumps({'type': 'done'})}\n\n"

    return sse_response(_gen(), label=f"agent-run {run_id}")


@router.post("/api/agent-defs/runs/{run_id}/stop")
def stop_run(run_id: str):
    from aiforge_core.agent_defs import runner
    _run_or_404(run_id)
    return {"stopped": runner.stop(run_id)}


@router.get("/api/agent-defs/evals/{eval_id}")
def get_eval(eval_id: str):
    with _EVALS_LOCK:
        st = _EVALS.get(eval_id)
    if st is None:
        raise HTTPException(404, "no such eval")
    return st


@router.get("/api/agent-defs/{name}")
def get_def(name: str, repo: str | None = None):
    from aiforge_core.agent_defs import schema
    d = _load(name, repo)
    out = d.summary()
    out["instructions"] = d.instructions
    ep = schema.evals_path(d)
    out["evals_file"] = str(ep) if ep.exists() else None
    return out


@router.post("/api/agent-defs/{name}/run")
def run_def(name: str, body: RunBody, request: Request):
    from aiforge_core.agent_defs import deploy, runner, schema
    d = _load(name, body.repo)
    provided = request.headers.get(deploy.SECRET_HEADER)
    if provided is not None:
        if d.webhook is None:
            raise HTTPException(403, "this agent has no webhook trigger")
        if not deploy.verify_secret(d, provided):
            raise HTTPException(403, "bad webhook secret")
        trigger = "webhook"
    else:
        if not d.manual:
            raise HTTPException(403, "manual runs are off for this agent "
                                     f"(triggers.manual: false); send {deploy.SECRET_HEADER}")
        trigger = "manual"
    try:
        run_id = runner.start(d, body.inputs, trigger=trigger)
    except schema.DefError as exc:
        raise HTTPException(422, {"error": "invalid inputs", "errors": exc.errors}) from exc
    return {"run_id": run_id, "status": "queued",
            "events": f"/api/agent-defs/runs/{run_id}/events"}


@router.post("/api/agent-defs/{name}/eval")
def eval_def(name: str, body: EvalBody):
    from aiforge_core.agent_defs import evals, runs, schema
    d = _load(name, body.repo)
    ep = schema.evals_path(d)
    if not ep.exists():
        raise HTTPException(404, f"no evals file: {ep}")
    try:
        spec = evals.load_file(ep, d)
    except schema.DefError as exc:
        raise HTTPException(422, {"error": "invalid evals file", "errors": exc.errors}) from exc
    eval_id = runs.new_id(d.name)
    state = {"id": eval_id, "agent": d.name, "status": "running", "progress": [],
             "started_at": datetime.now().isoformat(timespec="seconds"),
             "report": None, "report_files": None, "error": None}
    with _EVALS_LOCK:
        _EVALS[eval_id] = state

    def _bg():
        try:
            rep = evals.run_evals(d, spec, repeat=body.repeat, threshold=body.threshold,
                                  cases=body.cases,
                                  on_progress=lambda p: state["progress"].append(
                                      {k: p.get(k) for k in ("case", "attempt", "passed",
                                                              "status", "duration_s",
                                                              "run_id")}))
            state["report_files"] = evals.write_report(rep)
            state["report"] = rep
            state["status"] = "passed" if rep["passed"] else "failed"
        except Exception as exc:  # noqa: BLE001
            state["status"], state["error"] = "error", f"{type(exc).__name__}: {exc}"

    threading.Thread(target=_bg, name=f"agent-eval-{eval_id}", daemon=True).start()
    return {"eval_id": eval_id, "status": "running"}


@router.post("/api/agent-defs/{name}/deploy")
def deploy_def(name: str, body: DeployBody):
    from aiforge_core.agent_defs import deploy, schema
    d = _load(name, body.repo)
    try:
        return deploy.deploy(d, inputs=body.inputs, rotate_secret=body.rotate_secret)
    except schema.DefError as exc:
        raise HTTPException(422, {"error": "invalid inputs", "errors": exc.errors}) from exc
    except ImportError as exc:
        raise HTTPException(503, f"scheduled triggers need croniter: {exc}") from exc
