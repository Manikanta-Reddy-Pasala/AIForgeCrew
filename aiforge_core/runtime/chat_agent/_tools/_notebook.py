"""Jupyter notebook tools for the chat agent: notebook_read / notebook_edit /
notebook_run (the work is in ``runtime/tools/notebook.py``).

Paths resolve like file_read/file_write (relative to the chat's folder, never
outside an AIFORGE_WORKSPACE_DIR jail). ``notebook_edit`` and ``notebook_run``
write the file, so they are in ``tools/mutating.FILE_WRITE_TOOLS`` (review
gate, scope allowlist, edit bookkeeping); ``notebook_run`` also runs code and
is approval-gated like ``execute_ipython_cell``.
"""
from __future__ import annotations

import json

from ._shared import _chat_run_id, _coerce_int


def _path(args: dict, cwd: str):
    from .._shell import _resolve
    raw = args.get("path") or args.get("file_path") or args.get("notebook") or ""
    if not raw:
        return None, {"ok": False, "error": "missing 'path' (the .ipynb file)"}
    p = _resolve(cwd, str(raw))
    if p.suffix.lower() != ".ipynb":
        return None, {"ok": False, "error": f"{raw} is not a .ipynb notebook",
                      "hint": "use file_read / file_patch for other files"}
    return p, None


def _ops(args: dict) -> list:
    """``ops`` list, or one op given inline (index/cell_id/source at top level)."""
    ops = args.get("ops") if args.get("ops") is not None else args.get("edits")
    if isinstance(ops, str):
        try:
            ops = json.loads(ops)
        except ValueError:
            ops = None
    if isinstance(ops, dict):
        ops = [ops]
    if isinstance(ops, list):
        return ops
    inline = {k: v for k, v in args.items()
              if k not in ("path", "file_path", "notebook", "create")}
    return [inline] if inline else []


def _t_notebook_read(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import notebook
    p, err = _path(args, cwd)
    if err:
        return err
    if not p.is_file():
        from ._missing import hint
        return {"ok": False, "error": f"no such file: {args.get('path')}",
                **hint(str(args.get("path")), cwd)}
    outputs = args.get("outputs")
    return notebook.read_notebook(
        str(p), cells=args.get("cells", args.get("cell")),
        outputs=True if outputs is None else str(outputs).lower() not in ("0", "false", "no"))


def _t_notebook_edit(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import notebook
    p, err = _path(args, cwd)
    if err:
        return err
    create = bool(args.get("create")) or not p.exists()
    out = notebook.edit_notebook(str(p), _ops(args), create=create)
    if out.get("ok") and out.get("changed", True):
        out["path"] = str(p)
    return out


def _t_notebook_run(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import notebook
    p, err = _path(args, cwd)
    if err:
        return err
    if not p.is_file():
        return {"ok": False, "error": f"no such file: {args.get('path')}"}
    timeout = _coerce_int(args.get("timeout")) or 60
    stop = args.get("stop_on_error")
    return notebook.run_notebook(
        str(p), cells=args.get("cells", args.get("cell")), timeout=timeout,
        run_id=_chat_run_id(cwd),
        stop_on_error=True if stop is None else str(stop).lower() not in ("0", "false", "no"))


#: file_read / file_write / file_patch on a notebook: what to use instead.
IPYNB_HINT = ("this is a Jupyter notebook (JSON). Use notebook_read to see its "
              "cells (index, id, type, source, outputs) and notebook_edit to "
              "change them (replace / insert / delete a cell, set_type, "
              "clear_outputs) — it keeps the JSON valid and the other cells "
              "byte-for-byte. notebook_run runs cells and saves the outputs. "
              "If those tools are not in your list, call tool_help "
              '{"name": "notebook"}.')


def is_notebook(path) -> bool:
    return str(path or "").lower().endswith(".ipynb")


def text_write_refusal(path, text: str, args: dict) -> "dict | None":
    """A text write (file_write / file_patch) that would leave ``path`` an
    invalid notebook is refused with the notebook tools named; None lets it
    through (``force: true`` always does)."""
    if not is_notebook(path) or args.get("force"):
        return None
    from aiforge_core.runtime.tools import notebook
    try:
        nb = json.loads(text)
    except ValueError as exc:
        bad = f"not valid JSON ({exc})"
    else:
        bad = notebook.validate(nb) if isinstance(nb, dict) else "not a JSON object"
    if not bad:
        return None
    return {"ok": False, "error": "notebook_invalid", "detail": bad,
            "hint": IPYNB_HINT + " (force:true writes the text anyway)"}


def read_view(path: str) -> "dict | None":
    """file_read of a notebook: its cells, the way notebook_read shows them
    (None when it does not load as one — the raw text is shown then)."""
    from aiforge_core.runtime.tools import notebook
    out = notebook.read_notebook(path)
    if not out.get("ok"):
        return None
    out["note"] = ("shown as cells, not raw JSON. " + IPYNB_HINT
                   + ' file_read with "full": true returns the raw JSON.')
    return out


__all__ = ["IPYNB_HINT", "is_notebook", "read_view", "text_write_refusal",
           "_t_notebook_edit", "_t_notebook_read", "_t_notebook_run"]
