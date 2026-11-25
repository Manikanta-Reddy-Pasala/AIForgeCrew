"""One-shot chat-completions client with provider fallback + cloud escalation.

KISS surface — just call :func:`complete`. Builds an OpenAI-compat
request body, posts to the resolved endpoint, returns
``message.content`` (or ``reasoning_content`` when content empty).

Three retry layers, in order:

1. **Pre-flight escalation** — if the prompt is too big for the local
   model's context window, :func:`router.escalate` returns a cloud
   Endpoint and the call is sent there directly. No local round-trip
   wasted.
2. **Quality fallback** — local 200-OK with empty content (mlx-lm tool
   call bug, garbage JSON) retries on the next available provider.
3. **Transport fallback** — connection / DNS / HTTP error retries on
   the next available provider once.

Per-call kwargs map to OpenAI body fields:
``temperature``, ``max_tokens``, ``top_p``, ``timeout_s``,
``extras`` (merged into body verbatim — pass
``{"chat_template_kwargs": {...}}`` for mlx-lm template kwargs).

This module was split (grouped by concern) into ``_helpers`` / ``_text`` /
``_errors`` / ``_http`` (with ``_http_stream`` / ``_http_retry``) submodules,
plus ``_attempt`` (one attempt:
``_try_post``), ``_chain`` (the model chain) and ``_missing`` (an unserved
model). ``complete`` / ``complete_raw`` / ``_complete_impl`` /
``trace_generation`` stay here. The moved code looks these names up on this
package when it runs, so a test that replaces them here still takes effect:
``resolve``, ``escalate``, ``fallback``, ``_try_post``, ``_post_with_retry``,
``_record_usage``, ``_build_body``, ``_log``, ``_complete_impl``,
``complete`` and ``complete_raw``. Other helpers must be patched in the module
that defines them. The package re-exports the former top-level surface, so
``client.<name>`` and ``from aiforge_core.llm.client import <name>`` work as
before.
"""
from __future__ import annotations

import contextvars
import io
import json  # noqa: F401  # tests reach client.json
import logging
import re
import threading
import time  # noqa: F401  # tests patch time.sleep through client
import urllib.request

from .. import hooks, providers as _providers
from .. import rate_limiter as _rl
from .._ssl import ca_bundle as _ssl_ca_bundle
from .._ssl import auto_relax_internal as _ssl_auto_relax
from .._ssl import context_for as _ssl_context_for
from .._ssl import insecure_context as _ssl_insecure
from ..router import escalate, fallback, resolve
from ..types import Endpoint
from ._attempt import (  # noqa: F401  # re-exported
    _attempt_payload,
    _is_fast_role,
    _jitter,
    _note_transport_failure,
    _record_empty,
    _try_post,
)
from ._chain import (  # noqa: F401  # re-exported
    _chain_endpoint,
    _chain_rows,
    _has_non_text_content,
    _model_chain_blocked,
    _model_chain_enabled,
    _native_chain_post,
    _native_model_chain,
    _try_model_chain,
)
from ._errors import (
    _MODEL_DROP_MARKERS,
    _TRANSIENT_HTTP,
    _http_err_body,
    _is_transient_exc,
    _LLMCancelled,
    _ModelReloading,
    _raise_if_model_dropped,
)
from ._helpers import _estimate_tokens, _float_env, _int_env, _log, _record_usage
from ._http_stream import ContentOverCap, ReasoningOverCap  # noqa: F401  # re-exported
from ._http import (
    _CANCEL,
    _NON_BODY_EXTRA_KEYS,
    _build_body,
    _post,
    _post_cancellable,
    _post_ctx,
    _post_headers,
    _post_with_retry,
    _preflight,
    set_cancel_event,
    set_delta_sink,
    shipped_timeout,  # re-export: callers above the transport
)
from ._missing import (  # noqa: F401  # re-exported
    autofallback_enabled,
    _diagnose_missing,
    _exhausted_error,
    _log_model_missing,
    _looks_like_a_model_error,
    _model_missing_error,
    _substitute_attempt,
)
from ._models import model_missing
from ._stream_health import LLMStreamStalled
from ._text import (  # noqa: F401  # tests reach these as client.<name>
    _THINK_CLOSE_ONLY_RE,
    _THINK_LEAD_RE,
    _THINK_OPEN_RE,
    _append_no_think,
    _extract_text,
    _is_garbage,
    _strip_think,
    strip_think,
)

