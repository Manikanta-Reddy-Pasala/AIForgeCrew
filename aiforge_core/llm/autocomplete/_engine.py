"""Inline (ghost-text) completion: one short, cheap model call per keystroke pause.

Everything here is built around two facts. The editor throws most answers
away — the user keeps typing — so an answer that is late is worth nothing;
and the model it calls is usually the same one a chat run is using, so an
autocomplete request must never make a person's chat wait.

Hence:

* a hard wall-clock budget (``autocomplete_budget_ms``, default 1500): past
  it the answer is empty, never late;
* low priority: while a chat run is in flight on a server that serves one
  request at a time, the answer is empty at once — no request is sent;
* latest wins: when more requests are in flight than allowed, the oldest is
  cancelled (its user has typed past it);
* the caller can cancel (the API cancels when the editor disconnects);
* FIM first (``/v1/completions`` with the model family's template), the chat
  endpoint with a strict prompt when the server or model can't do FIM;
* a small LRU (exact and typed-ahead hits) so repeats cost nothing.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass, field

from . import _post, _templates
from ._cache import CompletionCache

_log = logging.getLogger("aiforge.autocomplete")

ROLE = "autocomplete"
FALLBACK_ROLE = "chat"

DEFAULT_BUDGET_MS = 1500
DEFAULT_MAX_TOKENS = 64
DEFAULT_PREFIX_CHARS = 3000
DEFAULT_SUFFIX_CHARS = 1000
DEFAULT_MAX_LINES = 12
#: Extra context (other open files) total, chars.
CONTEXT_CHARS = 1500
#: How long a probe answer (FIM works / doesn't) holds per endpoint+model.
_STATE_TTL_S = 600.0
#: A model call that went out from ANY process this recently means the
#: server's slot is taken (team runner, jobs) — see interactive_gate.
_RECENT_CALL_S = 3.0
#: Server-side stop at the first blank line: the post-processing would cut
#: there anyway, and generation past it is wasted budget.
BLANK_LINE_STOP = "\n\n"


# ── settings ──────────────────────────────────────────────────────────────

def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _rs(name: str, default: int) -> int:
    try:
        from aiforge_core.config import runtime_settings
        return int(runtime_settings.get(name))
    except Exception:  # noqa: BLE001
        return default


def budget_ms() -> int:
    return max(50, _rs("autocomplete_budget_ms", DEFAULT_BUDGET_MS))


def default_max_tokens() -> int:
    return max(1, _rs("autocomplete_max_tokens", DEFAULT_MAX_TOKENS))


def prefix_chars() -> int:
    return max(200, _int_env("AIFORGE_AUTOCOMPLETE_PREFIX_CHARS", DEFAULT_PREFIX_CHARS))


def suffix_chars() -> int:
    return max(0, _int_env("AIFORGE_AUTOCOMPLETE_SUFFIX_CHARS", DEFAULT_SUFFIX_CHARS))


def max_inflight() -> int:
    return max(1, _int_env("AIFORGE_AUTOCOMPLETE_MAX_INFLIGHT", 2))


# ── request / result ──────────────────────────────────────────────────────

@dataclass
class Request:
    prefix: str
    suffix: str = ""
    path: str = ""
    language: str = ""
    max_tokens: "int | None" = None
    max_lines: "int | None" = None
    #: Other open files: (path, text) — short snippets the editor chose.
    context: "list[tuple[str, str]]" = field(default_factory=list)


@dataclass
class Result:
    completion: str = ""
    mode: str = ""              # fim:<template> | chat | cache | skip
    model: str = ""
    ms: int = 0
    skipped: "str | None" = None   # busy | timeout | cancelled | error | empty
    cached: bool = False

    def as_dict(self) -> dict:
        return {"completion": self.completion, "mode": self.mode,
                "model": self.model, "ms": self.ms, "skipped": self.skipped,
                "cached": self.cached}


# ── context trimming ──────────────────────────────────────────────────────

def trim(prefix: str, suffix: str, pchars: int, schars: int) -> "tuple[str, str]":
    """Keep the ``pchars`` before the cursor and ``schars`` after it, on line
    boundaries (a half line at the cut edge only confuses the model)."""
    if len(prefix) > pchars:
        prefix = prefix[-pchars:]
        nl = prefix.find("\n")
        if 0 <= nl < len(prefix) - 1:
            prefix = prefix[nl + 1:]
    if len(suffix) > schars:
        suffix = suffix[:schars]
        nl = suffix.rfind("\n")
        if nl > 0:
            suffix = suffix[:nl + 1]
    return prefix, suffix


def _context_files(req: Request) -> "list[tuple[str, str]]":
    out: list[tuple[str, str]] = []
    left = CONTEXT_CHARS
    for path, text in req.context[:4]:
        if left <= 0:
            break
        t = (text or "")[:left]
        if t.strip():
            out.append((path or "other", t))
            left -= len(t)
    return out


# ── endpoint + priority ───────────────────────────────────────────────────

def role_for_request() -> str:
    """``autocomplete`` when that role names a model of its own (Settings pin
    or ``AIFORGE_AUTOCOMPLETE_MODEL``); otherwise the chat model's role."""
    if (os.environ.get("AIFORGE_AUTOCOMPLETE_MODEL") or "").strip():
        return ROLE
    try:
        from aiforge_core.config.agent_config import _resolve
        if ROLE in _resolve._roles_with_own_model():
            return ROLE
    except Exception:  # noqa: BLE001
        pass
    return FALLBACK_ROLE


