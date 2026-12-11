"""Assign-to-agent trigger routes.

Settings (behind the API token like every other settings route):

* ``GET  /api/integrations/triggers``               — all sources + status
* ``PUT  /api/integrations/triggers/{source}``      — save (secret write-only)
* ``POST /api/integrations/triggers/{source}/test`` — credentials + projects
* ``POST /api/integrations/triggers/{source}/poll`` — poll now

Webhook (exempt from the API token — a tracker cannot send it; authenticated
by the per-source shared secret instead, see ``triggers/webhook.py``):

* ``POST /api/triggers/{source}``
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from aiforge_core.triggers import config, service
from aiforge_core.triggers.model import SOURCES

router = APIRouter()

WEBHOOK_PATHS = frozenset(f"/api/triggers/{s}" for s in SOURCES)


class _Transitions(BaseModel):
    enabled: bool | None = None
    started: str | None = None
    pr: str | None = None
    blocked: str | None = None
    done: str | None = None


class _TriggerCfg(BaseModel):
    enabled: bool | None = None
    label: str | None = None
    keyword: str | None = None
    bot_user: str | None = None
    projects: list[str] | str | None = None
    project_map: dict[str, str] | None = None
    allowed_authors: list[str] | str | None = None
    interval_s: int | None = None
    writeback: bool | None = None
    clarify: bool | None = None
    download_attachments: bool | None = None
    transitions: _Transitions | None = None
    webhook_secret: str | None = None      # write-only
    # GitHub only: a token for an install without GITHUB_TOKEN in its env.
    github_token: str | None = None        # write-only
    github_base_url: str | None = None


def _check(source: str) -> None:
    if source not in SOURCES:
        raise HTTPException(404, f"unknown trigger source {source!r}")


def _github_public() -> dict:
    from aiforge_core.triggers.sources.github import github_conf
    c = github_conf()
    return {"base_url": c["base_url"], "has_token": bool(c["token"]),
            "env_managed": c["env_managed"]}


@router.get("/api/integrations/triggers")
def triggers_get() -> dict:
    st = service.status()
    return {"enabled": config.globally_enabled(),
            "sources": {s: {**config.public(s), "status": st[s]} for s in SOURCES},
            "github": _github_public(),
            "webhook_paths": {s: f"/api/triggers/{s}" for s in SOURCES}}


@router.put("/api/integrations/triggers/{source}")
def triggers_set(source: str, body: _TriggerCfg) -> dict:
    _check(source)
    patch = body.model_dump(exclude_none=True)
    gh_token = patch.pop("github_token", None)
    gh_base = patch.pop("github_base_url", None)
    if source == "github" and (gh_token or gh_base is not None):
        from aiforge_core.config import integrations
        gh: dict = {}
        if gh_token:
            gh["token"] = "".join(gh_token.split())
        if gh_base is not None:
            gh["base_url"] = gh_base.strip().rstrip("/")
        integrations.set_("github", gh)
    try:
        saved = config.update(source, patch)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {**saved, "status": service.status()[source]}


@router.post("/api/integrations/triggers/{source}/test")
def triggers_test(source: str) -> dict:
    _check(source)
    return service.test_connection(source)


@router.post("/api/integrations/triggers/{source}/poll")
def triggers_poll(source: str) -> dict:
    _check(source)
    return service.poll_source(source, force=True)


@router.post("/api/triggers/{source}")
async def triggers_webhook(source: str, request: Request) -> JSONResponse:
    _check(source)
    raw = await request.body()
    if len(raw) > 5 * 1024 * 1024:
        return JSONResponse({"error": "payload too large"}, status_code=413)
    # Off the event loop: resolving the bot identity may call the tracker.
    code, body = await run_in_threadpool(
        service.process_webhook, source, dict(request.headers), raw,
        dict(request.query_params))
    return JSONResponse(body, status_code=code)