__all__ = [
    "complete",
    "complete_raw",
    "set_cancel_event",
    "set_delta_sink",
    "resolve",
    "escalate",
    "fallback",
    "model_missing",
    "Endpoint",
    "LLMStreamStalled",
]


def trace_generation(role: str, messages: list[dict], output: str,
                      latency_ms: int, error: str = "") -> None:
    """Mirror one completion to Langfuse when configured (env keys). Pure
    side-channel: soft-fails, never touches the call result. The file-based
    tracing (perf/observability/chat_trace) is unaffected and stays the
    source of truth."""
    try:
        from aiforge_core.integrations import langfuse_adapter as _lf
        if not _lf.enabled():
            return
        from aiforge_core.runtime import chat_private
        if chat_private.current():
            return              # a temporary chat sends nothing to tracing
        model = ""
        try:
            model = resolve(role).model
        except Exception:  # noqa: BLE001
            model = ""
        try:
            _sid = hooks.session_id()
        except Exception:  # noqa: BLE001
            _sid = None
        _lf.record_generation(role=role, model=model, messages=messages,
                              output=output, latency_ms=latency_ms,
                              error=error, session_id=_sid)
    except Exception:  # noqa: BLE001 — tracing must never break a turn
        pass


def _with_language(role: str, messages: list[dict]) -> list[dict]:
    """The operator's reply language (Settings) added to the system message —
    every model call that writes for people passes through here or the ADK
    wrapper. Never breaks a call."""
    try:
        from aiforge_core.config import response_language
        return response_language.apply(role, messages)
    except Exception:  # noqa: BLE001 — a language hint is never worth a failed call
        return messages


def complete(role: str, messages: list[dict], *,
             temperature: float | None = None,
             max_tokens: int | None = None,
             top_p: float | None = None,
             extras: dict | None = None,
             timeout_s: int | None = None) -> str:
    """Timed wrapper around the LLM call — records wall-ms under family "LLM"
    keyed by ``role`` (stable), then delegates to the real implementation.
    Perf recording soft-fails and never affects the call result. When
    Langfuse env keys are set, every completion is also mirrored there
    (aiforge_core/integrations/langfuse_adapter)."""
    messages = _with_language(role, messages)
    from aiforge_core.llm import background_gate
    background_gate.wait_for_foreground(role)
    # Only the IMPORT is guarded — an exception raised from inside
    # _complete_impl must propagate, never trigger a SECOND (double-cost) call.
    import time as _time
    _t0 = _time.monotonic()
    kw = {"temperature": temperature, "max_tokens": max_tokens,
          "top_p": top_p, "extras": extras, "timeout_s": timeout_s}
    try:
        with hooks.timed_perf("LLM", role):
            out = _waiting(role, lambda: _complete_impl(role, messages, **kw))
    except Exception as exc:
        trace_generation(role, messages, "",
                          int((_time.monotonic() - _t0) * 1000),
                          error=str(exc))
        raise
    trace_generation(role, messages, out or "",
                      int((_time.monotonic() - _t0) * 1000))
    return out


def _waiting(role: str, call):
    """``call()``, waiting out a model OUTAGE and re-sending (see
    :mod:`aiforge_core.llm.model_wait`). The role's own endpoint is the one
    probed: the chain behind it has already been tried by ``call``."""
    from aiforge_core.llm import model_wait

    def _endpoint():
        try:
            # The model the request really goes to: the turn's failover
            # target once it moved there (llm/model_failover).
            from aiforge_core.llm import model_failover
            ep = model_failover.sticky_endpoint(resolve(role))
            return ep.base_url, ep.api_key or "", ep.model
        except Exception:  # noqa: BLE001 — cannot resolve: nothing to probe
            return "", "", ""
    return model_wait.call_with_wait(call, endpoint=_endpoint, what=role)


