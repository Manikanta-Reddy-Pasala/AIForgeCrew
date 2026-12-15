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


# ── Settings → Browser: saved logins for the browse tool ─────────────────
class BrowserLoginsBody(BaseModel):
    keep_logins: bool | None = None
    sites: list[str] | str | None = None


@router.get("/api/runtime/browser-logins")
def browser_logins_get() -> dict:
    from aiforge_core.runtime.tools import browser_logins
    return browser_logins.status()


@router.put("/api/runtime/browser-logins")
def browser_logins_put(body: BrowserLoginsBody) -> dict:
    from aiforge_core.runtime.tools import browser_logins
    return {"ok": True, **browser_logins.save_settings(
        keep_logins=body.keep_logins, sites=body.sites)}


@router.post("/api/runtime/browser-logins/forget")
def browser_logins_forget() -> dict:
    from aiforge_core.runtime.tools import browser_logins
    n = browser_logins.forget()
    return {"ok": True, "forgotten": n, **browser_logins.status()}
