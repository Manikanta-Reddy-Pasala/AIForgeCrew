"""Actions inbox routes (behind the API token like every other route).

* ``GET  /api/actions/items``              — list (filters: source, section,
  kind, since, include_done, q, needs_reply, order, limit, offset)
* ``GET  /api/actions/counts``             — tab badges
* ``GET  /api/actions/status``             — per-source connection + schedule
* ``POST /api/actions/scan``               — scan all, or ``?source=jira``
  (background by default; ``?wait=true`` returns the pass result)
* ``POST /api/actions/items/{id}/state``   — ``{"action": "seen"|"done"|
  "snooze"|"undo", "until": epoch}``
* ``POST /api/actions/mark-seen``          — ``{"source", "section", "needs_reply"}``
* ``GET/PUT /api/actions/settings``
* ``POST /api/actions/items/{id}/enrich?force=1`` — AI summary etc. (sync)
* ``POST /api/actions/items/{id}/draft``   — ``{"tone", "instructions"}`` → ``{"draft"}``
* ``POST /api/actions/items/{id}/reply``   — ``{"text", "confirm": true, "to"?}``

Shapes are documented in ``aiforge_core/actions/README.md``.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from aiforge_core.actions import scanner, settings, store
from aiforge_core.actions.sources import registry

router = APIRouter()


class _StateBody(BaseModel):
    action: str
    until: float | None = None


class _DraftBody(BaseModel):
    tone: str = "default"
    instructions: str | None = None


class _ReplyBody(BaseModel):
    text: str = ""
    confirm: bool = False
    # email only: narrow the recipients (each must be a thread participant)
    to: list[str] | str | None = None


class _MarkSeen(BaseModel):
    source: str | None = None
    section: str | None = None
    needs_reply: bool | None = None


def _check_source(source: "str | None") -> None:
    if source and source not in registry:
        raise HTTPException(404, f"unknown actions source {source!r}")


@router.get("/api/actions/items")
def actions_items(source: str | None = None, section: str | None = None,
                  kind: str | None = None, since: float | None = None,
                  include_done: bool = False, q: str | None = None,
                  needs_reply: bool | None = None, order: str | None = None,
                  limit: int = Query(200, ge=1, le=1000),
                  offset: int = Query(0, ge=0)) -> dict:
    if order not in (None, "newest", "oldest"):
        raise HTTPException(400, "order must be 'newest' or 'oldest'")
    return store.list_items(source=source or None, section=section or None,
                            kind=kind or None, since=since,
                            include_done=include_done, q=(q or "").strip() or None,
                            needs_reply=needs_reply, order=order, limit=limit,
                            offset=offset)


@router.get("/api/actions/items/{item_id:path}")
def actions_item(item_id: str) -> dict:
    it = store.get(item_id)
    if it is None:
        raise HTTPException(404, "no such item")
    return it


@router.get("/api/actions/counts")
def actions_counts() -> dict:
    return store.counts(tuple(registry.names()))


@router.get("/api/actions/status")
def actions_status() -> dict:
    return scanner.status()


@router.post("/api/actions/scan")
async def actions_scan(source: str | None = None, wait: bool = False) -> dict:
    _check_source(source)
    run = (lambda: scanner.scan_one(source)) if source else scanner.scan_all
    if wait:
        return await run_in_threadpool(run)
    if scanner.busy():
        return {"ok": False, "busy": True, "error": "a scan is already running"}
    from aiforge_core.runtime import background
    started = background.spawn(run, name="actions-scan-now") is not None
    return {"ok": started, "started": started}


@router.post("/api/actions/items/{item_id:path}/state")
def actions_item_state(item_id: str, body: _StateBody) -> dict:
    try:
        it = store.set_state(item_id, body.action, until=body.until)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if it is None:
        raise HTTPException(404, "no such item")
    return {"ok": True, "item": it}


@router.post("/api/actions/items/{item_id:path}/enrich")
def actions_item_enrich(item_id: str, force: bool = False) -> dict:
    from aiforge_core.actions import enrich
    if store.get(item_id) is None:
        raise HTTPException(404, "no such item")
    if not enrich.model_configured():
        raise HTTPException(409, "no AI model configured (Settings → Models)")
    it = enrich.enrich_item(item_id, force=force)
    if it is None:
        raise HTTPException(404, "no such item")
    return it


@router.post("/api/actions/items/{item_id:path}/draft")
def actions_item_draft(item_id: str, body: _DraftBody) -> dict:
    from aiforge_core.actions import enrich
    it = store.get(item_id)
    if it is None:
        raise HTTPException(404, "no such item")
    if body.tone not in enrich.TONES:
        raise HTTPException(400, f"tone must be one of {', '.join(enrich.TONES)}")
    if not enrich.model_configured():
        raise HTTPException(409, "no AI model configured (Settings → Models)")
    try:
        text = enrich.draft(it, tone=body.tone, instructions=body.instructions or "")
    except Exception as exc:  # noqa: BLE001 — model down / empty: say so
        raise HTTPException(502, f"draft failed: {exc}") from exc
    return {"draft": text}


@router.post("/api/actions/items/{item_id:path}/reply")
def actions_item_reply(item_id: str, body: _ReplyBody) -> dict:
    from aiforge_core.actions import reply
    if not body.confirm:
        return {"ok": False, "error": "confirm_required",
                "hint": "send {\"confirm\": true} to post this reply"}
    if store.get(item_id) is None:
        raise HTTPException(404, "no such item")
    return reply.send(item_id, body.text, to=body.to)


@router.post("/api/actions/mark-seen")
def actions_mark_seen(body: _MarkSeen) -> dict:
    _check_source(body.source)
    n = store.mark_seen(source=body.source, section=body.section,
                        needs_reply=body.needs_reply)
    return {"ok": True, "updated": n}


@router.get("/api/actions/settings")
def actions_settings_get() -> dict:
    return {**settings.get(), "effective_interval_s": settings.interval_s(),
            "interval_env_managed": settings.interval_env_managed()}


@router.put("/api/actions/settings")
def actions_settings_put(body: dict) -> dict:
    try:
        settings.put(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return actions_settings_get()


__all__ = ["router"]
