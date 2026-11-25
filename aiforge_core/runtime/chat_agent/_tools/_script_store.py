"""Helpers the model wrote and kept: a library that grows with use.

In a run_script the model can define a function and call ``keep("name")``.
When the script succeeds, that function's source is taken from the script,
checked, and saved as ``<config>/script-lib/<name>.py``. Every later script
gets it as ``lib.<name>``, and the loop lists the kept helpers with their
first docstring line, so the next turn reuses a lookup instead of writing it
again.

A helper is kept only when:
* the script that defined it ran without an error (it worked once);
* it has a docstring (the line the model will see);
* it passes the same checks as a script (``check_script``);
* it stands alone: every name it reads is its own, a parameter, a builtin,
  a provided module, ``t``/``text``/``lib``/``open`` or another helper (no
  value borrowed from the rest of the script).
Saved files are checked again when loaded; one that fails is skipped.
"""
from __future__ import annotations

import ast
import builtins
import contextlib
import os
import re
import time

#: Most kept helpers; the least recently written go first when over.
MAX_HELPERS = 200
_NAME = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
#: Names a script provides besides builtins and the helper library itself.
_PROVIDED = {"t", "text", "lib", "open", "keep", "re", "json", "collections",
             "itertools", "math", "os", "print"}


def helpers_dir() -> str:
    from aiforge_core.config.paths import config_dir
    return os.path.join(str(config_dir()), "script-lib")


def _builtin_lib_names() -> set[str]:
    """Public names of the shipped script_lib.py (a kept helper may not
    shadow them)."""
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(here, "script_lib.py"), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
    except (OSError, SyntaxError):
        return set()
    return {n.name for n in tree.body if isinstance(n, ast.FunctionDef)
            and not n.name.startswith("_")}


def _own_names(fn: ast.FunctionDef) -> set[str]:
    own = set()
    for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]:
        own.add(a.arg)
    for a in (fn.args.vararg, fn.args.kwarg):
        if a is not None:
            own.add(a.arg)
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            own.add(node.id)
        elif isinstance(node, ast.arg):
            own.add(node.arg)
        elif ((isinstance(node, ast.FunctionDef) and node is not fn)
              or (isinstance(node, ast.ExceptHandler) and node.name)):
            own.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            own.update((a.asname or a.name).split(".")[0] for a in node.names)
    return own


def borrowed_names(fn: ast.FunctionDef, known: set[str]) -> list[str]:
    """Names the function reads that it does not define and the script
    environment does not provide."""
    allowed = _own_names(fn) | known | _PROVIDED | set(dir(builtins))
    out = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) \
                and node.id not in allowed and node.id not in out:
            out.append(node.id)
    return out


def load() -> list[dict]:
    """Kept helpers that still pass the checks: ``{name, source, doc, sig}``."""
    from ._script import check_script
    d = helpers_dir()
    try:
        files = sorted(f for f in os.listdir(d) if f.endswith(".py"))
    except OSError:
        return []
    out = []
    for f in files:
        name = f[:-3]
        try:
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                src = fh.read()
            tree = ast.parse(src)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        fns = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
        if not _NAME.match(name) or len(fns) != 1 or fns[0].name != name \
                or len(tree.body) != 1 or check_script(src):
            continue
        out.append({"name": name, "source": src, "doc": _first_line(fns[0]),
                    "sig": _signature(fns[0])})
    return out


def _first_line(fn: ast.FunctionDef) -> str:
    return ((ast.get_docstring(fn) or "").strip().splitlines() or [""])[0][:160]


def _signature(fn: ast.FunctionDef) -> str:
    try:
        return f"{fn.name}({ast.unparse(fn.args)})"
    except Exception:  # noqa: BLE001
        return f"{fn.name}(...)"


def keep(code: str, names: list[str]) -> tuple[list[str], list[str]]:
    """Save the functions ``names`` defined in ``code``. Returns
    ``(kept, refusals)``."""
    from ._script import check_script
    kept, refused = [], []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return [], ["the script does not parse"]
    defs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    builtin_lib = _builtin_lib_names()
    known = builtin_lib | {h["name"] for h in load()} | set(defs)
    for name in dict.fromkeys(str(n) for n in names):
        fn = defs.get(name)
        if not _NAME.match(name):
            refused.append(f"{name}: a helper name is 3-41 lowercase letters, digits, _")
        elif name in builtin_lib:
            refused.append(f"{name}: lib.{name} already exists")
        elif fn is None:
            refused.append(f"{name}: no top-level function of that name in the script")
        elif not ast.get_docstring(fn):
            refused.append(f"{name}: give it a docstring (its first line is what you "
                           "will see later)")
        else:
            src = ast.get_source_segment(code, fn) or ""
            why = check_script(src)
            borrowed = borrowed_names(fn, known)
            if why:
                refused.append(f"{name}: {why}")
            elif borrowed:
                refused.append(f"{name}: uses {', '.join(borrowed)} from the script; "
                               "pass them as parameters")
            else:
                _write(name, src)
                kept.append(name)
    return kept, refused


def _write(name: str, src: str) -> None:
    d = helpers_dir()
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f".{name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(src.rstrip() + "\n")
    os.replace(tmp, os.path.join(d, name + ".py"))
    _prune(d)


def _prune(d: str) -> None:
    files = [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".py")]
    if len(files) <= MAX_HELPERS:
        return
    files.sort(key=lambda p: os.path.getmtime(p))
    for p in files[:len(files) - MAX_HELPERS]:
        with contextlib.suppress(OSError):
            os.remove(p)


def brief(limit: int = 25) -> str:
    """The kept helpers for the system note, newest first, one line each."""
    helpers = load()
    if not helpers:
        return ""
    d = helpers_dir()

    def mtime(h):
        try:
            return os.path.getmtime(os.path.join(d, h["name"] + ".py"))
        except OSError:
            return time.time()
    helpers.sort(key=mtime, reverse=True)
    lines = [f"- lib.{h['sig']}: {h['doc']}" for h in helpers[:limit]]
    more = len(helpers) - limit
    if more > 0:
        lines.append(f"- ... and {more} more")
    return "Helpers kept from earlier scripts:\n" + "\n".join(lines)
