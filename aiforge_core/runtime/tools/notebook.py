"""Jupyter notebooks (.ipynb): read, edit and run cells without mangling JSON.

A notebook is JSON. Edited as text (file_read + file_patch), a model has to
escape every quote and newline of a cell's source by hand, and one slip leaves
a file Jupyter cannot open. These functions work on cells instead:

* :func:`read_notebook` — each cell's index, id, type, source and a short
  form of its outputs.
* :func:`edit_notebook` — replace / insert / delete a cell (by index or id),
  change its type, clear outputs. All other cells, the notebook metadata and
  the file's own JSON layout (indent, key order, ASCII escapes, trailing
  newline, CRLF) are kept, so an untouched cell's bytes do not change.
* :func:`run_notebook` — run code cells in the persistent IPython kernel
  (``ipython_kernel``) and write their outputs back.

``nbformat`` validates the result when it is installed; otherwise a light
structural check runs. Every function returns a dict and never raises.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import uuid
from collections import OrderedDict
from typing import Any

#: Characters of one cell's source shown by a read (whole by default).
_SRC_CAP = 6000
#: Characters of one cell's outputs shown by a read.
_OUT_CAP = 1500
_CELL_TYPES = ("code", "markdown", "raw")


# ─────────────────────────── load / dump ───────────────────────────────────

class _Layout:
    """How the file was written, so a dump writes it the same way."""

    def __init__(self, indent, ensure_ascii: bool, newline_end: bool,
                 crlf: bool, sort_keys: bool, compact: bool = False):
        self.indent = indent
        self.compact = compact
        self.ensure_ascii = ensure_ascii
        self.newline_end = newline_end
        self.crlf = crlf
        self.sort_keys = sort_keys
        self.exact = True          # a dump of the unchanged notebook == the file
        self.bom = False


def _dumps(nb, layout: _Layout) -> str:
    text = json.dumps(nb, indent=layout.indent, ensure_ascii=layout.ensure_ascii,
                      sort_keys=layout.sort_keys,
                      separators=(",", ":") if layout.compact else
                      ((",", ": ") if layout.indent is not None else (", ", ": ")))
    if layout.newline_end:
        text += "\n"
    if layout.crlf:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    if layout.bom:
        text = "﻿" + text
    return text


def _guess_indent(text: str):
    m = re.search(r"\n( +)\"", text)
    if m:
        return len(m.group(1))
    if "\n\t\"" in text:
        return "\t"
    return None if "\n" not in text.strip() else 1


def load(path: str) -> "tuple[dict | None, _Layout | None, str]":
    """``(notebook, layout, error)``; the notebook keeps key order."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        return None, None, f"cannot read {path}: {exc}"
    try:
        text = raw.decode("utf-8-sig") if raw.startswith(b"\xef\xbb\xbf") else raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, None, f"{path} is not UTF-8 text"
    if not text.strip():
        return None, None, f"{path} is empty — not a notebook"
    try:
        nb = json.loads(text, object_pairs_hook=OrderedDict)
    except ValueError as exc:
        return None, None, f"{path} is not valid JSON: {exc}"
    if not isinstance(nb, dict) or not isinstance(nb.get("cells"), list):
        return None, None, f"{path} has no 'cells' list — not a notebook"
    from aiforge_core.runtime import line_endings
    crlf = line_endings.style_of(path) == line_endings.CRLF
    plain = text.replace("\r\n", "\n")
    newline_end = plain.endswith("\n")
    indent = _guess_indent(plain)
    layout = None
    # Try the likely layouts; the first that reproduces the file exactly wins.
    for compact in ((False, True) if indent is None else (False,)):
        for ensure_ascii in (False, True):
            for sort_keys in (True, False):     # Jupyter writes sorted keys
                cand = _Layout(indent, ensure_ascii, newline_end, crlf, sort_keys, compact)
                if _dumps(nb, cand) == text:
                    layout = cand
                    break
            if layout:
                break
        if layout:
            break
    if layout is None:
        # An unusual writer: keep its indent and endings; cells may reflow.
        layout = _Layout(indent if indent is not None else 1,
                         "\\u" in plain and not re.search(r"[^\x00-\x7f]", plain),
                         newline_end, crlf, False)
        layout.exact = False
    layout.bom = raw.startswith(b"\xef\xbb\xbf")
    return nb, layout, ""


