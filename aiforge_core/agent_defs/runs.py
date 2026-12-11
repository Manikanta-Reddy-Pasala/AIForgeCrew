"""Run records: ``$AIFORGE_CONFIG_DIR/agent_runs/<run id>/``.

``run.json`` holds the status and result, ``events.jsonl`` the transcript (one
chat-loop event per line). Files, not a table: an SSE tail and a CI job both
read them, and the API and a local ``python -m aiforge_core.agent_defs`` run
share them without a second database.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

TERMINAL = frozenset({"succeeded", "failed", "stopped", "timeout", "needs_input"})
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}-\d{14}-[0-9a-f]{6}$")
_LOCK = threading.Lock()


def runs_dir() -> Path:
    raw = os.environ.get("AIFORGE_AGENT_RUNS_DIR")
    if raw:
        return Path(os.path.expanduser(raw))
    from aiforge_core.config.paths import config_dir
    return config_dir() / "agent_runs"


def new_id(agent: str) -> str:
    return f"{agent}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}"


def valid_id(run_id: str) -> bool:
    return bool(_ID_RE.match(run_id or ""))


def run_dir(run_id: str) -> Path:
    if not valid_id(run_id):
        raise ValueError(f"not a run id: {run_id!r}")
    return runs_dir() / run_id


def transcript_path(run_id: str) -> Path:
    return run_dir(run_id) / "events.jsonl"


def save(record: dict) -> None:
    """Atomic write of ``run.json``."""
    d = run_dir(record["id"])
    d.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".run.", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh, indent=2, default=str)
            os.replace(tmp, d / "run.json")
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def get(run_id: str) -> dict | None:
    try:
        return json.loads((run_dir(run_id) / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def list_runs(agent: str | None = None, limit: int = 50) -> list[dict]:
    base = runs_dir()
    if not base.is_dir():
        return []
    out = []
    for d in sorted(base.iterdir(), key=lambda p: p.name.rsplit("-", 2)[-2:], reverse=True):
        if not d.is_dir() or not valid_id(d.name):
            continue
        if agent and not d.name.startswith(agent + "-"):
            continue
        rec = get(d.name)
        if rec is None or (agent and rec.get("agent") != agent):
            continue
        out.append({k: rec.get(k) for k in (
            "id", "agent", "status", "trigger", "started_at", "finished_at",
            "duration_s", "error")})
        if len(out) >= limit:
            break
    return out


def append_event(run_id: str, ev: dict, fh=None) -> None:
    line = json.dumps(ev, default=str)
    if len(line) > 20000:
        slim = {k: v for k, v in ev.items() if k in ("type", "name", "text", "role")}
        slim["text"] = str(slim.get("text") or "")[:4000]
        slim["truncated"] = True
        line = json.dumps(slim, default=str)
    if fh is not None:
        fh.write(line + "\n")
        fh.flush()
        return
    with open(transcript_path(run_id), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def tail(run_id: str, *, offset: int = 0, poll_s: float = 0.4,
         ping_s: float = 10.0, timeout_s: float | None = None):
    """Yield ``(event_dict, new_offset)`` as the transcript grows, ``({"type":
    "ping"}, offset)`` while it is quiet, and stop once the run is terminal and
    everything is read (a final ``{"type": "run_end", ...}``)."""
    path = transcript_path(run_id)
    last_ping = time.monotonic()
    t0 = time.monotonic()
    buf = b""
    while True:
        got = False
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
        except OSError:
            chunk = b""
        if chunk:
            buf += chunk
            offset += len(chunk)
            *lines, buf = buf.split(b"\n")
            for ln in lines:
                if not ln.strip():
                    continue
                try:
                    yield json.loads(ln), offset - len(buf)
                    got = True
                except ValueError:
                    continue
        rec = get(run_id)
        if rec is not None and rec.get("status") in TERMINAL and not chunk:
            yield {"type": "run_end", "id": run_id, "status": rec.get("status"),
                   "final": rec.get("final"), "error": rec.get("error")}, offset
            return
        if timeout_s is not None and time.monotonic() - t0 > timeout_s:
            return
        if not got and time.monotonic() - last_ping >= ping_s:
            last_ping = time.monotonic()
            yield {"type": "ping"}, offset
        time.sleep(poll_s)
