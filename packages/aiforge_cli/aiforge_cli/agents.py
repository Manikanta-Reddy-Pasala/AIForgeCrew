"""`aiforge agents …` — agents as code, over the sandbox API.

    aiforge agents list
    aiforge agents validate [name...]
    aiforge agents run <name> [--input k=v]... [--no-wait] [--json]
    aiforge agents eval <name> [--repeat N] [--threshold X] [--case NAME]... [--json]
    aiforge agents deploy <name> [--input k=v]... [--rotate-secret]
    aiforge agents runs [name]

The repo is the current folder (its `.aiforge/agents/`), mapped to the path the
sandbox sees; `--repo DIR` picks another. Everything runs in the sandbox: this
module never imports the engine.

Exit codes: 0 ok · 1 run failed / evals below threshold · 2 bad definition or
usage · 3 the API could not be reached.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import client as api
from . import config, paths

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_API = 0, 1, 2, 3
_VERBS = ("list", "validate", "run", "eval", "deploy", "runs")


class _Usage(Exception):
    pass


class _P(argparse.ArgumentParser):
    def error(self, message: str):  # noqa: D102
        raise _Usage(message)


def build_parser() -> argparse.ArgumentParser:
    p = _P(prog="aiforge agents", add_help=False)
    p.add_argument("verb", nargs="?")
    p.add_argument("names", nargs="*")
    p.add_argument("--repo", default=None)
    p.add_argument("--input", "-i", action="append", default=[])
    p.add_argument("--repeat", type=int, default=None)
    p.add_argument("--threshold", type=float, default=None)
    p.add_argument("--case", action="append", default=None)
    p.add_argument("--json", dest="json_out", action="store_true")
    p.add_argument("--no-wait", dest="no_wait", action="store_true")
    p.add_argument("--rotate-secret", dest="rotate", action="store_true")
    p.add_argument("--port", type=int, default=None)
    p.add_argument("-q", "--quiet", action="store_true")
    p.add_argument("-h", "--help", dest="help", action="store_true")
    return p


def parse_inputs(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in pairs:
        if "=" not in pair:
            raise _Usage(f"--input {pair!r}: expected key=value")
        k, v = pair.split("=", 1)
        out[k.strip()] = v
    return out


def box_repo(repo: str | None, cwd: Path) -> str:
    host = paths.normalize_host(repo or str(cwd))
    return paths.to_box(host)


def _err(msg: str) -> None:
    print(f"aiforge agents: {msg}", file=sys.stderr)


def _detail(exc: Exception) -> str:
    return str(exc)


def main(argv: list[str], *, client: Any = None, cwd: Path | None = None,
         out=None) -> int:
    out = out or sys.stdout
    try:
        a = build_parser().parse_args(argv)
    except _Usage as exc:
        _err(str(exc))
        return EXIT_USAGE
    if a.help or not a.verb:
        print(__doc__.strip(), file=out)
        return EXIT_OK if a.help else EXIT_USAGE
    if a.verb not in _VERBS:
        _err(f"unknown verb {a.verb!r} (one of: {', '.join(_VERBS)})")
        return EXIT_USAGE
    own = client is None
    if own:
        cfg = config.load(a)
        client = api.Client(cfg.base_url, timeout=60.0)
    try:
        repo = box_repo(a.repo, cwd or Path.cwd())
        return _verb(a, client, repo, out)
    except _Usage as exc:
        _err(str(exc))
        return EXIT_USAGE
    except api.ApiDown as exc:
        msg = _detail(exc)
        _err(msg)
        return EXIT_USAGE if msg.startswith(("404", "422", "403")) else EXIT_API
    except api.Stalled as exc:
        _err(f"the event stream stalled: {exc}")
        return EXIT_API
    finally:
        if own:
            client.close()


def _need_name(a) -> str:
    if not a.names:
        raise _Usage(f"`{a.verb}` needs an agent name")
    return a.names[0]


def _print(obj, a, text: str, out) -> None:
    print(json.dumps(obj, indent=2, default=str) if a.json_out else text, file=out)


def _verb(a, c, repo: str, out) -> int:
    if a.verb == "list":
        res = c._json("GET", "/api/agent-defs", params={"repo": repo})
        rows = res.get("agents", [])
        _print(rows, a, "\n".join(
            f"{r['name']:<28} {'ok ' if r.get('valid') else 'BAD'} "
            f"{'evals ' if r.get('evals') else '      '}{r.get('description') or ''}"
            for r in rows) or "no agent definitions", out)
        return EXIT_OK
    if a.verb == "validate":
        res = c._json("POST", "/api/agent-defs/validate",
                      json={"repo": repo, "names": a.names or None})
        lines = []
        for r in res.get("results", []):
            lines.append(f"{'ok  ' if r['ok'] else 'FAIL'} {r.get('name')}")
            lines += [f"     {e}" for e in r.get("errors", [])]
        _print(res, a, "\n".join(lines) or "no agent definitions", out)
        return EXIT_OK if res.get("ok") else EXIT_USAGE
    if a.verb == "runs":
        params = {"agent": a.names[0]} if a.names else {}
        rows = c._json("GET", "/api/agent-defs/runs", params=params).get("runs", [])
        _print(rows, a, "\n".join(
            f"{r['id']:<48} {r.get('status') or '':<12} {r.get('duration_s') or ''}"
            for r in rows) or "no runs", out)
        return EXIT_OK
    name = _need_name(a)
    if a.verb == "run":
        res = c._json("POST", f"/api/agent-defs/{name}/run",
                      json={"repo": repo, "inputs": parse_inputs(a.input)})
        run_id = res["run_id"]
        if a.no_wait:
            _print(res, a, run_id, out)
            return EXIT_OK
        if not a.quiet and not a.json_out:
            print(f"run {run_id}", file=sys.stderr)
        for ev in c._sse("GET", f"/api/agent-defs/runs/{run_id}/events"):
            if a.quiet or a.json_out:
                continue
            t = ev.get("type")
            if t == "tool":
                print(f"  [{ev.get('_t', '')}s] {ev.get('name')}", file=sys.stderr)
            elif t == "error":
                print(f"  error: {ev.get('text')}", file=sys.stderr)
        rec = c._json("GET", f"/api/agent-defs/runs/{run_id}")
        body = (json.dumps(rec["output"], indent=2) if rec.get("output") is not None
                else (rec.get("final") or rec.get("error") or ""))
        _print(rec, a, f"{rec.get('status')} in {rec.get('duration_s')}s\n\n{body}", out)
        return EXIT_OK if rec.get("status") == "succeeded" else EXIT_FAIL
    if a.verb == "eval":
        body: dict[str, Any] = {"repo": repo}
        if a.repeat is not None:
            body["repeat"] = a.repeat
        if a.threshold is not None:
            body["threshold"] = a.threshold
        if a.case:
            body["cases"] = a.case
        res = c._json("POST", f"/api/agent-defs/{name}/eval", json=body)
        eid, seen = res["eval_id"], 0
        while True:
            st = c._json("GET", f"/api/agent-defs/evals/{eid}")
            prog = st.get("progress") or []
            for p in prog[seen:]:
                if not a.quiet and not a.json_out:
                    print(f"  {p.get('case')} #{p.get('attempt')}: "
                          f"{'PASS' if p.get('passed') else 'FAIL'} ({p.get('status')}, "
                          f"{float(p.get('duration_s') or 0):.1f}s)", file=sys.stderr)
            seen = len(prog)
            if st.get("status") != "running":
                break
            time.sleep(2.0)
        if st.get("status") == "error":
            _err(st.get("error") or "the evals crashed")
            return EXIT_FAIL
        rep = st.get("report") or {}
        files = st.get("report_files") or {}
        text = (f"{'PASS' if rep.get('passed') else 'FAIL'} — pass rate "
                f"{float(rep.get('pass_rate') or 0) * 100:.0f}% "
                f"({rep.get('passed_runs')}/{rep.get('runs')}), threshold "
                f"{float(rep.get('threshold') or 0) * 100:.0f}%\n"
                + "\n".join(f"  {cr['name']:<30} {cr['passed']}/{cr['runs']}  "
                            f"avg {cr['duration_avg_s']:.1f}s" for cr in rep.get("cases", []))
                + (f"\nreport: {files.get('markdown')}" if files else ""))
        _print(st, a, text, out)
        return EXIT_OK if rep.get("passed") else EXIT_FAIL
    if a.verb == "deploy":
        res = c._json("POST", f"/api/agent-defs/{name}/deploy",
                      json={"repo": repo, "inputs": parse_inputs(a.input),
                            "rotate_secret": a.rotate})
        lines = [f"deployed {res.get('agent')}"]
        for j in res.get("cron_jobs", []):
            lines.append(f"  cron {j['cron']}  next {j['next_run_at']}  (job {j['id']})")
        hook = res.get("webhook")
        if hook:
            lines.append(f"  webhook POST {hook['url']}  header {hook['header']}")
            if hook.get("secret"):
                lines.append(f"  secret (shown once): {hook['secret']}")
            elif hook.get("secret_env"):
                lines.append(f"  secret from env {hook['secret_env']}"
                             + ("" if hook.get("configured") else "  (NOT SET in the sandbox)"))
        _print(res, a, "\n".join(lines), out)
        return EXIT_OK
    return EXIT_USAGE
