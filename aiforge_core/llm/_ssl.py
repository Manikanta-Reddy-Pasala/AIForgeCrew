"""Backwards-compatible shim — TLS context logic moved to ``aiforge_core.net.ssl``.

The SSL helper used to live here and only covered the three LLM call
sites. It now applies to all of AIForge's self-hosted outbound traffic
and lives in the shared :mod:`aiforge_core.net.ssl` module, host-scoped
so the verify opt-out can only relax internal hosts. This module
re-exports ``context_for`` so existing imports (``from .._ssl import
context_for``) keep working.

Every model-side caller imports from HERE, so these wrappers tag the call with
the ``llm`` scope: the operator's "Don't verify TLS" for model endpoints
(``net.tls``) then applies to chat, streaming, probes, /v1/models, embeddings
and rerank alike — including a base URL that is being tested before it is
saved, which no host lookup could know about.
"""
from __future__ import annotations

from aiforge_core.net import ssl as _nssl
from aiforge_core.net.ssl import (
    ca_bundle,
    _verify_enabled,
    auto_relax_internal,
)

SCOPE = "llm"


def context_for(url):
    return _nssl.context_for(url, SCOPE)


def insecure_context(url=None):
    return _nssl.insecure_context(url, SCOPE)


def verify_off(url=None) -> bool:
    """Has the operator switched verification off for model endpoints?"""
    try:
        from aiforge_core.net import tls
        return tls.off_for_url(url, SCOPE)
    except Exception:  # noqa: BLE001
        return False


__all__ = [
    "context_for", "insecure_context", "auto_relax_internal",
    "ca_bundle", "_verify_enabled", "verify_off",
]
