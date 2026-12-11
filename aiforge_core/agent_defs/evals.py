"""Evals for agent definitions: ``.aiforge/agents/<name>.evals.yaml``.

Every case runs the agent in a FRESH temp workspace (fixture dir copied, files
written, setup commands run), ``repeat`` times, then runs its checks in that
workspace. The report gives the pass rate per case and overall, every check's
result and the durations, as JSON and markdown. :func:`exit_code` is 0 only
when the overall pass rate reaches the threshold — CI-friendly.

Check kinds (one key per check)::

    - command: "python -m pytest -q"     # exits 0 (or expect_exit: N)
      timeout: 300
    - file: src/x.py                     # exists; with contains / not_contains / regex
      contains: "def slug"
    - final: {contains: "done"}          # also regex / equals / schema / output_schema: true
    - max_duration: 600                  # seconds, the agent run's own duration
    - judge: {rubric: "...", role: validator}   # LLM judge, PASS/FAIL + reason

A case also checks the run's status (``expect_status``, default ``succeeded``;
``any`` turns it off).

Setup commands and command checks run as shell commands in the case's temp
workspace — the evals file is code from the same repo, trusted like its tests.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import outputs, runs
from .runner import execute
from .schema import AgentDef, DefError, coerce_input

_FILE_KEYS = {"file", "contains", "not_contains", "regex"}
_CMD_KEYS = {"command", "timeout", "expect_exit"}
_FINAL_KEYS = {"contains", "not_contains", "regex", "equals", "schema", "output_schema"}
_JUDGE_KEYS = {"rubric", "role"}
_CASE_KEYS = {"name", "inputs", "setup", "checks", "expect_status", "repeat"}
_SETUP_KEYS = {"fixture", "files", "commands"}
_TOP_KEYS = {"agent", "repeat", "threshold", "cases", "keep_workspaces"}
_KINDS = ("command", "file", "final", "max_duration", "judge")
STATUSES = ("succeeded", "failed", "stopped", "timeout", "needs_input", "any")


# ── loading ───────────────────────────────────────────────────────────────

def parse(data, *, source: str, defn: AgentDef) -> dict:
    """Validate an evals mapping; raise DefError with every problem."""
    errors: list[str] = []
    if not isinstance(data, dict):
        raise DefError(source, ["the file must be a YAML mapping"])
    for k in data:
        if k not in _TOP_KEYS:
            errors.append(f"{k}: unknown key")
    agent = data.get("agent", defn.name)
    if agent != defn.name:
        errors.append(f"agent: '{agent}' but this file belongs to '{defn.name}'")
    repeat = data.get("repeat", 1)
    if isinstance(repeat, bool) or not isinstance(repeat, int) or not 1 <= repeat <= 50:
        errors.append("repeat: must be an integer 1..50")
        repeat = 1
    thr = data.get("threshold", 1.0)
    if isinstance(thr, bool) or not isinstance(thr, (int, float)) or not 0 <= thr <= 1:
        errors.append("threshold: must be a number between 0 and 1")
        thr = 1.0
    keep = data.get("keep_workspaces", False)
    if not isinstance(keep, bool):
        errors.append("keep_workspaces: must be true or false")
        keep = False
    base = Path(source).parent
    cases_raw = data.get("cases")
    cases = []
    if not isinstance(cases_raw, list) or not cases_raw:
        errors.append("cases: must be a non-empty list")
        cases_raw = []
    seen = set()
    for i, c in enumerate(cases_raw):
        p = f"cases[{i}]"
        if not isinstance(c, dict):
            errors.append(f"{p}: must be a mapping")
            continue
        for k in c:
            if k not in _CASE_KEYS:
                errors.append(f"{p}.{k}: unknown key")
        name = c.get("name") or f"case-{i + 1}"
        if not isinstance(name, str):
            errors.append(f"{p}.name: must be a string")
            name = f"case-{i + 1}"
        if name in seen:
            errors.append(f"{p}.name: duplicate case name '{name}'")
        seen.add(name)
        p = f"cases[{name}]"
        inputs = c.get("inputs") or {}
        if not isinstance(inputs, dict):
            errors.append(f"{p}.inputs: must be a mapping")
            inputs = {}
        for k, v in inputs.items():
            spec = defn.inputs.get(k)
            if spec is None:
                errors.append(f"{p}.inputs.{k}: not an input of '{defn.name}'")
            else:
                _v, err = coerce_input(spec, v)
                if err:
                    errors.append(f"{p}.inputs.{k}: {err}")
        for k, spec in defn.inputs.items():
            if spec.required and spec.default is None and k not in inputs:
                errors.append(f"{p}.inputs.{k}: required by the agent")
        setup = c.get("setup") or {}
        if not isinstance(setup, dict):
            errors.append(f"{p}.setup: must be a mapping")
            setup = {}
        for k in setup:
            if k not in _SETUP_KEYS:
                errors.append(f"{p}.setup.{k}: unknown key")
        fixture = setup.get("fixture")
        if fixture is not None:
            fp = Path(fixture) if Path(str(fixture)).is_absolute() else base / str(fixture)
            if not fp.is_dir():
                errors.append(f"{p}.setup.fixture: not a directory: {fp}")
            fixture = str(fp)
        files = setup.get("files") or {}
        if not isinstance(files, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
            errors.append(f"{p}.setup.files: must map relative path -> content")
            files = {}
        for fname in files:
            if _escapes(fname):
                errors.append(f"{p}.setup.files.{fname}: must be a relative path "
                              "inside the workspace")
        cmds = setup.get("commands") or []
        if isinstance(cmds, str):
            cmds = [cmds]
        if not isinstance(cmds, list) or not all(isinstance(x, str) for x in cmds):
            errors.append(f"{p}.setup.commands: must be a list of shell commands")
            cmds = []
        status = c.get("expect_status", "succeeded")
        if status not in STATUSES:
            errors.append(f"{p}.expect_status: must be one of {', '.join(STATUSES)}")
        crep = c.get("repeat")
        if crep is not None and (isinstance(crep, bool) or not isinstance(crep, int)
                                 or not 1 <= crep <= 50):
            errors.append(f"{p}.repeat: must be an integer 1..50")
            crep = None
        checks = []
        raw_checks = c.get("checks") or []
        if not isinstance(raw_checks, list):
            errors.append(f"{p}.checks: must be a list")
            raw_checks = []
        for j, ck in enumerate(raw_checks):
            norm = _parse_check(ck, f"{p}.checks[{j}]", defn, errors)
            if norm is not None:
                checks.append(norm)
        cases.append({"name": name, "inputs": inputs, "fixture": fixture,
                      "files": files, "commands": cmds, "expect_status": status,
                      "checks": checks, "repeat": crep})
    if errors:
        raise DefError(source, errors)
    return {"agent": defn.name, "source": source, "repeat": repeat,
            "threshold": float(thr), "keep_workspaces": keep, "cases": cases}


def _escapes(rel: str) -> bool:
    p = Path(rel)
    return p.is_absolute() or ".." in p.parts or not rel.strip()


def _parse_check(ck, p: str, defn: AgentDef, errors: list[str]) -> dict | None:
    if not isinstance(ck, dict):
        errors.append(f"{p}: must be a mapping")
        return None
    kinds = [k for k in _KINDS if k in ck]
    if len(kinds) != 1:
        errors.append(f"{p}: needs exactly one of {', '.join(_KINDS)}")
        return None
    kind = kinds[0]
    if kind == "command":
        bad = set(ck) - _CMD_KEYS
        if bad:
            errors.append(f"{p}: unknown key(s) {', '.join(sorted(bad))}")
        if not isinstance(ck["command"], str) or not ck["command"].strip():
            errors.append(f"{p}.command: must be a shell command")
        to = ck.get("timeout", 600)
        if isinstance(to, bool) or not isinstance(to, int) or to < 1:
            errors.append(f"{p}.timeout: must be seconds (int >= 1)")
        ex = ck.get("expect_exit", 0)
        if isinstance(ex, bool) or not isinstance(ex, int):
            errors.append(f"{p}.expect_exit: must be an integer")
        return {"kind": "command", "command": ck["command"], "timeout": to,
                "expect_exit": ex}
    if kind == "file":
        bad = set(ck) - _FILE_KEYS
        if bad:
            errors.append(f"{p}: unknown key(s) {', '.join(sorted(bad))}")
        f = ck["file"]
        if not isinstance(f, str) or _escapes(f):
            errors.append(f"{p}.file: must be a relative path inside the workspace")
        if "regex" in ck:
            try:
                re.compile(str(ck["regex"]), re.M)
            except re.error as exc:
                errors.append(f"{p}.regex: {exc}")
        return {"kind": "file", **{k: ck[k] for k in _FILE_KEYS if k in ck}}
    if kind == "final":
        spec = ck["final"]
        if isinstance(spec, str):
            spec = {"contains": spec}
        if not isinstance(spec, dict) or not spec:
            errors.append(f"{p}.final: must be {{contains|not_contains|regex|equals|schema|"
                          "output_schema}")
            return None
        bad = set(spec) - _FINAL_KEYS
        if bad:
            errors.append(f"{p}.final: unknown key(s) {', '.join(sorted(bad))}")
        if "regex" in spec:
            try:
                re.compile(str(spec["regex"]), re.M)
            except re.error as exc:
                errors.append(f"{p}.final.regex: {exc}")
        if "schema" in spec:
            from .schema import _check_json_schema
            _check_json_schema(f"{p}.final.schema", spec["schema"], errors)
        if spec.get("output_schema") and not defn.output_schema:
            errors.append(f"{p}.final.output_schema: the agent declares no outputs.schema")
        return {"kind": "final", **spec}
    if kind == "max_duration":
        v = ck["max_duration"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            errors.append(f"{p}.max_duration: must be seconds > 0")
        return {"kind": "max_duration", "seconds": v}
    spec = ck["judge"]
    if isinstance(spec, str):
        spec = {"rubric": spec}
    if not isinstance(spec, dict) or not isinstance(spec.get("rubric"), str) \
            or not spec["rubric"].strip():
        errors.append(f"{p}.judge: needs a rubric")
        return None
    bad = set(spec) - _JUDGE_KEYS
    if bad:
        errors.append(f"{p}.judge: unknown key(s) {', '.join(sorted(bad))}")
    return {"kind": "judge", "rubric": spec["rubric"], "role": spec.get("role", "validator")}


def load_file(path: str | os.PathLike, defn: AgentDef) -> dict:
    import yaml
    p = Path(path)
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DefError(str(p), [f"cannot read: {exc.strerror or exc}"]) from exc
    except yaml.YAMLError as exc:
        raise DefError(str(p), [f"not valid YAML: {getattr(exc, 'problem', exc)}"]) from exc
    return parse(data, source=str(p), defn=defn)


# ── checks ────────────────────────────────────────────────────────────────

def _read(ws: Path, rel: str) -> str | None:
    try:
        return (ws / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _run_shell(cmd: str, cwd: Path, timeout: int) -> tuple[int, str]:
    try:
        res = subprocess.run(cmd, shell=True, cwd=str(cwd), capture_output=True,
                             text=True, timeout=timeout,
                             env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        out = (res.stdout or "") + (res.stderr or "")
        return res.returncode, out[-2000:]
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout}s"


def check_text(spec: dict, text: str) -> tuple[bool, str]:
    """contains / not_contains / regex / equals on ``text``."""
    if "contains" in spec and str(spec["contains"]) not in text:
        return False, f"does not contain {spec['contains']!r}"
    if "not_contains" in spec and str(spec["not_contains"]) in text:
        return False, f"contains {spec['not_contains']!r}"
    if "regex" in spec and not re.search(str(spec["regex"]), text, re.M):
        return False, f"no match for /{spec['regex']}/"
    if "equals" in spec and text.strip() != str(spec["equals"]).strip():
        return False, "is not equal to the expected text"
    return True, "ok"


def _judge_default(rubric: str, final: str, evidence: str, role: str) -> tuple[bool, str]:
    from aiforge_core.llm.client import complete
    msgs = [
        {"role": "system", "content": "You grade the work of a coding agent against a "
                                      "rubric. Answer with ONE JSON object: "
                                      '{"pass": true|false, "reason": "<one sentence>"}.'},
        {"role": "user", "content": f"Rubric:\n{rubric}\n\nThe agent's final answer:\n"
                                    f"{(final or '')[:6000]}\n\nThe workspace after the "
                                    f"run:\n{evidence[:20000]}"},
    ]
    raw = complete(role, msgs, temperature=0.0)
    try:
        val = outputs.extract_json(raw)
    except ValueError:
        low = (raw or "").lower()
        return ("pass" in low and "fail" not in low), (raw or "")[:300]
    return bool(isinstance(val, dict) and val.get("pass") is True), \
        str((val or {}).get("reason") if isinstance(val, dict) else raw)[:300]


def workspace_evidence(ws: Path, since: float, limit: int = 20000) -> str:
    """Text of the files the run created or changed (newest first)."""
    items = []
    for p in ws.rglob("*"):
        if not p.is_file() or any(part.startswith(".") or part in (
                "__pycache__", "node_modules") for part in p.relative_to(ws).parts):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_mtime >= since - 1 and st.st_size < 200_000:
            items.append((st.st_mtime, p))
    out, used = [], 0
    for _, p in sorted(items, reverse=True):
        body = _read(ws, str(p.relative_to(ws))) or ""
        chunk = f"--- {p.relative_to(ws)}\n{body[:6000]}\n"
        if used + len(chunk) > limit:
            break
        out.append(chunk)
        used += len(chunk)
    return "".join(out) or "(no files changed)"


def run_check(ck: dict, *, ws: Path, rec: dict, defn: AgentDef, started: float,
              judge_fn: Callable | None = None) -> dict:
    kind = ck["kind"]
    final = rec.get("final") or ""
    try:
        if kind == "command":
            code, out = _run_shell(ck["command"], ws, int(ck.get("timeout", 600)))
            ok = code == int(ck.get("expect_exit", 0))
            return {"kind": kind, "desc": ck["command"], "passed": ok,
                    "detail": f"exit {code}" + ("" if ok else f": {out.strip()[-600:]}")}
        if kind == "file":
            body = _read(ws, ck["file"])
            if body is None:
                return {"kind": kind, "desc": ck["file"], "passed": False,
                        "detail": "file does not exist"}
            ok, why = check_text(ck, body)
            desc = ck["file"] + "".join(f" {k}={ck[k]!r}" for k in
                                        ("contains", "not_contains", "regex") if k in ck)
            return {"kind": kind, "desc": desc, "passed": ok, "detail": why}
        if kind == "final":
            schema = ck.get("schema") or (defn.output_schema if ck.get("output_schema")
                                          else None)
            if schema is not None:
                _v, errs = outputs.check(final, schema)
                if errs:
                    return {"kind": kind, "desc": "final matches schema", "passed": False,
                            "detail": "; ".join(errs[:5])}
            ok, why = check_text(ck, final)
            desc = "final" + "".join(f" {k}={ck[k]!r}" for k in
                                     ("contains", "not_contains", "regex", "equals") if k in ck)
            return {"kind": kind, "desc": desc if desc != "final" else "final matches schema",
                    "passed": ok, "detail": why}
        if kind == "max_duration":
            d = float(rec.get("duration_s") or 0)
            ok = d <= float(ck["seconds"])
            return {"kind": kind, "desc": f"<= {ck['seconds']}s", "passed": ok,
                    "detail": f"{d:.1f}s"}
        if kind == "judge":
            fn = judge_fn or _judge_default
            ok, why = fn(ck["rubric"], final, workspace_evidence(ws, started), ck["role"])
            return {"kind": kind, "desc": ck["rubric"][:80], "passed": bool(ok),
                    "detail": str(why)[:300]}
    except Exception as exc:  # noqa: BLE001 — a crashing check is a failed check
        return {"kind": kind, "desc": str(ck)[:80], "passed": False,
                "detail": f"check crashed: {type(exc).__name__}: {exc}"}
    return {"kind": kind, "desc": "?", "passed": False, "detail": "unknown check"}


# ── running ───────────────────────────────────────────────────────────────

def _prepare(case: dict, ws: Path) -> str | None:
    """Fixture, files, setup commands. Returns an error or None."""
    if case.get("fixture"):
        shutil.copytree(case["fixture"], ws, dirs_exist_ok=True, symlinks=True)
    for rel, body in (case.get("files") or {}).items():
        dest = ws / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")
    for cmd in case.get("commands") or []:
        code, out = _run_shell(cmd, ws, 300)
        if code != 0:
            return f"setup command failed ({code}): {cmd}: {out.strip()[-400:]}"
    return None


def run_evals(defn: AgentDef, spec: dict, *, repeat: int | None = None,
              threshold: float | None = None, cases: list[str] | None = None,
              chat_fn: Callable | None = None, repair_fn: Callable | None = None,
              judge_fn: Callable | None = None, keep: bool | None = None,
              on_progress: Callable[[dict], None] | None = None) -> dict:
    """Run every case ``repeat`` times; return the report dict."""
    rep_all = int(repeat or spec["repeat"])
    thr = float(spec["threshold"] if threshold is None else threshold)
    keep = spec.get("keep_workspaces", False) if keep is None else keep
    selected = [c for c in spec["cases"] if not cases or c["name"] in cases]
    if cases:
        missing = sorted(set(cases) - {c["name"] for c in spec["cases"]})
        if missing:
            raise DefError(spec["source"], [f"no case named {m!r}" for m in missing])
    t0 = time.monotonic()
    started = datetime.now().isoformat(timespec="seconds")
    case_reports = []
    total = passed_n = 0
    for case in selected:
        n = int(repeat or case.get("repeat") or rep_all)
        attempts = []
        for k in range(n):
            ws = Path(tempfile.mkdtemp(prefix=f"aiforge-eval-{defn.name}-"))
            att = {"attempt": k + 1, "workspace": str(ws) if keep else None}
            try:
                err = _prepare(case, ws)
                if err:
                    att.update(run_id=None, status="setup_failed", duration_s=0.0,
                               passed=False, checks=[{"kind": "setup", "desc": "setup",
                                                      "passed": False, "detail": err}])
                else:
                    t_start = time.time()
                    rec = execute(defn, case["inputs"], cwd=str(ws), trigger="eval",
                                  chat_fn=chat_fn, repair_fn=repair_fn,
                                  extra={"eval_case": case["name"], "eval_attempt": k + 1})
                    results = []
                    if case["expect_status"] != "any":
                        ok = rec.get("status") == case["expect_status"]
                        results.append({"kind": "status", "desc": f"status == "
                                        f"{case['expect_status']}", "passed": ok,
                                        "detail": str(rec.get("status"))
                                        + (f": {rec.get('error')}" if rec.get("error") else "")})
                    for ck in case["checks"]:
                        results.append(run_check(ck, ws=ws, rec=rec, defn=defn,
                                                 started=t_start, judge_fn=judge_fn))
                    att.update(run_id=rec.get("id"), status=rec.get("status"),
                               duration_s=rec.get("duration_s"), tokens=rec.get("tokens"),
                               passed=all(r["passed"] for r in results), checks=results)
            finally:
                if not keep:
                    shutil.rmtree(ws, ignore_errors=True)
            attempts.append(att)
            total += 1
            passed_n += 1 if att["passed"] else 0
            if on_progress is not None:
                try:
                    on_progress({"case": case["name"], **att})
                except Exception:  # noqa: BLE001
                    pass
        np_ = sum(1 for a in attempts if a["passed"])
        durs = [float(a.get("duration_s") or 0) for a in attempts]
        case_reports.append({
            "name": case["name"], "inputs": case["inputs"], "attempts": attempts,
            "passed": np_, "runs": len(attempts),
            "pass_rate": round(np_ / len(attempts), 4) if attempts else 0.0,
            "duration_avg_s": round(sum(durs) / len(durs), 2) if durs else 0.0,
        })
    rate = round(passed_n / total, 4) if total else 0.0
    return {
        "agent": defn.name, "evals_file": spec["source"], "started_at": started,
        "duration_s": round(time.monotonic() - t0, 2), "repeat": rep_all,
        "threshold": thr, "runs": total, "passed_runs": passed_n, "pass_rate": rate,
        "passed": total > 0 and rate >= thr, "cases": case_reports,
    }


def exit_code(report: dict) -> int:
    return 0 if report.get("passed") else 1


def to_markdown(report: dict) -> str:
    lines = [f"# Evals: {report['agent']}", "",
             f"- Result: **{'PASS' if report['passed'] else 'FAIL'}** — pass rate "
             f"{report['pass_rate'] * 100:.0f}% ({report['passed_runs']}/{report['runs']}), "
             f"threshold {report['threshold'] * 100:.0f}%",
             f"- Repeat: {report['repeat']} · started {report['started_at']} · "
             f"took {report['duration_s']:.1f}s",
             f"- File: `{report['evals_file']}`", "",
             "| Case | Pass rate | Runs | Avg duration (s) |",
             "|---|---|---|---|"]
    for c in report["cases"]:
        lines.append(f"| {c['name']} | {c['pass_rate'] * 100:.0f}% | {c['passed']}/{c['runs']} "
                     f"| {c['duration_avg_s']:.1f} |")
    for c in report["cases"]:
        lines += ["", f"## {c['name']}"]
        for a in c["attempts"]:
            mark = "PASS" if a["passed"] else "FAIL"
            lines.append(f"- Attempt {a['attempt']}: **{mark}** · status `{a.get('status')}` · "
                         f"{float(a.get('duration_s') or 0):.1f}s"
                         + (f" · run `{a['run_id']}`" if a.get("run_id") else ""))
            for r in a.get("checks") or []:
                lines.append(f"  - [{'x' if r['passed'] else ' '}] {r['kind']}: "
                             f"{r['desc']} — {r['detail']}")
    return "\n".join(lines) + "\n"


def write_report(report: dict, out_dir: str | os.PathLike | None = None) -> dict:
    """Write ``report.json`` + ``report.md``; returns their paths."""
    if out_dir is None:
        out_dir = runs.runs_dir() / "evals" / (
            f"{report['agent']}-{datetime.now().strftime('%Y%m%d%H%M%S')}")
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    jp, mp = d / "report.json", d / "report.md"
    jp.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    mp.write_text(to_markdown(report), encoding="utf-8")
    return {"json": str(jp), "markdown": str(mp)}
