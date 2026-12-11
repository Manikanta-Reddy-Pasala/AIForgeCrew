"""PR babysitter routes (runtime/pr_babysit).

* ``GET  /api/tickets/{identifier}/babysit``  — the ticket's babysit record
* ``GET  /api/pr-babysit``                    — every PR being watched
* ``POST /api/pr-babysit/check``              — run a pass now. The poll is
  the primary trigger (works behind a firewall); a forge webhook or a CI job
  can POST here (optionally ``{"ticket": "AF-1"}`` or ``{"pr_url": …}``) to
  make the next pass immediate instead of waiting for the interval.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()


class BabysitCheck(BaseModel):
    ticket: "str | None" = None
    pr_url: "str | None" = None


@router.get("/api/tickets/{identifier}/babysit",
            responses={404: {"description": "Not found"}})
def ticket_babysit(identifier: str) -> dict:
    from aiforge_core.runtime import pr_babysit
    out = pr_babysit.get_state(identifier)
    if out is None:
        raise HTTPException(404, f"ticket {identifier} not found")
    return out


@router.get("/api/pr-babysit")
def babysit_list() -> dict:
    from aiforge_core.runtime import pr_babysit
    rows = []
    for t in pr_babysit.watched():
        bs = (t.metadata or {}).get("babysit") or {}
        rows.append({"identifier": t.identifier, "ticket_status": t.status,
                     "pr_url": bs.get("pr_url"), "status": bs.get("status"),
                     "attempts": bs.get("attempts"),
                     "max_attempts": bs.get("max_attempts"),
                     "ci": bs.get("ci"), "last_action": bs.get("last_action")})
    return {"enabled": pr_babysit.enabled(), "watching": rows}


@router.post("/api/pr-babysit/check")
def babysit_check(payload: "BabysitCheck | None" = None) -> dict:
    from aiforge_core.runtime import pr_babysit
    only = None
    if payload and payload.ticket:
        only = payload.ticket
    elif payload and payload.pr_url:
        row = pr_babysit.find_ticket_for(payload.pr_url)
        if row is None:
            raise HTTPException(404, "no babysat ticket for that PR")
        only = row.get("identifier")
    return pr_babysit.tick(only=only)


__all__ = ["router"]
