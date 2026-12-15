"""Settings → Network: the explicit "Don't verify TLS certificates" switch.

``GET /api/runtime/tls`` — the global switch, the per-service scopes (model
endpoints, web fetch, MCP, memory, GitHub), the per-integration flags (read
only here; each integration card saves its own) and the CA bundle in use.
``PUT /api/runtime/tls`` — change the global switch and/or the scopes. Takes
effect on the next connection (``net.tls`` reads the file live).
"""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter()


class TlsBody(BaseModel):
    insecure_all: bool | None = None
    scopes: dict[str, bool] | None = None


@router.get("/api/runtime/tls")
def tls_get() -> dict:
    from aiforge_core.net import tls
    return tls.status()


@router.put("/api/runtime/tls")
def tls_put(body: TlsBody) -> dict:
    from aiforge_core.net import tls
    tls.save_settings(insecure_all=body.insecure_all, scopes=body.scopes)
    return {"ok": True, **tls.status()}
