"""Deploy an agent definition's triggers.

* ``cron`` — one row per expression in the scheduled-jobs store, kind
  ``agent_def`` (``jobs/scheduler._dispatch`` hands it to :func:`fire_job`).
  Re-deploying replaces the agent's rows, so the schedule always matches the
  file.
* ``webhook`` — ``POST /api/agent-defs/{name}/run`` with header
  ``X-AIForge-Agent-Secret``. The secret comes from the env var named in
  ``triggers.webhook.secret_env``; without one, deploy generates a secret and
  keeps it in ``$AIFORGE_CONFIG_DIR/agent_secrets.json`` (mode 0600). It is
  compared in constant time and never stored in the definition file.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import threading
from datetime import datetime
from pathlib import Path

from .schema import AgentDef

log = logging.getLogger("aiforge.agent_defs")

JOB_KIND = "agent_def"
SECRET_HEADER = "X-AIForge-Agent-Secret"
_LOCK = threading.Lock()


# ── webhook secrets ───────────────────────────────────────────────────────

def _secrets_file() -> Path:
    from aiforge_core.config.paths import config_dir
    return config_dir() / "agent_secrets.json"


def _key(defn: AgentDef) -> str:
    return f"{defn.base_dir or '~'}::{defn.name}"


def _load_secrets() -> dict:
    try:
        data = json.loads(_secrets_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_secrets(data: dict) -> None:
    p = _secrets_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def webhook_secret(defn: AgentDef) -> str | None:
    """The configured secret, or None when the webhook is not usable."""
    if defn.webhook is None:
        return None
    env = (defn.webhook or {}).get("secret_env")
    if env:
        val = os.environ.get(env, "")
        return val or None
    return _load_secrets().get(_key(defn)) or None


def ensure_secret(defn: AgentDef, *, rotate: bool = False) -> tuple[str | None, bool]:
    """``(secret, created)``. With ``secret_env`` nothing is generated."""
    if defn.webhook is None:
        return None, False
    if (defn.webhook or {}).get("secret_env"):
        return webhook_secret(defn), False
    with _LOCK:
        data = _load_secrets()
        cur = data.get(_key(defn))
        if cur and not rotate:
            return cur, False
        new = secrets.token_urlsafe(32)
        data[_key(defn)] = new
        _save_secrets(data)
        return new, True


def verify_secret(defn: AgentDef, provided: str | None) -> bool:
    """Constant-time check of a webhook caller's secret."""
    expected = webhook_secret(defn)
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), str(provided).encode("utf-8"))


# ── cron ──────────────────────────────────────────────────────────────────

def _payload(job: dict) -> dict:
    try:
        data = json.loads(job.get("ticket_body") or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def deployed_jobs(defn: AgentDef | None = None) -> list[dict]:
    from aiforge_core.jobs import store
    out = []
    for j in store.list_jobs():
        if (j.get("kind") or "") != JOB_KIND:
            continue
        p = _payload(j)
        if defn is not None and (p.get("agent") != defn.name
                                 or (p.get("repo") or "") != (defn.base_dir or "")):
            continue
        out.append(j)
    return out


def deploy(defn: AgentDef, *, inputs: dict | None = None, rotate_secret: bool = False) -> dict:
    """Register the definition's cron + webhook triggers. Idempotent."""
    from croniter import croniter

    from aiforge_core.jobs import store

    from .schema import resolve_inputs
    values = resolve_inputs(defn, inputs)    # a scheduled run must have its inputs
    removed = 0
    for j in deployed_jobs(defn):
        store.delete(j["id"])
        removed += 1
    jobs = []
    now = datetime.now()
    for expr in defn.cron:
        nxt = croniter(expr, now).get_next(datetime).isoformat(timespec="seconds")
        body = json.dumps({"agent": defn.name, "repo": defn.base_dir or None,
                           "inputs": values, "source": defn.source})
        row = store.create(name=f"agent: {defn.name}", cron=expr,
                           ticket_title=f"Run agent '{defn.name}'", ticket_body=body,
                           next_run_at=nxt, kind=JOB_KIND)
        jobs.append({"id": row["id"], "cron": expr, "next_run_at": nxt})
    secret, created = ensure_secret(defn, rotate=rotate_secret)
    hook = None
    if defn.webhook is not None:
        hook = {"url": f"/api/agent-defs/{defn.name}/run", "header": SECRET_HEADER,
                "secret_env": (defn.webhook or {}).get("secret_env"),
                "configured": bool(secret),
                # Shown once, when generated: it is not printed again.
                "secret": secret if created else None}
    return {"agent": defn.name, "cron_jobs": jobs, "removed_jobs": removed, "webhook": hook}


def undeploy(defn: AgentDef) -> int:
    from aiforge_core.jobs import store
    n = 0
    for j in deployed_jobs(defn):
        store.delete(j["id"])
        n += 1
    return n


def fire_job(job: dict) -> bool:
    """Scheduler hook for a ``agent_def`` row: start the run in the background.
    The slot is already claimed; this never raises."""
    from aiforge_core.jobs import store
    try:
        p = _payload(job)
        from . import runner, schema
        defn = schema.load(str(p.get("agent") or ""), p.get("repo") or None)
        run_id = runner.start(defn, p.get("inputs") or {}, trigger="cron")
        log.info("agent_defs.cron job=%s agent=%s run=%s", job.get("id"), defn.name, run_id)
        store.update(job["id"], last_error=None)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("agent_defs.cron job=%s failed: %s", job.get("id"), exc)
        try:
            store.update(job["id"], last_error=str(exc)[:500])
        except Exception:  # noqa: BLE001
            pass
        return False
    finally:
        try:
            store.clear_run(job["id"], job.get("run_token"))
        except Exception:  # noqa: BLE001
            pass