def _source_text(src) -> str:
    if isinstance(src, list):
        return "".join(str(s) for s in src)
    return str(src or "")


def _as_lines(text: str) -> list:
    """nbformat's on-disk form: each line keeps its newline, the last none."""
    if not text:
        return []
    parts = text.split("\n")
    out = [p + "\n" for p in parts[:-1]]
    if parts[-1]:
        out.append(parts[-1])
    return out


def _source_like(cell_src, text: str):
    """``text`` in the same form (list of lines or one string) the cell used."""
    return text if isinstance(cell_src, str) else _as_lines(text)


def _uses_lists(nb) -> bool:
    for c in nb.get("cells") or []:
        if isinstance(c, dict) and isinstance(c.get("source"), str) and c.get("source"):
            return False
    return True


def _wants_ids(nb) -> bool:
    """nbformat 4.5+ requires a cell id."""
    try:
        major, minor = int(nb.get("nbformat") or 4), int(nb.get("nbformat_minor") or 0)
    except (TypeError, ValueError):
        return False
    return (major, minor) >= (4, 5) or any(
        isinstance(c, dict) and "id" in c for c in nb.get("cells") or [])


def _new_id(nb) -> str:
    taken = {c.get("id") for c in nb.get("cells") or [] if isinstance(c, dict)}
    while True:
        cid = uuid.uuid4().hex[:8]
        if cid not in taken:
            return cid


# ─────────────────────────── validation ────────────────────────────────────

