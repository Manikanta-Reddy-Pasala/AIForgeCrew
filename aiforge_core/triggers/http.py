"""The one door the trigger adapters use to reach a tracker.

Wraps the shared integration HTTP helper (egress policy, TLS, soft errors), so
the triggers obey the same allowlist as the chat tools. Two seams for tests —
:data:`transport` and :data:`bytes_transport` — so no test ever reaches a real
Jira / GitLab / GitHub: replace them with a fake router.

Writes (status comments, transitions) go out inside ``egress.system_write``:
the poller is unattended by definition, and these are fixed status messages
the operator enabled per source, not model-chosen writes. The host must still
be a configured, writable integration host.
"""
from __future__ import annotations

import urllib.parse
from typing import Callable

_WRITE = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _default_transport(method: str, url: str, *, headers: dict,
                       body: "dict | None" = None, context=None,
                       timeout: int = 20) -> dict:
    from aiforge_core.runtime.tools import _http_integration as _h
    return _h.http_request(method, url, headers=headers, body=body,
                           timeout=timeout, context=context,
                           capture_headers=_h.ATLASSIAN_DENIED_HEADERS)


def _default_bytes(url: str, *, headers: dict, context=None,
                   allow_host: "str | None" = None, cap: int) -> dict:
    from aiforge_core.runtime.tools import _http_integration as _h
    return _h.http_get_bytes(url, headers=headers, context=context,
                             allow_host=allow_host, cap=cap)


# Test seams: ``(method, url, *, headers, body, context, timeout) -> envelope``
transport: "Callable[..., dict]" = _default_transport
# ``(url, *, headers, context, allow_host, cap) -> {ok, bytes}``
bytes_transport: "Callable[..., dict]" = _default_bytes


def request(method: str, base: str, path: str, *, headers: dict,
            params: "dict | None" = None, body: "dict | None" = None,
            context=None) -> dict:
    url = base.rstrip("/") + path
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(
            params, doseq=True)
    if method.upper() in _WRITE:
        from aiforge_core.net import egress
        with egress.system_write("assign-to-agent triggers"):
            return transport(method.upper(), url, headers=headers, body=body,
                             context=context)
    return transport(method.upper(), url, headers=headers, body=body,
                     context=context)


def get_bytes(url: str, *, headers: dict, context=None,
              allow_host: "str | None" = None,
              cap: int = 5 * 1024 * 1024) -> dict:
    return bytes_transport(url, headers=headers, context=context,
                           allow_host=allow_host, cap=cap)


__all__ = ["transport", "bytes_transport", "request", "get_bytes"]
