"""Structured outputs: pull JSON out of a final answer, validate it against a
JSON Schema, and give the model ONE chance to repair it."""
from __future__ import annotations

import json
import re
from collections.abc import Callable

_FENCE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.S | re.I)


def extract_json(text: str):
    """The JSON value in ``text``: the whole text, else the last fenced block,
    else the last balanced ``{...}`` / ``[...]``. Raises ValueError."""
    s = (text or "").strip()
    if not s:
        raise ValueError("the final answer is empty")
    try:
        return json.loads(s)
    except ValueError:
        pass
    for block in reversed(_FENCE.findall(s)):
        try:
            return json.loads(block.strip())
        except ValueError:
            continue
    dec = json.JSONDecoder()
    best = None
    for i, ch in enumerate(s):
        if ch not in "{[":
            continue
        try:
            val, end = dec.raw_decode(s, i)
        except ValueError:
            continue
        if best is None or end - i > best[1]:
            best = (val, end - i)
    if best is not None:
        return best[0]
    raise ValueError("no JSON object found in the final answer")


def validate(schema: dict, value) -> list[str]:
    """Problems with ``value`` under ``schema`` (empty = valid)."""
    try:
        import jsonschema
    except ImportError:
        return _mini_validate(schema, value, "$")
    cls = jsonschema.validators.validator_for(schema)
    errs = sorted(cls(schema).iter_errors(value), key=lambda e: list(e.path))
    out = []
    for e in errs:
        where = "$" + "".join(f"[{p!r}]" if isinstance(p, int) else f".{p}" for p in e.path)
        out.append(f"{where}: {e.message}")
    return out


_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool,
          "integer": int, "number": (int, float), "null": type(None)}


def _mini_validate(schema: dict, v, where: str) -> list[str]:
    """type / required / properties / items / enum — enough without jsonschema."""
    out: list[str] = []
    t = schema.get("type")
    if t:
        ts = t if isinstance(t, list) else [t]
        ok = any(isinstance(v, _TYPES.get(x, object))
                 and not (x in ("integer", "number") and isinstance(v, bool)) for x in ts)
        if not ok:
            return [f"{where}: expected {t}"]
    if "enum" in schema and v not in schema["enum"]:
        out.append(f"{where}: {v!r} is not one of {schema['enum']}")
    if isinstance(v, dict):
        for k in schema.get("required", []):
            if k not in v:
                out.append(f"{where}: '{k}' is a required property")
        for k, sub in (schema.get("properties") or {}).items():
            if k in v and isinstance(sub, dict):
                out += _mini_validate(sub, v[k], f"{where}.{k}")
    if isinstance(v, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(v):
            out += _mini_validate(schema["items"], item, f"{where}[{i}]")
    return out


def check(text: str, schema: dict) -> tuple[object, list[str]]:
    """``(value, errors)`` for a final answer under ``schema``."""
    try:
        value = extract_json(text)
    except ValueError as exc:
        return None, [str(exc)]
    return value, validate(schema, value)


def contract_note(schema: dict) -> str:
    """What the instructions gain when the run has an output schema."""
    return ("\n\n## Output contract\nYour FINAL answer must be ONE JSON value, and "
            "nothing else, that validates against this JSON Schema:\n```json\n"
            + json.dumps(schema, indent=2) + "\n```")


def repair_prompt(text: str, schema: dict, errors: list[str]) -> list[dict]:
    return [
        {"role": "system", "content": "You convert an answer into JSON that matches a "
                                      "JSON Schema. Reply with the JSON only, no prose, "
                                      "no code fence."},
        {"role": "user", "content": (
            "JSON Schema:\n" + json.dumps(schema) + "\n\nThe answer:\n" + (text or "")[:12000]
            + "\n\nIt failed validation:\n- " + "\n- ".join(errors[:20])
            + "\n\nReturn the corrected JSON. Keep every fact from the answer; do not "
              "invent values that are not there.")},
    ]


def default_repair(role: str) -> Callable[[str, dict, list[str]], str]:
    def _repair(text: str, schema: dict, errors: list[str]) -> str:
        from aiforge_core.llm.client import complete
        return complete(role, repair_prompt(text, schema, errors), temperature=0.0)
    return _repair


def enforce(text: str, schema: dict, *, repair: Callable | None) -> dict:
    """Validate; on failure call ``repair`` once and validate again.

    Returns ``{"ok", "value", "errors", "repaired", "text"}``."""
    value, errors = check(text, schema)
    if not errors:
        return {"ok": True, "value": value, "errors": [], "repaired": False, "text": text}
    if repair is None:
        return {"ok": False, "value": value, "errors": errors, "repaired": False, "text": text}
    try:
        fixed = repair(text, schema, errors) or ""
    except Exception as exc:  # noqa: BLE001 — a failed repair is a failed output
        return {"ok": False, "value": value, "errors": errors + [f"repair failed: {exc}"],
                "repaired": True, "text": text}
    v2, e2 = check(fixed, schema)
    return {"ok": not e2, "value": v2 if not e2 else value, "errors": e2,
            "repaired": True, "text": fixed if not e2 else text}
