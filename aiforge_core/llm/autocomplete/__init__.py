"""Inline code completion (editor ghost text) — see :mod:`._engine`.

``POST /api/complete`` (api/routes/complete.py) is the only caller. The model
is the ``autocomplete`` role's when Settings pins one, else the chat model.
"""
from __future__ import annotations

from ._engine import (
    DEFAULT_BUDGET_MS,
    DEFAULT_MAX_TOKENS,
    ROLE,
    Engine,
    Request,
    Result,
    budget_ms,
    engine,
    reset,
    role_for_request,
    slot_busy,
    trim,
)

__all__ = ["DEFAULT_BUDGET_MS", "DEFAULT_MAX_TOKENS", "ROLE", "Engine", "Request",
           "Result", "budget_ms", "engine", "reset", "role_for_request",
           "slot_busy", "trim"]
