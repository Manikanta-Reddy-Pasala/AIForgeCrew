"""``POST /api/complete`` — inline (ghost-text) code completion for editors.

Protected by the same API-token middleware as every other ``/api/`` route.
Always answers fast: an empty ``completion`` (with ``skipped`` saying why) is
the normal answer when the model is busy with a chat run, too slow for the
budget, or the editor gave up. When the editor disconnects (the user typed
on), the model request is cancelled.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

router = APIRouter()

#: How often the handler checks whether the editor is still there.
_DISCONNECT_POLL_S = 0.05


class ContextFile(BaseModel):
    path: str = Field("", max_length=1024)
    text: str = Field("", max_length=20_000)


class CompleteBody(BaseModel):
    path: str = Field("", max_length=4096, description="The file's path (for the prompt)")
    language: str = Field("", max_length=64, description="Editor language id")
    prefix: str = Field("", max_length=2_000_000, description="Text before the cursor")
    suffix: str = Field("", max_length=2_000_000, description="Text after the cursor")
    max_tokens: "int | None" = Field(None, ge=1, le=512)
    max_lines: "int | None" = Field(None, ge=1, le=200)
    context: "list[ContextFile]" = Field(default_factory=list, max_length=8,
                                         description="Snippets of other open files")


@router.post("/api/complete")
async def complete(body: CompleteBody, request: Request) -> dict:
    from aiforge_core.llm import autocomplete as ac
    req = ac.Request(prefix=body.prefix, suffix=body.suffix, path=body.path,
                     language=body.language, max_tokens=body.max_tokens,
                     max_lines=body.max_lines,
                     context=[(c.path, c.text) for c in body.context])
    work = asyncio.ensure_future(ac.engine().complete(req))

    async def _watch() -> None:
        while not work.done():
            if await request.is_disconnected():
                work.cancel()
                return
            await asyncio.sleep(_DISCONNECT_POLL_S)

    watcher = asyncio.ensure_future(_watch())
    try:
        result = await work
    except asyncio.CancelledError:
        me = asyncio.current_task()
        if me is not None and me.cancelling():
            raise                 # the server is cancelling THIS handler
        # The editor went away: nobody reads this answer.
        return ac.Result(mode="skip", skipped="cancelled").as_dict()
    finally:
        watcher.cancel()
    return result.as_dict()


@router.get("/api/complete/stats")
def complete_stats() -> dict:
    """Counters since start: requests, cache hits, busy skips, timeouts, the
    last latency per mode — and which model the next request would use."""
    from aiforge_core.llm import autocomplete as ac
    eng = ac.engine()
    role = ac.role_for_request()
    try:
        from aiforge_core.llm.router import resolve
        model = resolve(role).model
    except Exception:  # noqa: BLE001
        model = ""
    return {**eng.stats, "cache_size": len(eng.cache), "role": role,
            "model": model, "budget_ms": ac.budget_ms()}
