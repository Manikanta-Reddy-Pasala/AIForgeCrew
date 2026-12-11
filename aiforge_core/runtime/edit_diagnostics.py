"""Diagnostics after an edit: fast, cached, and only the errors the edit added.

``post_edit.diagnostics`` runs a file's error checker (ruff/pyright/compile,
tsc, go vet, javac, cargo check). This module is how the chat turn calls it:

* **a time budget** — the check runs in a worker thread and the step waits at
  most ``AIFORGE_CHAT_EDIT_DIAGNOSTICS_BUDGET_S`` (3 s). A slower check keeps
  running; its result is handed to the model at the start of the next step
  (:func:`ready`), if the file still holds what was checked.
* **a cache per file content** — the same bytes are not checked twice (a
  file's "after" check is the next edit's "before"). Entries of checkers that
  read other files (tsc, go, javac, cargo, pyright) expire after a while.
* **new errors only** — the file's errors before the edit (:func:`baseline`,
  taken just before the write runs) are subtracted from the errors after it,
  place-insensitively: an error that only moved down because lines were
  added above it is not new.

Off: ``AIFORGE_CHAT_EDIT_DIAGNOSTICS=0`` (or the older
``AIFORGE_CHAT_POST_EDIT_DIAGNOSTICS=0``). Nothing here raises.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from collections import Counter, OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout

_POOL: "ThreadPoolExecutor | None" = None
_POOL_LOCK = threading.Lock()
_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 512
#: Seconds a cached result of a checker that reads OTHER files stays good.
_CROSS_FILE_TTL_S = 120.0
_SINGLE_FILE = (".py", ".pyi", ".md", ".rst")

# "m.py:12:5: F821 …" / "a.ts(3,1): error …" / "X.java:7:1: javac: …": the place.
_PLACE = re.compile(r"^.*?(?::\d+:\d+:|\(\d+,\d+\):|:\d+:)\s*")
_LINE_NO = re.compile(r"\b(?:line|ln) \d+\b|:\d+(?=\))")


def budget_s() -> float:
    try:
        return max(0.0, float(os.environ.get("AIFORGE_CHAT_EDIT_DIAGNOSTICS_BUDGET_S", "3")))
    except (TypeError, ValueError):
        return 3.0


def enabled() -> bool:
    try:
        from aiforge_core.runtime import post_edit
        return post_edit.enabled()
    except Exception:  # noqa: BLE001
        return False


def _pool() -> ThreadPoolExecutor:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="edit-diag")
        return _POOL


def digest(path: str) -> str:
    """sha1 of the file's bytes, "" when it cannot be read."""
    h = hashlib.sha1()  # noqa: S324 — a cache key, not security
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _checker_key():
    """The checker in use: a swapped one (a test's fake, a reload) never
    reads another's cache."""
    from aiforge_core.runtime import post_edit
    return id(post_edit.diagnostics)


def _single_file(path: str) -> bool:
    """A checker that reads only this file (pyright reads its imports too)."""
    if not path.lower().endswith(_SINGLE_FILE):
        return False
    if path.lower().endswith((".py", ".pyi")):
        from aiforge_core.runtime import post_edit
        return post_edit._pyright() is None
    return True


def _cache_get(path: str, sha: str):
    if not sha:
        return None, False
    key = (os.path.realpath(path), sha, _checker_key())
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is None:
            return None, False
        at, lines = hit
        if not _single_file(path) and time.monotonic() - at > _CROSS_FILE_TTL_S:
            _CACHE.pop(key, None)
            return None, False
        _CACHE.move_to_end(key)
        return lines, True


def _cache_put(path: str, sha: str, lines) -> None:
    if lines is None or not sha:
        return              # "not checked" is not a result worth keeping
    key = (os.path.realpath(path), sha, _checker_key())
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), list(lines))
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _run_checker(path: str, cwd: str, sha: str):
    from aiforge_core.runtime import post_edit
    lines = post_edit.diagnostics(path, cwd)
    # cached under the bytes it checked — only if they did not change meanwhile
    if sha and digest(path) == sha:
        _cache_put(path, sha, lines)
    return lines


def check(path: str, cwd: str, budget: "float | None" = None):
    """``(lines, None)`` when the check finished within the budget (lines may
    be None: not checked), else ``(None, future)`` — the check goes on."""
    if not enabled():
        return None, None
    sha = digest(path)                 # "" (unreadable): checked, never cached
    lines, hit = _cache_get(path, sha)
    if hit:
        return lines, None
    wait = budget_s() if budget is None else budget
    try:
        import contextvars       # the caller's context (a thread does not inherit it)
        fut = _pool().submit(contextvars.copy_context().run, _run_checker, path, cwd, sha)
    except RuntimeError:            # no thread to be had: run it here
        return _run_checker(path, cwd, sha), None
    try:
        return fut.result(timeout=wait), None
    except _FutureTimeout:
        return None, fut
    except Exception:  # noqa: BLE001 — a checker that crashed checked nothing
        return None, None


def checkable(path: str) -> bool:
    """A file type some checker knows."""
    from aiforge_core.runtime import post_edit
    return os.path.splitext(str(path))[1].lower() in post_edit._CHECKERS


def baseline(path: str, cwd: str) -> "list | None":
    """The file's errors BEFORE an edit (call it just before the write).
    None when unknown: a new file has no errors yet ([]), but a check that
    could not run, or ran past the budget, tells nothing. A check past the
    budget is abandoned here: the write would change the file under it."""
    if not enabled() or not checkable(path):
        return None
    if not os.path.exists(path):
        return []
    lines, fut = check(path, cwd)
    if fut is not None:
        fut.cancel()
        return None
    return lines


def _norm(line: str) -> str:
    """An error without its place: the same error further down is not new."""
    return _LINE_NO.sub("", _PLACE.sub("", str(line))).strip()


def new_errors(before, after) -> list:
    """The lines of ``after`` that ``before`` did not have (as a multiset:
    a second copy of an old error is new). ``before`` None = all are new."""
    if not after:
        return []
    if before is None:
        return list(after)
    old = Counter(_norm(b) for b in before)
    out = []
    for ln in after:
        k = _norm(ln)
        if old.get(k, 0) > 0:
            old[k] -= 1
        else:
            out.append(ln)
    return out


# ─────────────────── checks that ran past the budget ──────────────────────

def defer(st, shown: str, full: str, fut: Future, before) -> None:
    """Keep a check that is still running; :func:`ready` delivers it."""
    pend = st.__dict__.setdefault("diag_pending", {}) if hasattr(st, "__dict__") else {}
    pend[full] = {"shown": shown, "future": fut, "sha": digest(full), "before": before}


def ready(st) -> list:
    """``(shown, full, new_errors, all_errors)`` for each deferred check that
    has finished on a file still as it was checked. Others stay pending; a
    file edited again since is dropped (its newer edit has its own check)."""
    pend = getattr(st, "diag_pending", None) or {}
    out = []
    for full, item in list(pend.items()):
        fut = item["future"]
        if not fut.done():
            continue
        pend.pop(full, None)
        if digest(full) != item["sha"]:
            continue
        try:
            lines = fut.result()
        except Exception:  # noqa: BLE001
            continue
        if lines is None:
            continue
        out.append((item["shown"], full, new_errors(item["before"], lines), lines))
    return out


__all__ = ["baseline", "budget_s", "check", "checkable", "clear_cache", "defer", "digest",
           "enabled", "new_errors", "ready"]
