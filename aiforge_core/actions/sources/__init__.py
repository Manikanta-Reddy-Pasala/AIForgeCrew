"""Actions sources — one module per system the inbox reads.

How to add a source (Confluence, Email, …)::

    # aiforge_core/actions/sources/confluence.py
    from aiforge_core.actions.sources import Source, register

    @register
    class ConfluenceSource(Source):
        name = "confluence"
        default_settings = {"enabled": True, "spaces": []}

        def configured(self) -> bool: ...          # credentials present?
        def identity(self) -> dict: ...            # {ok, ids, names, emails, display}
        def scan(self, since, cursor): ...         # -> (items, new_cursor)

then add the module name to :data:`BUILTIN` below (so it is imported when the
registry is first read). Nothing else in the core changes: settings pick up
``default_settings``, the scanner, status and API pick up the name.

Contract (the scanner relies on it):

* ``configured()`` is cheap and never raises; a source that is not configured
  is never scanned.
* ``identity()`` returns ``{"ok": True, "ids": [...], "names": [...],
  "emails": [...], "display": "..."}`` — the scanner caches it (6 h) and hands
  it back as ``self.me``; feed it to :func:`aiforge_core.actions.unanswered.needs_reply`.
* ``scan(since, cursor)``: ``since`` is epoch seconds already moved back by the
  overlap window (or ``now - lookback_days`` on the first scan); ``cursor`` is
  whatever this source returned last time (JSON-able, ``None`` at first).
  Return ``(items, new_cursor)``. Raise on a real failure — the scanner records
  the error and keeps the old cursor, other sources still run. Re-emitting an
  item already stored is fine and expected (the overlap window does it): the
  store keeps the user's state.
* ``self.cfg`` = this source's settings (``default_settings`` merged with the
  saved ones), ``self.common`` = the global settings (``only_involving_me``,
  ``lookback_days``, ``skip_bots`` …). Both are set before ``scan``.
"""
from __future__ import annotations

import importlib
import logging
import threading

log = logging.getLogger("aiforge.actions")

# Source modules shipped with AIForge, imported on first registry read.
BUILTIN = ("jira", "confluence", "email")

_REGISTRY: dict[str, type] = {}
_LOADED = False
_LOAD_LOCK = threading.Lock()


class Source:
    name = ""
    label = ""
    default_settings: dict = {"enabled": True}

    def __init__(self, cfg: "dict | None" = None, common: "dict | None" = None):
        self.cfg = dict(cfg or {})
        self.common = dict(common or {})
        self.me: dict = {}

    def configured(self) -> bool:
        raise NotImplementedError

    def identity(self) -> dict:
        raise NotImplementedError

    def scan(self, since: float, cursor) -> "tuple[list, object]":
        raise NotImplementedError

    # Shown in the status card ("AF, OPS", "3 spaces", "IMAP · INBOX").
    def scope(self) -> str:
        return ""


def register(cls: type) -> type:
    """Class decorator: make ``cls`` (a :class:`Source`) scannable."""
    if not getattr(cls, "name", ""):
        raise ValueError("an Actions source needs a name")
    _REGISTRY[cls.name] = cls
    return cls


def unregister(name: str) -> None:
    """Drop a source (tests register fakes and clean up with this)."""
    _REGISTRY.pop(name, None)


def _load_builtin() -> None:
    global _LOADED
    if _LOADED:
        return
    with _LOAD_LOCK:
        if _LOADED:
            return
        for mod in BUILTIN:
            try:
                importlib.import_module(f"aiforge_core.actions.sources.{mod}")
            except Exception as exc:  # noqa: BLE001 — one bad source must not hide the rest
                log.warning("actions source %s failed to load: %s", mod, exc)
        _LOADED = True


class _Registry:
    """Read-only view; reading it loads the built-in sources once."""

    def items(self):
        _load_builtin()
        return list(_REGISTRY.items())

    def names(self) -> list[str]:
        _load_builtin()
        return list(_REGISTRY)

    def get(self, name: str) -> "type | None":
        _load_builtin()
        return _REGISTRY.get(name)

    def __contains__(self, name) -> bool:
        _load_builtin()
        return name in _REGISTRY


registry = _Registry()


def create(name: str) -> Source:
    """A fresh source instance with its current settings applied."""
    from aiforge_core.actions import settings
    cls = registry.get(name)
    if cls is None:
        raise KeyError(f"unknown actions source {name!r}")
    s = settings.get()
    common = {k: v for k, v in s.items() if k != "sources"}
    return cls(s["sources"].get(name) or {"enabled": True}, common)


__all__ = ["Source", "register", "unregister", "registry", "create", "BUILTIN"]
