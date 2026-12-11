"""Persisted poll state — what makes a restart not re-trigger.

``<AIFORGE_CONFIG_DIR>/triggers_state.json``::

    {"jira": {"cursor": "<iso>",      # newest `updated` seen, polls overlap it
              "baseline": "<iso>",    # first sighting: older @mentions ignored
              "last_poll": <epoch>, "last_error": "", "last_result": {...},
              "bot": ["name", "id", ...]},    # resolved bot identity (cache)
     "linked": {"<ticket identifier>": "jira", ...}}

The ticket itself is the dedupe record (deterministic identifier per issue,
handled comment ids in its metadata); this file only remembers WHERE polling
left off and which tickets still need their issue updated.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from aiforge_core.config.paths import config_dir

log = logging.getLogger("aiforge.triggers.state")

_LOCK = threading.RLock()


def _path() -> Path:
    return Path(str(config_dir())) / "triggers_state.json"


def load() -> dict:
    p = _path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        # A corrupt file would otherwise be re-read (and re-fail) every pass.
        # Losing it costs one re-scan: tickets dedupe, the baseline resets.
        log.warning("triggers state unreadable (%s): %s — starting fresh", p, exc)
        try:
            p.rename(p.with_suffix(".corrupt"))
        except OSError:
            pass
        return {}


def _save(data: dict) -> None:
    from aiforge_core.config import _atomic
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    _atomic.write_text(p, json.dumps(data, indent=2, sort_keys=True))


def source(name: str) -> dict:
    with _LOCK:
        v = load().get(name)
        return dict(v) if isinstance(v, dict) else {}


def patch_source(name: str, patch: dict) -> dict:
    with _LOCK:
        data = load()
        cur = data.get(name) if isinstance(data.get(name), dict) else {}
        cur.update(patch)
        data[name] = cur
        try:
            _save(data)
        except OSError as exc:
            log.warning("triggers state write failed: %s", exc)
        return dict(cur)


def linked() -> dict:
    with _LOCK:
        v = load().get("linked")
        return dict(v) if isinstance(v, dict) else {}


def link(identifier: str, source_name: str) -> None:
    with _LOCK:
        data = load()
        lk = data.get("linked") if isinstance(data.get("linked"), dict) else {}
        if lk.get(identifier) == source_name:
            return
        lk[identifier] = source_name
        data["linked"] = lk
        try:
            _save(data)
        except OSError as exc:
            log.warning("triggers state write failed: %s", exc)


def unlink(identifier: str) -> None:
    with _LOCK:
        data = load()
        lk = data.get("linked") if isinstance(data.get("linked"), dict) else {}
        if lk.pop(identifier, None) is None:
            return
        data["linked"] = lk
        try:
            _save(data)
        except OSError as exc:
            log.warning("triggers state write failed: %s", exc)


__all__ = ["load", "source", "patch_source", "linked", "link", "unlink"]