def validate(nb) -> str:
    """"" when ``nb`` is a valid notebook, else why not. nbformat when
    installed; else the structural checks Jupyter itself would trip on."""
    try:
        import nbformat  # type: ignore
    except ImportError:
        nbformat = None
    if nbformat is not None:
        try:
            node = nbformat.from_dict(json.loads(json.dumps(nb)))
            nbformat.validate(node)
            return ""
        except Exception as exc:  # noqa: BLE001 — any validation error
            return f"nbformat: {str(exc).splitlines()[0][:300]}"
    if not isinstance(nb, dict):
        return "notebook is not an object"
    if not isinstance(nb.get("nbformat"), int):
        return "missing integer 'nbformat'"
    if not isinstance(nb.get("metadata", {}), dict):
        return "'metadata' must be an object"
    cells = nb.get("cells")
    if not isinstance(cells, list):
        return "'cells' must be a list"
    ids = set()
    for i, c in enumerate(cells):
        if not isinstance(c, dict):
            return f"cell {i} is not an object"
        ct = c.get("cell_type")
        if ct not in _CELL_TYPES:
            return f"cell {i}: cell_type must be one of {_CELL_TYPES}"
        src = c.get("source")
        if not (isinstance(src, str) or (isinstance(src, list)
                                         and all(isinstance(s, str) for s in src))):
            return f"cell {i}: source must be a string or a list of strings"
        if not isinstance(c.get("metadata", {}), dict):
            return f"cell {i}: metadata must be an object"
        if ct == "code":
            if not isinstance(c.get("outputs"), list):
                return f"cell {i}: a code cell needs an 'outputs' list"
            ec = c.get("execution_count")
            if ec is not None and not isinstance(ec, int):
                return f"cell {i}: execution_count must be an integer or null"
        elif "outputs" in c or "execution_count" in c:
            return f"cell {i}: a {ct} cell has no outputs/execution_count"
        if "id" in c:
            cid = c["id"]
            if not isinstance(cid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", cid):
                return f"cell {i}: bad id {cid!r}"
            if cid in ids:
                return f"cell {i}: duplicate id {cid!r}"
            ids.add(cid)
    return ""


# ─────────────────────────── read ──────────────────────────────────────────

def _output_text(out: dict) -> str:
    ot = out.get("output_type")
    if ot == "stream":
        return f"[{out.get('name', 'stdout')}] " + _source_text(out.get("text"))
    if ot == "error":
        tb = "\n".join(out.get("traceback") or [])
        tb = re.sub(r"\x1b\[[0-9;]*m", "", tb)
        return f"[error] {out.get('ename')}: {out.get('evalue')}\n{tb}".rstrip()
    if ot in ("execute_result", "display_data"):
        data = out.get("data") or {}
        if "text/plain" in data:
            return f"[{ot}] " + _source_text(data["text/plain"])
        kinds = ", ".join(sorted(data))
        return f"[{ot}] ({kinds})"
    return f"[{ot}]"


def _clip(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return text[:cap] + f"\n…[{len(text) - cap} more chars]"


def _cell_view(i: int, c: dict, *, outputs: bool, src_cap: int) -> dict:
    view: dict = {"index": i, "cell_type": c.get("cell_type")}
    if c.get("id"):
        view["id"] = c["id"]
    view["source"] = _clip(_source_text(c.get("source")), src_cap)
    if c.get("cell_type") == "code":
        view["execution_count"] = c.get("execution_count")
        outs = c.get("outputs") or []
        if outputs and outs:
            view["outputs"] = _clip("\n".join(_output_text(o) for o in outs
                                              if isinstance(o, dict)), _OUT_CAP)
        elif outs:
            view["outputs"] = f"({len(outs)} outputs hidden)"
    return view


def _parse_range(spec, n: int) -> "list[int] | None":
    """"2-4" / "1,3" / [1, 3] / 2 → indexes (0-based, as notebook_read shows)."""
    if spec in (None, "", []):
        return None
    if isinstance(spec, int):
        return [spec]
    items = spec if isinstance(spec, list) else re.split(r"[,\s]+", str(spec).strip())
    out: list[int] = []
    for it in items:
        s = str(it).strip()
        if not s:
            continue
        m = re.fullmatch(r"(-?\d+)\s*-\s*(-?\d+)", s)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            out.extend(range(a, b + 1))
        elif re.fullmatch(r"-?\d+", s):
            out.append(int(s))
    return [i if i >= 0 else n + i for i in out if -n <= i < n]


def read_notebook(path: str, cells=None, outputs: bool = True,
                  src_cap: int = _SRC_CAP) -> dict:
    nb, _layout, err = load(path)
    if nb is None:
        return {"ok": False, "error": err}
    allc = nb["cells"]
    want = _parse_range(cells, len(allc))
    idx = range(len(allc)) if want is None else want
    meta = nb.get("metadata") or {}
    kernel = (meta.get("kernelspec") or {}).get("name") or ""
    lang = (meta.get("language_info") or {}).get("name") or ""
    return {"ok": True, "path": path, "nbformat": f"{nb.get('nbformat')}.{nb.get('nbformat_minor')}",
            "kernel": kernel, "language": lang, "cell_count": len(allc),
            "cells": [_cell_view(i, allc[i], outputs=outputs, src_cap=src_cap)
                      for i in idx if isinstance(allc[i], dict)],
            "note": ("index is 0-based; notebook_edit takes index or id. "
                     "Edit cells with notebook_edit, not file_write/file_patch.")}


# ─────────────────────────── edit ──────────────────────────────────────────

def _find_cell(nb, op: dict) -> "tuple[int | None, str]":
    cells = nb["cells"]
    cid = op.get("cell_id") or op.get("id")
    if cid not in (None, ""):
        for i, c in enumerate(cells):
            if isinstance(c, dict) and c.get("id") == str(cid):
                return i, ""
        return None, f"no cell with id {cid!r}"
    idx = op.get("index", op.get("cell"))
    if idx is None or idx == "":
        return None, "give index (0-based) or cell_id"
    try:
        i = int(idx)
    except (TypeError, ValueError):
        return None, f"bad index {idx!r}"
    if i < 0:
        i += len(cells)
    if not 0 <= i < len(cells):
        return None, f"index {idx} out of range (notebook has {len(cells)} cells, 0-based)"
    return i, ""


def _new_cell(nb, cell_type: str, text: str) -> dict:
    lists = _uses_lists(nb)
    cell: dict = OrderedDict()
    cell["cell_type"] = cell_type
    if cell_type == "code":
        cell["execution_count"] = None
    if _wants_ids(nb):
        cell["id"] = _new_id(nb)
    cell["metadata"] = OrderedDict()
    if cell_type == "code":
        cell["outputs"] = []
    cell["source"] = _as_lines(text) if lists else text
    return cell


def _retype(cell: dict, new_type: str) -> None:
    if new_type == cell.get("cell_type"):
        return
    cell["cell_type"] = new_type
    if new_type == "code":
        cell.setdefault("execution_count", None)
        cell.setdefault("outputs", [])
    else:
        cell.pop("outputs", None)
        cell.pop("execution_count", None)
        if new_type != "markdown":
            cell.pop("attachments", None)


def _clear(cell: dict) -> None:
    if cell.get("cell_type") == "code":
        cell["outputs"] = []
        cell["execution_count"] = None


_OPS = ("replace", "insert", "delete", "set_type", "clear_outputs", "clear_all_outputs")


def _apply(nb, op: dict) -> str:
    """Apply one op in place; "" or the error."""
    raw_kind = op.get("op") or op.get("action")
    if not raw_kind:
        if op.get("old_text") is not None or op.get("old_str") is not None:
            raw_kind = "replace"
        else:
            # {index, source} with no op: overwrite cell N, or a new cell at N?
            # A live run meant "insert" and overwrote a cell. Ask, do not guess.
            return ('say which: "op": "replace" (overwrite that cell) or "op": '
                    '"insert" (a new cell at that position)')
    kind = str(raw_kind).strip().lower()
    aliases = {"edit": "replace", "update": "replace", "add": "insert",
               "remove": "delete", "change_type": "set_type", "retype": "set_type",
               "clear": "clear_outputs"}
    kind = aliases.get(kind, kind)
    if kind not in _OPS:
        return f"unknown op {kind!r}; one of {', '.join(_OPS)}"
    cells = nb["cells"]
    ctype = op.get("cell_type") or op.get("type")
    if ctype is not None and ctype not in _CELL_TYPES:
        return f"cell_type must be one of {_CELL_TYPES}"
    if kind == "clear_all_outputs":
        for c in cells:
            if isinstance(c, dict):
                _clear(c)
        return ""
    if kind == "insert":
        src = op.get("source", op.get("new_source"))
        if src is None:
            return "insert needs source"
        text = _source_text(src)
        cell = _new_cell(nb, ctype or "code", text)
        if op.get("index") is None and not (op.get("cell_id") or op.get("after_id")):
            pos = len(cells)                         # append
        elif op.get("after_id"):
            i, err = _find_cell(nb, {"cell_id": op["after_id"]})
            if err:
                return err
            pos = i + 1
        elif op.get("cell_id"):
            i, err = _find_cell(nb, op)
            if err:
                return err
            pos = i + (0 if op.get("before") else 1)
        else:
            try:
                pos = int(op["index"])
            except (TypeError, ValueError):
                return f"bad index {op['index']!r}"
            if pos < 0:
                pos += len(cells) + 1
            if not 0 <= pos <= len(cells):
                return f"insert index {op['index']} out of range 0..{len(cells)}"
        cells.insert(pos, cell)
        op["_at"] = pos
        return ""
    i, err = _find_cell(nb, op)
    if err:
        return err
    cell = cells[i]
    op["_at"] = i
    op["_was"] = f"{cell.get('cell_type')}: " + (
        _source_text(cell.get("source")).strip().split("\n", 1)[0][:80])
    if kind == "delete":
        del cells[i]
        return ""
    if kind == "clear_outputs":
        _clear(cell)
        return ""
    if kind == "set_type":
        if not ctype:
            return "set_type needs cell_type"
        _retype(cell, ctype)
        return ""
    # replace: the whole source, or old_text -> new_text inside it
    cur = _source_text(cell.get("source"))
    if op.get("old_text") is not None or op.get("old_str") is not None:
        old = str(op.get("old_text", op.get("old_str")))
        new = op.get("new_text", op.get("new_str"))
        if new is None:
            return "replace with old_text needs new_text"
        n = cur.count(old) if old else 0
        if n == 0:
            return f"old_text not found in cell {i}"
        if n > 1 and not op.get("replace_all"):
            return f"old_text occurs {n} times in cell {i}; make it unique or pass replace_all"
        text = cur.replace(old, str(new)) if op.get("replace_all") else cur.replace(old, str(new), 1)
    else:
        src = op.get("source", op.get("new_source"))
        if src is None:
            return "replace needs source (the cell's new text) or old_text/new_text"
        text = _source_text(src)
    if ctype:
        _retype(cell, ctype)
    if text != cur:
        cell["source"] = _source_like(cell.get("source"), text)
        if cell.get("cell_type") == "code" and not op.get("keep_outputs"):
            _clear(cell)                       # outputs of the old code are stale
    return ""


def edit_notebook(path: str, ops: list, *, create: bool = False,
                  dry_run: bool = False) -> dict:
    """Apply ``ops`` (all or nothing) and write the file back in its own layout."""
    if not isinstance(ops, list) or not ops:
        return {"ok": False, "error": "ops must be a non-empty list of edits"}
    created = False
    if create and not os.path.exists(path):
        nb: Any = OrderedDict([
            ("cells", []),
            ("metadata", OrderedDict([("kernelspec", OrderedDict([
                ("display_name", "Python 3"), ("language", "python"), ("name", "python3")])),
                ("language_info", OrderedDict([("name", "python")]))])),
            ("nbformat", 4), ("nbformat_minor", 5)])
        layout = _Layout(1, False, True, False, True)
        before_text = ""
        created = True
    else:
        nb, layout, err = load(path)
        if nb is None:
            return {"ok": False, "error": err}
        before_text = _dumps(nb, layout)
    work = copy.deepcopy(nb)
    touched = []
    for k, raw in enumerate(ops):
        if not isinstance(raw, dict):
            return {"ok": False, "error": f"op {k} is not an object"}
        op = dict(raw)
        err = _apply(work, op)
        if err:
            return {"ok": False, "error": f"op {k}: {err}", "applied": 0,
                    "hint": "nothing was written; notebook_read shows cell indexes and ids"}
        row = {"op": str(op.get("op") or op.get("action") or "replace"), "index": op.get("_at")}
        if op.get("_was") and row["op"] not in ("insert", "add"):
            row["was"] = op["_was"]            # what the cell held: a wrong target shows
        touched.append(row)
    bad = validate(work)
    if bad:
        return {"ok": False, "error": f"the edited notebook is invalid: {bad}",
                "hint": "nothing was written"}
    text = _dumps(work, layout)
    if dry_run:
        return {"ok": True, "dry_run": True, "path": path, "cell_count": len(work["cells"])}
    if text == before_text and not created:
        return {"ok": True, "path": path, "changed": False, "cell_count": len(work["cells"]),
                "note": "no change — the notebook already reads like that"}
    _write(path, text)
    out = {"ok": True, "path": path, "changed": True, "edits": touched,
           "cell_count": len(work["cells"])}
    if created:
        out["created"] = True
    if not layout.exact:
        out["note"] = ("the file's JSON layout was unusual; it was rewritten in the "
                       "standard nbformat layout")
    return out


def _write(path: str, text: str) -> None:
    """Atomic write through a uniquely named temp file in the same directory,
    so two writers never share (and truncate) one temp file. The file keeps
    its permission bits (a new file gets the umask default)."""
    folder = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(folder, exist_ok=True)
    try:
        mode = os.stat(path).st_mode & 0o7777
    except OSError:
        mode = 0o666 & ~_current_umask()
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.",
                               suffix=".aiforge-tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _current_umask() -> int:
    """The process umask, read WITHOUT ``os.umask`` (setting it to read it is
    a process-wide race in a threaded server). Linux exposes it in
    /proc/self/status; elsewhere assume the common 022."""
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8) & 0o777
    except (OSError, ValueError, IndexError):
        pass
    return 0o022


def _digest(path: str) -> "str | None":
    """sha256 of the file's bytes, None when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


# ─────────────────────────── run ───────────────────────────────────────────

#: Output values Jupyter stores as a list of lines (nbformat "multiline strings").
_MULTILINE_MIME = ("text/", "application/javascript", "image/svg+xml")


def _disk_output(out: dict, lists: bool) -> dict:
    """An output as Jupyter itself would save it: in a notebook that stores
    sources as lines, stream text and text-like data are lines too."""
    out = dict(out)
    if not lists:
        return out
    if out.get("output_type") == "stream" and isinstance(out.get("text"), str):
        out["text"] = _as_lines(out["text"])
    if isinstance(out.get("data"), dict):
        out["data"] = {k: (_as_lines(v) if isinstance(v, str) and v
                           and k.startswith(_MULTILINE_MIME) else v)
                       for k, v in out["data"].items()}
    return out


def run_notebook(path: str, cells=None, *, timeout: int = 60, run_id=None,
                 stop_on_error: bool = True, execute=None) -> dict:
    """Run the chosen code cells (default: all) in order in the persistent
    kernel and write their outputs into the notebook. ``execute`` is the cell
    runner (``code, timeout -> {outputs, execution_count, error, timed_out}``),
    the kernel's by default.

    Cells can run for minutes; if the file changes on disk meanwhile (an edit,
    a save from Jupyter) the outputs are NOT written over it."""
    before = _digest(path)            # first: a change after this is caught
    nb, layout, err = load(path)
    if nb is None:
        return {"ok": False, "error": err}
    allc = nb["cells"]
    want = _parse_range(cells, len(allc))
    idx = [i for i in (range(len(allc)) if want is None else want)
           if isinstance(allc[i], dict) and allc[i].get("cell_type") == "code"]
    if not idx:
        return {"ok": False, "error": "no code cells to run"}
    if execute is None:
        from .ipython_kernel import execute_cell_outputs

        def execute(code, t):
            return execute_cell_outputs(code, timeout=t, _run_id=run_id)
    work = copy.deepcopy(nb)
    lists = _uses_lists(nb)
    ran, failed = [], None
    for i in idx:
        cell = work["cells"][i]
        code = _source_text(cell.get("source"))
        if not code.strip():
            continue
        res = execute(code, timeout)
        if not isinstance(res, dict) or res.get("ok") is False and "outputs" not in res:
            return {"ok": False, "error": (res or {}).get("error", "kernel failed"),
                    "detail": (res or {}).get("detail") or (res or {}).get("hint"),
                    "ran": ran, "note": "outputs of the cells before it were not written"}
        cell["outputs"] = [_disk_output(o, lists) for o in res.get("outputs") or []]
        cell["execution_count"] = res.get("execution_count")
        view = {"index": i, "execution_count": cell["execution_count"],
                "outputs": _clip("\n".join(_output_text(o) for o in cell["outputs"]), _OUT_CAP)}
        ran.append(view)
        if res.get("error") or res.get("timed_out"):
            failed = i
            if stop_on_error:
                break
    bad = validate(work)
    if bad:
        return {"ok": False, "error": f"outputs made the notebook invalid: {bad}", "ran": ran}
    if _digest(path) != before:
        return {"ok": False, "ran": ran, "changed_on_disk": True,
                "error": ("the notebook changed on disk while its cells ran; the "
                          "outputs were NOT saved (the file was left as it is now)"),
                "hint": "notebook_read it again, then run the cells again"}
    _write(path, _dumps(work, layout))
    out = {"ok": failed is None, "path": path, "ran": ran}
    if failed is not None:
        out["error"] = f"cell {failed} raised an error" + (
            "; the cells after it were not run" if stop_on_error else "")
    return out


def summary_for_preview(path: str, ops: list) -> str:
    """What an edit would change, cell by cell, for the approval preview."""
    nb, _layout, err = load(path)
    if nb is None:
        return err
    work = copy.deepcopy(nb)
    lines = []
    for raw in ops or []:
        if not isinstance(raw, dict):
            continue
        op = dict(raw)
        kind = str(op.get("op") or "replace")
        i, _e = (_find_cell(work, op) if kind not in ("insert", "clear_all_outputs")
                 else (None, ""))
        old = _source_text(work["cells"][i].get("source")) if i is not None else ""
        if _apply(work, op):
            continue
        at = op.get("_at")
        new = ""
        if kind != "delete" and at is not None and at < len(work["cells"]):
            new = _source_text(work["cells"][at].get("source"))
        lines.append(f"--- cell {at} ({kind})")
        if kind in ("replace", "edit", "update", "delete", "insert", "add"):
            lines += [f"- {ln}" for ln in old.splitlines()] if old and kind != "insert" else []
            lines += [f"+ {ln}" for ln in new.splitlines()] if new and kind != "delete" else []
    return "\n".join(lines)


__all__ = ["edit_notebook", "load", "read_notebook", "run_notebook",
           "summary_for_preview", "validate"]