def endpoint(role: str):
    from aiforge_core.llm.router import resolve
    return resolve(role)


def slot_busy(role: str) -> bool:
    """True when a request now would queue in front of (or behind) a person's
    chat: a run is in flight (or a model call just went out from another
    process) on the same server, and that server serves one request at a
    time. Never raises — unknown is "not busy"."""
    try:
        from aiforge_core.llm import hooks, interactive_gate, slots
        active = hooks.is_foreground_active() or (
            interactive_gate.since_last() < _RECENT_CALL_S)
        if not active:
            return False
        if role != slots.CHAT_ROLE and not slots.same_server(role, slots.CHAT_ROLE):
            return False
        return slots.llm_slots(role) <= 1
    except Exception:  # noqa: BLE001
        return False


# ── FIM capability memory ─────────────────────────────────────────────────

_STATE_LOCK = threading.Lock()
#: (base_url, model) -> (checked_at, template name | "chat")
_FIM_STATE: "dict[tuple[str, str], tuple[float, str]]" = {}
#: base_urls whose chat endpoint refused the reasoning-off fields.
_PLAIN_CHAT: "set[tuple[str, str]]" = set()


def _remembered(base: str, model: str) -> "str | None":
    with _STATE_LOCK:
        hit = _FIM_STATE.get((base, model))
    if hit and time.monotonic() - hit[0] < _STATE_TTL_S:
        return hit[1]
    return None


def _remember(base: str, model: str, what: str) -> None:
    with _STATE_LOCK:
        _FIM_STATE[(base, model)] = (time.monotonic(), what)


def plan(model: str, base: str) -> "tuple[_templates.FimTemplate | None, bool]":
    """(template or None for chat, is_probe)."""
    pick = _templates.choose(model)
    if pick == _templates.CHAT:
        return None, False
    if isinstance(pick, _templates.FimTemplate):
        known = _remembered(base, model)
        return (None, False) if known == _templates.CHAT else (pick, False)
    known = _remembered(base, model)
    if known == _templates.CHAT:
        return None, False
    if known in _templates.TEMPLATES:
        return _templates.TEMPLATES[known], False
    return _templates.TEMPLATES["qwen"], True


_STRAY = ("<|fim", "<fim_", "<PRE>", "<SUF>", "<MID>", "<｜fim", "[SUFFIX]",
          "[PREFIX]", "<|file_sep|>", "<|endoftext|>")


def _stray_tokens(text: str) -> bool:
    return any(s in text for s in _STRAY)


# ── HTTP ──────────────────────────────────────────────────────────────────

_CLIENTS: "dict[tuple, object]" = {}
_CLIENT_LOCK = threading.Lock()


def _client(base: str, insecure: bool):
    import httpx
    from aiforge_core.llm._ssl import context_for, insecure_context, verify_off
    # One keep-alive client per event loop and host: a client is bound to the
    # loop it was first used on.
    loop = asyncio.get_running_loop()
    # verify_off in the key: toggling "Don't verify TLS" in Settings must not
    # keep serving a client built under the old setting.
    key = (id(loop), base.split("/")[2] if "://" in base else base, insecure,
           verify_off(base))
    with _CLIENT_LOCK:
        hit = _CLIENTS.get(key)
        if hit is not None and hit[0] is loop and not hit[1].is_closed:
            return hit[1]
        verify: object = True
        if base.lower().startswith("https://"):
            ctx = insecure_context(base) if insecure else context_for(base)
            verify = ctx if ctx is not None else True
        c = httpx.AsyncClient(verify=verify, timeout=httpx.Timeout(30.0, connect=3.0),
                              limits=httpx.Limits(max_keepalive_connections=4))
        _CLIENTS[key] = (loop, c)
        return c


def _headers(api_key: str) -> dict:
    h = {"Content-Type": "application/json"}
    if api_key and api_key != "not-needed":
        h["Authorization"] = f"Bearer {api_key}"
    try:
        from aiforge_core.llm.user_agent import user_agent
        h["User-Agent"] = user_agent()
    except Exception:  # noqa: BLE001
        pass
    return h