def complete_raw(role: str, messages: list[dict], *,
                 tools: list | None = None,
                 tool_choice=None,
                 temperature: float | None = None,
                 max_tokens: int | None = None,
                 top_p: float | None = None,
                 extras: dict | None = None,
                 timeout_s: int | None = None) -> dict:
    """:func:`_complete_raw_once`, waiting out a model outage (see
    :func:`_waiting`)."""
    return _waiting(role, lambda: _complete_raw_once(
        role, messages, tools=tools, tool_choice=tool_choice,
        temperature=temperature, max_tokens=max_tokens, top_p=top_p,
        extras=extras, timeout_s=timeout_s))


def _output_cap(payload: bytes) -> int | None:
    """``max_tokens`` for a native request that did not set one: the
    ``max_output_tokens`` setting, cut so prompt + reply fit the context
    window (vLLM refuses a request that cannot fit). None when sending it is
    turned off (``AIFORGE_LLM_SEND_MAX_TOKENS=0``).

    Without it the server's own default applies, and mlx_lm.server's is 512
    tokens: every longer reply (a file write, a multi-edit, a run_script)
    came back cut, often empty, and the loop went round asking again."""
    import os as _os
    if _os.environ.get("AIFORGE_LLM_SEND_MAX_TOKENS", "1").strip().lower() in (
            "0", "false", "no", "off"):
        return None
    try:
        from aiforge_core.config import runtime_settings as _rs
        cap = int(_rs.get("max_output_tokens"))
        window = int(_rs.get("context_window"))
    except Exception:  # noqa: BLE001 — no settings: leave it to the server
        return None
    # chars/4 is close for code and JSON (a 430K-char request was 107K tokens);
    # chars/3 counted that one as 143K, past a 125K window, and every reply of a
    # long chat was held to the 1024 floor. The floor is 4096: room for an edit.
    room = window - len(payload) // 4 - 512
    return max(4096, min(cap, room))


def _rejects_max_tokens(exc: Exception) -> bool:
    text = str(exc).lower()
    return "max_tokens" in text or "maximum context" in text or "context length" in text


