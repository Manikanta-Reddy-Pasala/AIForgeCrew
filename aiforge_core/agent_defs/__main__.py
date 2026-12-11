"""``python -m aiforge_core.agent_defs`` — the same verbs as ``aiforge agents``,
run in-process (inside the sandbox, or a CI job that has the engine installed).

    list | validate [name...] | run <name> [--input k=v] | eval <name> [--repeat N]
    | deploy <name> | runs [name]

Exit codes: 0 ok, 1 run failed / eval below threshold, 2 bad definition or usage.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import deploy as _deploy
from . import evals as _evals
from . import runner, runs, schema


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m aiforge_core.agent_defs")
    p.add_argument("--repo", default=".", help="repo whose .aiforge/agents to use")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="verb", required=True)
    sub.add_parser("list")
    v = sub.add_parser("validate")
    v.add_argument("names", nargs="*")
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("--input", "-i", action="append", default=[])
    r.add_argument("--quiet", "-q", action="store_true")
    e = sub.add_parser("eval")
    e.add_argument("name")
    e.add_argument("--repeat", type=int, default=None)
    e.add_argument("--threshold", type=float, default=None)
    e.add_argument("--case", action="append", default=None)
    e.add_argument("--out", default=None, help="report directory")
    e.add_argument("--keep", action="store_true", help="keep case workspaces")
    d = sub.add_parser("deploy")
    d.add_argument("name")
    d.add_argument("--input", "-i", action="append", default=[])
    d.add_argument("--rotate-secret", action="store_true")
    ls = sub.add_parser("runs")
    ls.add_argument("name", nargs="?")
    return p


def _out(obj, as_json: bool, text: str) -> None:
    print(json.dumps(obj, indent=2, default=str) if as_json else text)


def validate_all(repo: str | None, names: list[str] | None = None) -> list[dict]:
    """``[{name, source, ok, errors}]`` for every (or the named) definition,
    including its evals file when there is one."""
    found = schema.discover(repo)
    rows = []
    for name in (names or sorted(found)):
        path = found.get(name)
        if path is None:
            rows.append({"name": name, "source": None, "ok": False,
                         "errors": [f"no definition named '{name}'"]})
            continue
        try:
            defn = schema.load(name, repo)
            errs = []
            ep = schema.evals_path(defn)
            if ep.exists():
                try:
                    _evals.load_file(ep, defn)
                except schema.DefError as exc:
                    errs = [f"{ep.name}: {e}" for e in exc.errors]
            rows.append({"name": name, "source": str(path), "ok": not errs, "errors": errs})
        except schema.DefError as exc:
            rows.append({"name": name, "source": str(path), "ok": False,
                         "errors": list(exc.errors)})
    return rows


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    repo = a.repo
    try:
        if a.verb == "list":
            rows = []
            for name, path in sorted(schema.discover(repo).items()):
                try:
                    d = schema.load(name, repo)
                    rows.append({"name": name, "description": d.description,
                                 "source": str(path), "valid": True})
                except schema.DefError as exc:
                    rows.append({"name": name, "source": str(path), "valid": False,
                                 "errors": exc.errors})
            _out(rows, a.json, "\n".join(
                f"{r['name']:<28} {'ok ' if r['valid'] else 'BAD'} "
                f"{r.get('description') or ''}" for r in rows) or "no agent definitions")
            return 0
        if a.verb == "validate":
            rows = validate_all(repo, a.names)
            lines = []
            for r in rows:
                lines.append(f"{'ok  ' if r['ok'] else 'FAIL'} {r['name']}")
                lines += [f"     {e}" for e in r["errors"]]
            _out(rows, a.json, "\n".join(lines) or "no agent definitions")
            return 0 if rows and all(r["ok"] for r in rows) else 2
        if a.verb == "runs":
            rows = runs.list_runs(a.name)
            _out(rows, a.json, "\n".join(
                f"{r['id']:<48} {r['status']:<12} {r.get('duration_s') or '':>8}"
                for r in rows) or "no runs")
            return 0
        defn = schema.load(a.name, repo)
        if a.verb in ("run", "eval"):
            # The chat defaults the API process sets at import (lean flow).
            from aiforge_core.runtime.chat_agent import core, lean
            lean.apply()
            core.apply()
        if a.verb == "run":
            inputs = schema.parse_kv(a.input)

            def _show(ev):
                if a.quiet or a.json:
                    return
                t = ev.get("type")
                if t == "tool":
                    print(f"  [{ev.get('_t')}s] {ev.get('name')}", file=sys.stderr)
                elif t == "error":
                    print(f"  error: {ev.get('text')}", file=sys.stderr)

            rec = runner.execute(defn, inputs, on_event=_show)
            _out(rec, a.json, f"{rec['status']} in {rec['duration_s']}s (run {rec['id']})\n\n"
                 + (json.dumps(rec["output"], indent=2) if rec.get("output") is not None
                    else (rec.get("final") or rec.get("error") or "")))
            return 0 if rec["status"] == "succeeded" else 1
        if a.verb == "eval":
            spec = _evals.load_file(schema.evals_path(defn), defn)

            def _prog(p):
                if not a.json:
                    print(f"  {p['case']} #{p['attempt']}: "
                          f"{'PASS' if p['passed'] else 'FAIL'} "
                          f"({p.get('status')}, {float(p.get('duration_s') or 0):.1f}s)",
                          file=sys.stderr)

            rep = _evals.run_evals(defn, spec, repeat=a.repeat, threshold=a.threshold,
                                   cases=a.case, keep=a.keep or None, on_progress=_prog)
            paths = _evals.write_report(rep, a.out)
            rep["report_files"] = paths
            _out(rep, a.json, _evals.to_markdown(rep) + f"\nreport: {paths['json']}")
            return _evals.exit_code(rep)
        if a.verb == "deploy":
            res = _deploy.deploy(defn, inputs=schema.parse_kv(a.input),
                                 rotate_secret=a.rotate_secret)
            _out(res, a.json, json.dumps(res, indent=2))
            return 0
    except schema.DefError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