class _Unsupported(Exception):
    """The server has no usable /v1/completions (404/405/501, or 400 on prompt)."""


async def _http_post(ep, path: str, body: dict) -> "tuple[int, dict]":
    client = _client(ep.base_url, bool((ep.extras or {}).get("insecure_tls")))
    r = await client.post(ep.base_url.rstrip("/") + path, json=body,
                          headers=_headers(ep.api_key))
    try:
        data = r.json()
    except ValueError:
        data = {}
    return r.status_code, data if isinstance(data, dict) else {}


async def call_fim(ep, tpl, prefix: str, suffix: str, max_tokens: int,
                   files: "list[tuple[str, str]]") -> str:
    # The OpenAI API caps ``stop`` at 4: the family's three most likely
    # run-on tokens plus a blank line (a completion stops at the end of its
    # block); every other stop token is cut out below.
    body = {"model": ep.model, "prompt": tpl.render(prefix, suffix, files),
            "max_tokens": max_tokens, "temperature": 0, "stream": False,
            "stop": list(tpl.stop)[:3] + [BLANK_LINE_STOP]}
    status, data = await _http_post(ep, "/completions", body)
    if status in (404, 405, 501) or (status == 400 and "prompt" in str(data).lower()):
        raise _Unsupported(str(status))
    if status >= 400:
        raise RuntimeError(f"completions {status}: {str(data)[:200]}")
    ch = (data.get("choices") or [{}])[0]
    text = ch.get("text")
    if text is None:                     # some servers answer in chat shape
        text = (ch.get("message") or {}).get("content") or ""
    cut = text
    for s in tpl.stop:
        i = cut.find(s)
        if i >= 0:
            cut = cut[:i]
    if cut == text and ch.get("finish_reason") == "length":
        cut = text = _post.drop_partial_line(text)
    if text.strip() and not cut.strip():
        # Nothing but template tokens: the model is writing the template out
        # as text — wrong family. Hand the raw text back for the check.
        return text
    return cut


_CHAT_SYSTEM = (
    "You are a code completion engine inside an editor. You are shown a file "
    "with the cursor marked <CURSOR>. Reply with ONLY the code to insert at the "
    "cursor: no explanation, no markdown fences, do not repeat code that is "
    "already before or after the cursor. Complete the current statement or "
    "block only. If nothing should be inserted, reply with nothing.")


def chat_messages(req: Request, prefix: str, suffix: str,
                  files: "list[tuple[str, str]]") -> list:
    lang = req.language or ""
    parts = []
    for p, t in files:
        parts.append(f"Related file {p}:\n{t}\n")
    parts.append(f"File: {req.path or 'untitled'}" + (f" ({lang})" if lang else ""))
    parts.append(f"```{lang}\n{prefix}<CURSOR>{suffix}\n```")
    parts.append("Code to insert at <CURSOR>:")
    return [{"role": "system", "content": _CHAT_SYSTEM},
            {"role": "user", "content": "\n".join(parts)}]


async def call_chat(ep, req: Request, prefix: str, suffix: str, max_tokens: int,
                    files: "list[tuple[str, str]]") -> str:
    body: dict = {"model": ep.model, "messages": chat_messages(req, prefix, suffix, files),
                  "max_tokens": max_tokens, "temperature": 0, "stream": False}
    key = (ep.base_url, ep.model)
    extras: dict = {}
    if key not in _PLAIN_CHAT:
        try:
            from aiforge_core.llm import reasoning
            extras = reasoning.off_extras(ep.model, ep.base_url)
        except Exception:  # noqa: BLE001
            extras = {}
    status, data = await _http_post(ep, "/chat/completions", {**body, **extras})
    if status == 400 and extras:
        _PLAIN_CHAT.add(key)
        status, data = await _http_post(ep, "/chat/completions", body)
    if status >= 400:
        raise RuntimeError(f"chat {status}: {str(data)[:200]}")
    ch = (data.get("choices") or [{}])[0]
    text = (ch.get("message") or {}).get("content") or ch.get("text") or ""
    if ch.get("finish_reason") == "length":
        text = _post.drop_partial_line(text)
    return text


# ── the engine ────────────────────────────────────────────────────────────

