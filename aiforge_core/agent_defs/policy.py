"""The run policy of an agent-as-code run, as the chat loop sees it.

A headless run binds one :class:`RunPolicy` in a context variable for as long
as it drives ``run_chat_agent``. The loop's hooks read it at CALL time:

* ``check_tool`` — the tool allowlist/denylist, asked before every dispatch
  (``_turn/_tool_allow``) and again inside ``_invoke_tool`` (batched reads run
  on worker threads with a copied context, so they see the same policy);
* ``native_filter`` — the tool schemas the model is offered;
* ``model_override`` — the model id ``llm.router.resolve`` returns;
* ``refuse_all_gated`` — an unattended gate rejects instead of auto-approving;
* ``max_fresh_starts`` — "keep going" restarts allowed for this run;
* ``add_tokens`` — provider-reported token usage, summed per run.

Outside such a run nothing is bound and every hook is a no-op, so ordinary
chat turns behave exactly as before.
"""
from __future__ import annotations

import contextlib
import contextvars
import fnmatch
import threading
from dataclasses import dataclass, field

# Bookkeeping calls the loop handles itself: they never touch the workspace or
# the network, and a run cannot finish its board without them.
ALWAYS_ALLOWED = frozenset({"plan_progress", "tool_help"})


@dataclass
class RunPolicy:
    allow: tuple[str, ...] | None = None      # None = every tool
    deny: tuple[str, ...] = ()
    model: str | None = None
    refuse_all_gated: bool = False
    max_fresh_starts: int = 0
    max_seconds: int = 0
    tokens: dict = field(default_factory=lambda: {"prompt": 0, "completion": 0})
    blocked: list = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def permits(self, name: str) -> bool:
        name = str(name or "")
        if name in ALWAYS_ALLOWED:
            return True
        if any(fnmatch.fnmatchcase(name, pat) for pat in self.deny):
            return False
        if self.allow is None:
            return True
        return any(fnmatch.fnmatchcase(name, pat) for pat in self.allow)


_POLICY: contextvars.ContextVar = contextvars.ContextVar(
    "aiforge_agent_def_policy", default=None)


def current() -> RunPolicy | None:
    return _POLICY.get()


@contextlib.contextmanager
def bound(policy: RunPolicy | None):
    """Bind ``policy`` for the duration of the block (this thread's context)."""
    tok = _POLICY.set(policy)
    try:
        yield policy
    finally:
        _POLICY.reset(tok)


def bind(policy: RunPolicy | None):
    """Bind without a block; returns the token for :func:`unbind`."""
    return _POLICY.set(policy)


def unbind(token) -> None:
    _POLICY.reset(token)


def check_tool(name: str) -> dict | None:
    """None when the call may run, else the refusal the model reads."""
    pol = _POLICY.get()
    if pol is None or pol.permits(name):
        return None
    with pol._lock:
        pol.blocked.append(str(name))
    allowed = ", ".join(pol.allow) if pol.allow is not None else "all but the denied"
    return {"ok": False, "blocked": "agent_def_tools",
            "error": f"'{name}' is not allowed for this agent",
            "hint": (f"This agent may only use: {allowed}. Do not call "
                     f"'{name}' again; finish the task with the allowed tools "
                     "or say in the final answer what is missing.")}


def native_filter(schemas: list) -> list:
    """Drop the schemas of tools this run may not call."""
    pol = _POLICY.get()
    if pol is None:
        return schemas
    out = []
    for s in schemas or []:
        try:
            name = s["function"]["name"]
        except Exception:  # noqa: BLE001 — not a function schema: keep it
            out.append(s)
            continue
        if pol.permits(name):
            out.append(s)
    return out


def allowed_extras() -> set:
    """Exact tool names the allowlist names, so the native selection offers
    them even when they are not in the core set."""
    pol = _POLICY.get()
    if pol is None or pol.allow is None:
        return set()
    return {p for p in pol.allow if not any(c in p for c in "*?[")}


def model_override() -> str | None:
    pol = _POLICY.get()
    return pol.model if pol is not None and pol.model else None


def refuse_all_gated() -> bool:
    pol = _POLICY.get()
    return bool(pol is not None and pol.refuse_all_gated)


def fresh_starts() -> int | None:
    """The run's fresh-start budget, or None outside an agent run."""
    pol = _POLICY.get()
    return None if pol is None else max(0, int(pol.max_fresh_starts or 0))


def max_seconds() -> int | None:
    pol = _POLICY.get()
    return None if pol is None else max(0, int(pol.max_seconds or 0))


def add_tokens(prompt_tokens: int = 0, completion_tokens: int = 0) -> None:
    pol = _POLICY.get()
    if pol is None:
        return
    with pol._lock:
        pol.tokens["prompt"] += max(0, int(prompt_tokens or 0))
        pol.tokens["completion"] += max(0, int(completion_tokens or 0))
