"""The find and grep tools: ripgrep when it is installed, a Python walk otherwise."""
from __future__ import annotations

import os
import subprocess

from .._shell import _workspace_root
from ._grep_walk import _SKIP_DIRS, _grep_file, _python_grep  # noqa: F401  (re-exported)


def _matches_in(root: str, names, base: str, needle: str,
                suffix: str = "") -> list[str]:
    return [os.path.relpath(os.path.join(root, n), base) + suffix
            for n in names if not needle or needle in n.lower()]


def _t_find(args: dict, cwd: str) -> dict:
    """Fuzzy-locate files/dirs by partial name — so a vague/wrong folder
    name still resolves. args: name (substring, case-insensitive),
    kind ('dir'|'file'|'any'), limit."""
    base = str(_workspace_root() or cwd)
    needle = (args.get("name") or args.get("query") or "").lower()
    kind = (args.get("kind") or "any").lower()
    limit = int(args.get("limit", 60))
    hits: list[str] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        if kind in ("dir", "any"):
            hits += _matches_in(root, dirs, base, needle, "/")
        if kind in ("file", "any"):
            hits += _matches_in(root, files, base, needle)
        if len(hits) >= limit:
            break
    return {"ok": True, "base": base, "matches": hits[:limit],
            "truncated": len(hits) > limit}


def _grep_target(base: str, want) -> tuple[str, str]:
    """``(dir_to_search, note)`` — tolerant of a wrong ``path``: fall back to
    the whole project and SAY so rather than returning nothing."""
    if not want:
        return base, ""
    cand = want if os.path.isabs(want) else os.path.join(base, want)
    if os.path.exists(cand):
        return cand, ""
    return base, f"path {want!r} not found — searched the whole project instead"


def _ripgrep(pattern: str, target: str, glob, limit: int) -> list[str] | None:
    """ripgrep's hits, or None when rg is absent or failed (caller falls back)."""
    import shutil as _sh
    rg = _sh.which("rg")
    if not rg:
        return None
    cmd = [rg, "-n", "-i", "--no-heading", "-m", str(limit)]
    for d in _SKIP_DIRS:
        cmd += ["-g", f"!{d}"]
    if glob:
        cmd += ["-g", glob]
    # -e and -- : a pattern or path that starts with "-" stays a pattern or a
    # path. Without them `--pre=CMD` as the pattern made rg run CMD on every
    # file it searched.
    cmd += ["-e", pattern, "--", target]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return (p.stdout or "").splitlines()[:limit]
    except Exception:  # noqa: BLE001
        return None


#: Seconds the Python fallback may search. It runs the model's regex, and a
#: pattern such as ``(a+)+$`` can backtrack for hours, so it runs in a child
#: process that is killed at the limit (the server thread is never stuck).
_FALLBACK_TIMEOUT_S = 60


def _python_grep_bounded(pattern: str, target: str, base: str, glob,
                         limit: int) -> tuple[list[str], bool, str]:
    """:func:`_python_grep` in a child Python, killed after
    :data:`_FALLBACK_TIMEOUT_S` seconds."""
    import json
    import sys
    here = os.path.dirname(os.path.abspath(__file__))
    code = ("import importlib.util, json, sys\n"
            "spec = importlib.util.spec_from_file_location('w', sys.argv[1])\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "print(json.dumps(mod._python_grep(*json.loads(sys.stdin.read()))))\n")
    try:
        p = subprocess.run(
            [sys.executable, "-I", "-c", code, os.path.join(here, "_grep_walk.py")],
            input=json.dumps([pattern, target, base, glob, limit]),
            capture_output=True, text=True, timeout=_FALLBACK_TIMEOUT_S)
        matches, truncated, error = json.loads(p.stdout)
        return matches, truncated, error
    except subprocess.TimeoutExpired:
        return [], False, (f"the search took over {_FALLBACK_TIMEOUT_S}s (a regex that "
                           "backtracks, or a huge tree): use a simpler pattern or a "
                           "narrower path")
    except (OSError, ValueError, TypeError) as exc:
        return [], False, f"search failed: {exc}"


def _t_grep(args: dict, cwd: str) -> dict:
    """Recursive content search (ripgrep if present, else Python). Tolerant
    of a wrong ``path``: falls back to the working dir + says so. args:
    pattern (required), path (optional), glob (optional file filter)."""
    pattern = args.get("pattern") or args.get("query") or ""
    if not pattern:
        return {"ok": False, "error": "missing 'pattern'"}
    base = str(_workspace_root() or cwd)
    target, note = _grep_target(base, args.get("path"))
    limit = int(args.get("limit", 80))
    glob = args.get("glob")
    lines = _ripgrep(pattern, target, glob, limit)
    if lines is not None:
        return {"ok": True, "matches": lines, "note": note,
                "truncated": len(lines) >= limit}
    matches, truncated, error = _python_grep_bounded(pattern, target, base, glob, limit)
    if error:
        return {"ok": False, "error": error}
    return {"ok": True, "matches": matches, "note": note,
            "truncated": truncated}