class Engine:
    def __init__(self, cache_size: int = 256):
        self.cache = CompletionCache(cache_size)
        self._inflight: "list[asyncio.Task]" = []
        self._lock = threading.Lock()
        self.stats: dict = {"requests": 0, "cache": 0, "busy": 0, "timeout": 0,
                            "cancelled": 0, "error": 0, "fim": 0, "chat": 0,
                            "last_ms": {}}

    def _note(self, what: str, ms: "int | None" = None) -> None:
        with self._lock:
            self.stats[what] = self.stats.get(what, 0) + 1
            if ms is not None:
                self.stats["last_ms"][what] = ms

    def _admit(self, task: "asyncio.Task") -> None:
        """Latest wins: past the in-flight limit the OLDEST request is
        cancelled — its user has typed past it."""
        with self._lock:
            self._inflight = [t for t in self._inflight if not t.done()]
            self._inflight.append(task)
            extra = len(self._inflight) - max_inflight()
            old = self._inflight[:extra] if extra > 0 else []
        for t in old:
            t.cancel()

    async def complete(self, req: Request) -> Result:
        t0 = time.perf_counter()
        ms = lambda: int((time.perf_counter() - t0) * 1000)  # noqa: E731
        self._note("requests")
        role = role_for_request()
        try:
            ep = endpoint(role)
        except Exception as exc:  # noqa: BLE001
            _log.debug("autocomplete: no endpoint: %s", exc)
            self._note("error")
            return Result(mode="skip", skipped="error", ms=ms())
        prefix, suffix = trim(req.prefix or "", req.suffix or "",
                              prefix_chars(), suffix_chars())
        max_lines = req.max_lines or DEFAULT_MAX_LINES
        scope = f"{ep.base_url}|{ep.model}|{req.language}|{max_lines}"
        hit = self.cache.get(scope, prefix, suffix)
        if hit is not None:
            self._note("cache", ms())
            return Result(completion=hit, mode="cache", model=ep.model,
                          ms=ms(), cached=True)
        # In a thread: the slot count may need a (cached, but first-time
        # networked) probe of the model server, which must not stall the loop.
        if await asyncio.to_thread(slot_busy, role):
            self._note("busy")
            return Result(mode="skip", model=ep.model, skipped="busy", ms=ms())
        max_tokens = max(1, min(req.max_tokens or default_max_tokens(), 512))
        task = asyncio.ensure_future(self._generate(ep, req, prefix, suffix,
                                                    max_tokens, max_lines))
        self._admit(task)
        try:
            text, mode = await asyncio.wait_for(task, budget_ms() / 1000.0)
        except asyncio.TimeoutError:
            self._note("timeout", ms())
            return Result(mode="skip", model=ep.model, skipped="timeout", ms=ms())
        except asyncio.CancelledError:
            # Cancelled by a newer request (latest wins) or by the caller.
            self._note("cancelled")
            if _caller_cancelled():
                raise
            return Result(mode="skip", model=ep.model, skipped="cancelled", ms=ms())
        except Exception as exc:  # noqa: BLE001
            _log.info("autocomplete failed (%s): %s", ep.model, exc)
            self._note("error")
            return Result(mode="skip", model=ep.model, skipped="error", ms=ms())
        self.cache.put(scope, prefix, suffix, text)
        self._note("fim" if mode.startswith("fim") else "chat", ms())
        return Result(completion=text, mode=mode, model=ep.model, ms=ms(),
                      skipped=None if text else "empty")

    async def _generate(self, ep, req: Request, prefix: str, suffix: str,
                        max_tokens: int, max_lines: int) -> "tuple[str, str]":
        files = _context_files(req)
        tpl, probing = plan(ep.model, ep.base_url)
        if tpl is not None:
            try:
                raw = await call_fim(ep, tpl, prefix, suffix, max_tokens, files)
            except _Unsupported:
                _remember(ep.base_url, ep.model, _templates.CHAT)
                raw = None
            if raw is not None:
                if _stray_tokens(raw):
                    # The model writes the template out as text: wrong family.
                    _remember(ep.base_url, ep.model, _templates.CHAT)
                else:
                    if probing and raw.strip():
                        _remember(ep.base_url, ep.model, tpl.name)
                    return (_post.clean(raw, prefix, suffix, chat=False,
                                        max_lines=max_lines), f"fim:{tpl.name}")
        raw = await call_chat(ep, req, prefix, suffix, max_tokens, files)
        return _post.clean(raw, prefix, suffix, chat=True, max_lines=max_lines), "chat"


def _caller_cancelled() -> bool:
    """The surrounding task itself is being cancelled (client went away),
    as opposed to only the inner generation (a newer request won)."""
    t = asyncio.current_task()
    try:
        return bool(t is not None and t.cancelling())
    except AttributeError:          # Python < 3.11
        return False


_ENGINE: "Engine | None" = None
_ENGINE_LOCK = threading.Lock()


def engine() -> Engine:
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = Engine()
        return _ENGINE


def reset() -> None:
    """Forget cache, capability memory and clients (tests)."""
    global _ENGINE
    with _ENGINE_LOCK:
        _ENGINE = None
    with _STATE_LOCK:
        _FIM_STATE.clear()
        _PLAIN_CHAT.clear()
    with _CLIENT_LOCK:
        _CLIENTS.clear()