def _complete_raw_once(role: str, messages: list[dict], *,
                       tools: list | None = None,
                       tool_choice=None,
                       temperature: float | None = None,
                       max_tokens: int | None = None,
                       top_p: float | None = None,
                       extras: dict | None = None,
                       timeout_s: int | None = None) -> dict:
    """Native tool-calling completion. Returns the RAW assistant message dict
    (``{"role","content","tool_calls"?}``) instead of extracted text, so the
    caller can dispatch native ``tool_calls`` — the reliable alternative to the
    text ACTION/ARGS_JSON protocol (which local models fumble into
    ``ARGS_JSON: {}``). Bypasses the empty-content garbage filter because a
    tool-call reply legitimately has empty ``content``. Primary endpoint only —
    no cloud escalation (native FC is a local-model concern). Raises on
    transport failure or a malformed response so the caller falls back to text."""
    if timeout_s is None:
        timeout_s = _int_env("AIFORGE_LLM_TIMEOUT_S", 900)
    ex = dict(extras or {})
    if tools is not None:
        ex["tools"] = tools
    if tool_choice is not None:
        ex["tool_choice"] = tool_choice
    ep: Endpoint = resolve(role)
    messages = _with_language(role, messages)
    payload = _build_body(ep, messages, temperature, max_tokens, top_p, ex)
    default_cap = None
    if max_tokens is None:
        default_cap = _output_cap(payload)
        if default_cap is not None:
            payload = _build_body(ep, messages, temperature, default_cap, top_p, ex)
    # The meter token, threaded exactly as `_try_post` does it. Without it the
    # tokens land machine-wide but on NO turn — and this is the DEFAULT chat
    # path (AIFORGE_CHAT_TOOL_PROTOCOL=native), so "how much did this message
    # write" read 0 for almost every real message while the session total
    # climbed. A per-turn number that is always zero is worse than none.
    _meter_tok: list = [None]
    # Timed like complete(): this is the DEFAULT chat path, and the Perf page
    # recorded no LLM time at all for it.
    import time as _time
    _t0 = _time.perf_counter()
    try:
        try:
            body = _native_post(ep, messages, temperature, default_cap or max_tokens,
                                top_p, ex, payload, timeout_s, role, _meter_tok)
        except _LLMCancelled:
            raise
        except Exception as exc_cap:  # noqa: BLE001
            if default_cap is None or not _rejects_max_tokens(exc_cap):
                raise
            # the server refused the cap we added: as before, without it
            _log.info("server refused max_tokens=%s for %s — sending without it",
                      default_cap, ep.model)
            payload = _build_body(ep, messages, temperature, None, top_p, ex)
            body = _native_post(ep, messages, temperature, None, top_p, ex,
                                payload, timeout_s, role, _meter_tok)
    except _LLMCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        # THE DEFAULT CHAT PATH. AIFORGE_CHAT_TOOL_PROTOCOL defaults to
        # "native", so simple chat comes through HERE, not through complete().
        # A fallback chain that only existed on the other path was a fallback
        # the user could never actually reach: "chat picks one model and if it
        # fails it should go to the others" is exactly this function.
        from aiforge_core.llm import model_outage as _mo
        if _mo.stall_budget_spent(exc):
            raise       # the turn's stall budget is spent: no other model either
        body = _native_model_chain(role, ep, payload, timeout_s,
                                   meter=_meter_tok)
        if body is None:
            _perf_record("LLM", role, _t0)
            raise exc
    _perf_record("LLM", role, _t0)
    _record_usage(role, body, _meter_tok[0], messages)
    try:
        choice = body["choices"][0]
        msg = choice["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"native completion: no message in response ({exc})") from exc
    out = dict(msg) if isinstance(msg, dict) else {"role": "assistant", "content": str(msg)}
    # Carried for the reader, never sent back: "length" with no content means
    # the model ran out of tokens while still reasoning (see _text._extract_text).
    out["_finish_reason"] = choice.get("finish_reason") if isinstance(choice, dict) else None
    # ...and the token counts, so a reader can tell a full window from an
    # output cap when a reply stops at "length".
    out["_usage"] = body.get("usage") if isinstance(body.get("usage"), dict) else None
    return out


_CONTENT_CAP_NOTE = (
    "[harness — not the user] Your last reply was cut off: it was a very long "
    "text with no tool call (code and analysis written out in the reply). Do not "
    "write code or long analysis in the reply. Make the change now with an edit "
    "tool call, or run the next command; if you are done, give the final answer "
    "in a few short paragraphs.")


def _native_post(ep, messages, temperature, max_tokens, top_p, ex,
                 payload, timeout_s, role, meter) -> dict:
    """POST one native completion.

    A server that 400s on a reasoning switch (``reasoning_effort``,
    ``thinking``, ``chat_template_kwargs``) is remembered, and the same
    request goes again without it — at most once per switch (the direct path
    does this in _attempt; this is the path simple chat actually uses).

    A Low/Medium thinking model whose streamed reasoning runs past its cap
    (servers such as Kimi or DeepSeek ignore ``reasoning_effort``) is asked
    again with reasoning off."""
    from aiforge_core.llm import fast_reasoning as _fr
    from aiforge_core.llm import reasoning as _reasoning
    for _ in range(len(_fr.FIELDS) + 1):
        try:
            return _post_with_retry(ep, payload, timeout_s, role=role,
                                    source="native", meter=meter)
        except _LLMCancelled:
            raise
        except ContentOverCap:
            _log.info("reply text over the cap with no tool call for %s — asking again "
                      "once with a note to act through the tools", ep.model)
            nudged = list(messages) + [{"role": "user", "content": _CONTENT_CAP_NOTE}]
            payload = _build_body(ep, nudged, temperature, max_tokens, top_p, ex)
            try:
                # The re-ask is capped too: left uncapped, one real run's
                # re-ask generated for 279 s.
                return _post_with_retry(ep, payload, timeout_s, role=role,
                                        source="native", meter=meter)
            except ContentOverCap:
                # Twice over: an empty reply, which the loop's empty-turn
                # retry handles (it never reads a cut monologue as an answer).
                _log.info("reply text over the cap again for %s — empty reply", ep.model)
                return {"object": "chat.completion", "choices": [{
                    "index": 0, "finish_reason": "length",
                    "message": {"role": "assistant", "content": ""}}]}
        except ReasoningOverCap:
            _log.info("reasoning over the Low/Medium cap for %s — asking again "
                      "with thinking off", ep.model)
            with _reasoning.forced_off():
                payload = _build_body(ep, messages, temperature, max_tokens, top_p, ex)
                return _post_with_retry(ep, payload, timeout_s, role=role,
                                        source="native", meter=meter)
        except Exception as exc0:  # noqa: BLE001
            try:
                sent = json.loads(payload)
            except Exception:  # noqa: BLE001
                sent = None
            try:
                refused = _fr.note_rejection(ep.base_url, exc0,
                                             getattr(ep, "model", ""), sent=sent)
            except Exception:  # noqa: BLE001
                refused = False
            if not refused:
                raise
            payload = _build_body(ep, messages, temperature, max_tokens, top_p, ex)
    return _post_with_retry(ep, payload, timeout_s, role=role,
                            source="native", meter=meter)


def _perf_record(family: str, name: str, t0: float) -> None:
    """One perf sample since ``t0`` (perf_counter). Never raises."""
    try:
        import time as _time

        hooks.record_perf(family, name, (_time.perf_counter() - t0) * 1000.0)
    except Exception:  # noqa: BLE001 — perf recording is optional
        pass


def _preflight_escalate(role: str, primary: Endpoint, messages: list[dict],
                        temperature, max_tokens, top_p, extras):
    """Escalate BEFORE spending a round-trip when the estimated token weight
    exceeds the local context window. The estimator uses the same
    4-chars-per-token rule as the rate limiter. Returns the (possibly new)
    endpoint and whether it changed."""
    est_tokens = _estimate_tokens(_build_body(
        primary, messages, temperature, max_tokens, top_p, extras))
    escalated = escalate(role, reason="context_overflow", est_tokens=est_tokens)
    if escalated is None:
        return primary, False
    _log.info("llm.escalated",
              extra={"aiforge": {"role": role, "from": primary.provider,
                                 "to": escalated.provider,
                                 "est_tokens": est_tokens,
                                 "reason": "context_overflow"}})
    return escalated, True


def _provider_chain(role: str, primary: Endpoint, messages: list[dict],
                    shipped: dict, post: dict):
    """The three provider attempts, in order: primary, then fallback() (a
    different provider for the same role), then escalate on quality (forces
    cloud regardless of ctx). Returns ``(text_or_None, fb, cloud)`` — the two
    endpoints are handed back for the exhausted-error message."""
    out = _try_post(primary, messages, shipped=shipped, source="primary", **post)
    if out is not None:
        return out[0], None, None
    fb = fallback(role)
    if fb is not None and fb.provider != primary.provider:
        out = _try_post(fb, messages, shipped=shipped, source="fallback", **post)
        if out is not None:
            return out[0], fb, None
    cloud = escalate(role, reason="quality")
    if cloud is not None and cloud.provider != primary.provider:
        out = _try_post(cloud, messages, shipped=shipped,
                        source="quality_escalation", **post)
        if out is not None:
            return out[0], fb, cloud
    return None, fb, cloud


def _complete_impl(role: str, messages: list[dict], *,
                   temperature: float | None = None,
                   max_tokens: int | None = None,
                   top_p: float | None = None,
                   extras: dict | None = None,
                   timeout_s: int | None = None) -> str:
    """Issue one chat-completion call for ``role`` with full retry chain.

    Order:
      1. Pre-flight cloud escalation if estimated tokens exceed local ctx
         window (router.escalate; no-op when already on cloud).
      2. POST primary (or escalated) endpoint. Success returns text.
      3. On transport error OR garbage 200-OK: try fallback() once.
      4. On fallback transport error too: try escalate(reason='quality').
      5. The other models the operator configured, one attempt each.
      6. Exhausted: raise the original transport error if there was one,
         else RuntimeError("llm.exhausted").
    """
    # Default request timeout. Self-hosted reasoning models (e.g. 122B with
    # long chain-of-thought) routinely need minutes, so a short timeout shows up
    # as intermittent "timeout" transport errors ("model didn't respond").
    # Generous default (15 min), tunable via AIFORGE_LLM_TIMEOUT_S.
    if timeout_s is None:
        timeout_s = _int_env("AIFORGE_LLM_TIMEOUT_S", 900)
    primary: Endpoint = resolve(role)
    # The role's OWN endpoint, kept before any escalation rebinds `primary`.
    chain_base = primary
    primary, escalated_for_overflow = _preflight_escalate(
        role, primary, messages, temperature, max_tokens, top_p, extras)

    post = {"temperature": temperature, "max_tokens": max_tokens,
            "top_p": top_p, "extras": extras, "timeout_s": timeout_s,
            "role": role}
    shipped: dict = {}
    text, fb, cloud = _provider_chain(role, primary, messages, shipped, post)
    if text is not None:
        return text

    # DIAGNOSE FIRST, rescue second. Run before the registry chain so a role
    # pointed at a model id the endpoint does not serve is REPORTED even when
    # another configured model then answers: otherwise every turn is quietly
    # served by a model the operator did not select, at WARNING level only,
    # forever.
    missing_now = _diagnose_missing(shipped, chain_base)
    if missing_now:
        _log_model_missing(role, chain_base, missing_now)

    # THE OTHER MODELS THE OPERATOR CONFIGURED. "I added four models; when the
    # one chat picked stops answering it should try the others" — until now the
    # registry was a selection list only, and the provider fallback chain is for
    # CLOUD escalation (empty without a cloud key), so on a single-provider
    # install a dead model was simply the end.
    #
    # Deliberately AFTER the same-provider fallback and the quality escalation,
    # and one attempt per model: this is a rescue, not a routing policy. Chained
    # off the endpoint the ROLE is configured with, not off `primary`: a
    # context_overflow escalation rebinds `primary` to the cloud, and chaining
    # from there would offer the failed local model back to itself, send local
    # model ids (with the cloud key) to the vendor, and re-send a prompt that
    # was escalated precisely because it does not fit locally.
    chain_tried = 0
    if not escalated_for_overflow:
        tried: list = []
        out = _try_model_chain(role, chain_base, messages,
                               temperature=temperature, max_tokens=max_tokens,
                               top_p=top_p, extras=extras, timeout_s=timeout_s,
                               shipped=shipped, tried=tried)
        chain_tried = len(tried)
        if out is not None:
            return out

    # Before blaming the network: is the configured model even served here? A
    # role pointed at a model id the box does not have fails with model-
    # lifecycle wording ("No models loaded"), which reads as transient, so every
    # layer retries a permanent config error — and the user is told "the model
    # didn't respond", naming neither the model nor the endpoint. One cheap GET
    # turns that into the sentence that fixes it.
    missing = _diagnose_missing(shipped, primary)
    if missing:
        out = _substitute_attempt(role, primary, missing, messages, temperature,
                                  max_tokens, top_p, extras, timeout_s)
        if out is not None:
            return out
    if missing is not None:
        raise _model_missing_error(role, primary, missing)
    raise _exhausted_error(role, primary, fb, cloud, chain_tried, shipped)
