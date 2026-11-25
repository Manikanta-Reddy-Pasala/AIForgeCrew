"""The grep tool's search without ripgrep: a Python walk with a regex.

No package imports, so a child Python can load this file on its own: the
tool runs it there with a time limit (``_grep._python_grep_bounded``),
because the model's regex can backtrack for hours.
"""
from __future__ import annotations

import os

_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "dist", "build",
              "__pycache__", ".next", "target", ".gradle", ".idea"}


def _grep_file(fp: str, rx, base: str, out: list[str], limit: int) -> bool:
    """Append this file's hits; True when the overall limit is reached."""
    try:
        with open(fp, encoding="utf-8", errors="ignore") as fh:
            for i, ln in enumerate(fh, 1):
                if rx.search(ln):
                    out.append(f"{os.path.relpath(fp, base)}:{i}:{ln.rstrip()[:200]}")
                    if len(out) >= limit:
                        return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _python_grep(pattern: str, target: str, base: str, glob,
                 limit: int) -> tuple[list[str], bool, str]:
    """``(matches, truncated, error)`` — the dependency-free fallback."""
    import fnmatch as _fn
    import re as _re2
    try:
        rx = _re2.compile(pattern, _re2.IGNORECASE)
    except _re2.error as e:
        return [], False, f"bad regex: {e}"
    out: list[str] = []
    for root, dirs, files in os.walk(target):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for f in files:
            if os.path.islink(os.path.join(root, f)):
                continue        # like rg: a symlink may point anywhere
            # fnmatch handles *.py, test_*, *_spec.ts etc. (the old
            # endswith(glob.lstrip("*")) only matched suffix globs).
            if glob and not _fn.fnmatch(f, glob):
                continue
            if _grep_file(os.path.join(root, f), rx, base, out, limit):
                return out, True, ""
    return out, False, ""
