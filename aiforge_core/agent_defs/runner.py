"""Run an agent definition headless through the chat agent loop.

One run = one ``run_chat_agent`` turn with:

* the definition's instructions, inputs substituted, plus an output contract
  when it declares a JSON Schema;
* its :class:`~aiforge_core.agent_defs.policy.RunPolicy` bound (tool
  allowlist at call time, model pin, approvals, fresh starts, token sum);
* no chat session (``session_id=None``): the loop's unattended path, where a
  gated action is auto-approved unless it is dangerous (``refuse_dangerous``)
  or refused outright (``refuse_all``);
* a wall-clock limit (a stop event the loop checks every step, then a hard
  cut-off) and the definition's step cap.

Every event is appended to the run's transcript; the record (status, final,
validated output, tokens, duration) is saved in ``run.json``.
"""
from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

from . import outputs, runs
from .policy import RunPolicy, bound
from .schema import AgentDef, render, resolve_inputs

# Extra seconds after the stop event before the run is cut off mid-step.
_HARD_GRACE_S = 60

_LIVE: dict[str, threading.Event] = {}
_LIVE_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def build_prompt(defn: AgentDef, values: dict, cwd: str) -> str:
    body = render(defn.instructions, values).strip()
    head = (f"[Agent '{defn.name}' — running unattended. No human will answer "
            "questions during this run: do not ask, make the reasonable choice and "
            "state it in your final answer. Work only inside the workspace "
            f"{cwd}. When the work is done, end with a FINAL answer "
            + ("in the format the output contract below gives.]\n\n" if defn.output_schema
               else "that summarises what you did.]\n\n"))
    out = head + body
    if defn.output_schema:
        out += outputs.contract_note(defn.output_schema)
    return out


def policy_for(defn: AgentDef) -> RunPolicy:
    return RunPolicy(allow=defn.tools_allow, deny=tuple(defn.tools_deny),
                     model=defn.model_name,
                     refuse_all_gated=defn.approvals == "refuse_all",
                     max_fresh_starts=defn.max_fresh_starts,
                     max_seconds=defn.max_minutes * 60)


def _default_chat(messages, **kw) -> Iterator[dict]:
    from aiforge_core.runtime.chat_agent import run_chat_agent
    return run_chat_agent(messages, **kw)


def prepare_workspace(defn: AgentDef, run_id: str, cwd: str | None) -> tuple[str, str | None]:
    """``(cwd, worktree_path_or_None)``. An explicit ``cwd`` (evals) wins."""
    if cwd:
        return str(Path(cwd).resolve()), None
    if defn.workspace_repo:
        repo = defn.workspace_repo
        if not Path(repo).is_dir():
            raise RuntimeError(f"workspace.repo does not exist: {repo}")
        if defn.worktree:
            wt = runs.run_dir(run_id) / "worktree"
            wt.parent.mkdir(parents=True, exist_ok=True)
            res = subprocess.run(["git", "-C", repo, "worktree", "add", "--detach", str(wt)],
                                 capture_output=True, text=True, timeout=120)
            if res.returncode != 0:
                raise RuntimeError("git worktree add failed: "
                                   + (res.stderr or res.stdout).strip()[:400])
            return str(wt), str(wt)
        return repo, None
    ws = runs.run_dir(run_id) / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return str(ws), None


def _git(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def worktree_head(wt: str) -> str | None:
    p = _git(["-C", wt, "rev-parse", "HEAD"], timeout=30)
    return (p.stdout.strip() or None) if p is not None and p.returncode == 0 else None


def worktree_is_dirty(wt: str) -> bool:
    """True when the worktree holds uncommitted or untracked changes. A tree
    git cannot read counts as dirty: keeping it is the safe side."""
    if not Path(wt).exists():
        return False
    p = _git(["-C", wt, "status", "--porcelain", "--untracked-files=all"])
    if p is None or p.returncode != 0:
        return True
    return bool(p.stdout.strip())


def run_ref(run_id: str) -> str:
    return f"refs/aiforge/agent-runs/{run_id}"


def cleanup_worktree(repo: str, wt: str, *, run_id: str | None = None,
                     base: str | None = None) -> dict:
    """Remove a run's worktree when it is clean (``git worktree remove`` +
    prune). Returns ``{"removed", "head", "kept_dirty", "ref"}``.

    * A worktree with uncommitted or untracked changes is KEPT (``kept_dirty``)
      so a run's unsaved edits are never thrown away.
    * When the run made commits (``head`` differs from ``base``) and a
      ``run_id`` is given, ``refs/aiforge/agent-runs/<run_id>`` is pointed at
      ``head`` first, so the commits are not garbage-collected."""
    head = worktree_head(wt)
    out = {"removed": False, "head": head, "kept_dirty": False, "ref": None}
    if worktree_is_dirty(wt):
        out["kept_dirty"] = True
        return out
    if head and run_id and head != base:
        ref = run_ref(run_id)
        p = _git(["-C", repo, "update-ref", ref, head], timeout=30)
        if p is not None and p.returncode == 0:
            out["ref"] = ref
        else:
            # Without a ref the commits could be gc'd: keep the tree instead.
            return out
    res = _git(["-C", repo, "worktree", "remove", wt], timeout=120)
    removed = res is not None and res.returncode == 0
    if not removed and Path(wt).exists() and not worktree_is_dirty(wt):
        # git refused (a locked or half-made tree) but nothing is unsaved:
        # drop the files, prune below
        import shutil
        shutil.rmtree(wt, ignore_errors=True)
        removed = not Path(wt).exists()
    _git(["-C", repo, "worktree", "prune"])
    out["removed"] = removed
    return out


def execute(defn: AgentDef, inputs: dict | None = None, *, cwd: str | None = None,
            run_id: str | None = None, trigger: str = "manual",
            chat_fn: Callable[..., Iterator[dict]] | None = None,
            repair_fn: Callable | None = None,
            on_event: Callable[[dict], None] | None = None,
            stop_event: threading.Event | None = None,
            extra: dict | None = None) -> dict:
    """Run ``defn`` to the end in this thread and return its saved record.
    Bad inputs raise :class:`~aiforge_core.agent_defs.schema.DefError` before
    anything is created."""
    values = resolve_inputs(defn, inputs)
    run_id = run_id or runs.new_id(defn.name)
    rd = runs.run_dir(run_id)
    rd.mkdir(parents=True, exist_ok=True)
    stop = stop_event or threading.Event()
    with _LIVE_LOCK:
        _LIVE[run_id] = stop
    t0 = time.monotonic()
    rec: dict = {
        "id": run_id, "agent": defn.name, "source": defn.source, "status": "running",
        "trigger": trigger, "inputs": values, "started_at": _now(), "finished_at": None,
        "duration_s": None, "final": None, "output": None, "output_errors": [],
        "output_repaired": False, "tokens": None, "blocked_tools": [], "error": None,
        "workspace": None, "worktree": None, "events": 0,
        "transcript": str(runs.transcript_path(run_id)),
        "model": {"role": defn.model_role, "name": defn.model_name},
        "limits": {"max_minutes": defn.max_minutes, "max_steps": defn.max_steps,
                   "max_fresh_starts": defn.max_fresh_starts},
    }
    if extra:
        rec.update(extra)
    runs.save(rec)
    timed_out = threading.Event()

    def _expire():
        timed_out.set()
        stop.set()

    timer = threading.Timer(defn.max_minutes * 60, _expire)
    timer.daemon = True
    pol = policy_for(defn)
    final, err, asked = None, None, False
    wt = None
    try:
        work_cwd, wt = prepare_workspace(defn, run_id, cwd)
        rec["workspace"], rec["worktree"] = work_cwd, wt
        if wt:
            rec["worktree_base"] = worktree_head(wt)
        runs.save(rec)
        prompt = build_prompt(defn, values, work_cwd)
        chat = chat_fn or _default_chat
        from aiforge_core.runtime.run_interrupt import bind_stop_event
        timer.start()
        with bound(pol), open(runs.transcript_path(run_id), "a", encoding="utf-8") as fh:
            bind_stop_event(stop)
            runs.append_event(run_id, {"type": "run_start", "id": run_id,
                                       "agent": defn.name, "inputs": values,
                                       "workspace": work_cwd}, fh)
            gen = chat([{"role": "user", "content": prompt}], cwd=work_cwd,
                       role=defn.model_role, max_steps=defn.max_steps,
                       session_id=None, mode=defn.mode)
            try:
                for ev in gen:
                    if not isinstance(ev, dict):
                        continue
                    rec["events"] += 1
                    ev = dict(ev)
                    ev["_t"] = round(time.monotonic() - t0, 1)
                    runs.append_event(run_id, ev, fh)
                    if on_event is not None:
                        try:
                            on_event(ev)
                        except Exception:  # noqa: BLE001 — a listener never stops a run
                            pass
                    et = ev.get("type")
                    if et == "message" and not ev.get("supplementary") \
                            and ev.get("role") != "system":
                        final = ev.get("text") or final
                        asked = bool(ev.get("awaiting_input"))
                    elif et == "error":
                        err = str(ev.get("text") or "error")
                    if (stop.is_set() and time.monotonic() - t0
                            > defn.max_minutes * 60 + _HARD_GRACE_S):
                        err = err or "time limit"
                        break
            finally:
                close = getattr(gen, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass
                bind_stop_event(None)
    except Exception as exc:  # noqa: BLE001 — a crashed run is a failed record
        err = f"{type(exc).__name__}: {exc}"
    finally:
        timer.cancel()
        with _LIVE_LOCK:
            _LIVE.pop(run_id, None)
        if wt and not defn.keep_worktree and defn.workspace_repo:
            # A per-run worktree is scratch space: one left behind per run
            # fills the disk and pins a `git worktree` entry in the repo. A
            # tree with unsaved edits is kept; commits get a ref first.
            res = cleanup_worktree(defn.workspace_repo, wt, run_id=run_id,
                                   base=rec.get("worktree_base"))
            rec["worktree_removed"] = res["removed"]
            rec["worktree_head"] = res["head"]
            if res["ref"]:
                rec["worktree_ref"] = res["ref"]
            if res["kept_dirty"]:
                rec["worktree_kept_dirty"] = True
                rec["worktree_path"] = wt

    rec["final"] = final
    rec["blocked_tools"] = list(pol.blocked)
    tok = pol.tokens
    rec["tokens"] = ({"prompt": tok["prompt"], "completion": tok["completion"],
                      "total": tok["prompt"] + tok["completion"]}
                     if tok["prompt"] or tok["completion"] else None)
    if timed_out.is_set():
        status, err = "timeout", f"time limit of {defn.max_minutes} min reached"
    elif stop.is_set():
        status, err = "stopped", err or "stopped"
    elif err:
        status = "failed"
    elif asked:
        status, err = "needs_input", "the agent stopped to ask a question"
    elif final is None:
        status, err = "failed", "the run ended without a final answer"
    else:
        status = "succeeded"
    if status == "succeeded" and defn.output_schema:
        repair = (repair_fn or outputs.default_repair(defn.model_role)) \
            if defn.output_repair else None
        res = outputs.enforce(final or "", defn.output_schema, repair=repair)
        rec["output"] = res["value"] if res["ok"] else None
        rec["output_errors"] = res["errors"]
        rec["output_repaired"] = res["repaired"]
        if not res["ok"]:
            status, err = "failed", "final answer does not match outputs.schema"
    rec["status"], rec["error"] = status, err
    rec["finished_at"] = _now()
    rec["duration_s"] = round(time.monotonic() - t0, 2)
    runs.save(rec)
    return rec


def start(defn: AgentDef, inputs: dict | None = None, *, trigger: str = "manual",
          **kw) -> str:
    """Validate the inputs, then run in a background thread. Returns the run id
    at once; follow it with :func:`runs.tail` or poll :func:`runs.get`."""
    resolve_inputs(defn, inputs)       # bad inputs fail the call, not the thread
    run_id = runs.new_id(defn.name)
    runs.save({"id": run_id, "agent": defn.name, "source": defn.source,
               "status": "queued", "trigger": trigger, "started_at": _now(),
               "transcript": str(runs.transcript_path(run_id))})
    stop = threading.Event()
    with _LIVE_LOCK:
        _LIVE[run_id] = stop

    def _bg():
        from aiforge_core.runtime.keep_awake import keep_awake
        try:
            with keep_awake(f"agent {defn.name}"):
                execute(defn, inputs, run_id=run_id, trigger=trigger, stop_event=stop, **kw)
        except Exception as exc:  # noqa: BLE001 — the record says what happened
            rec = runs.get(run_id) or {"id": run_id, "agent": defn.name}
            rec.update(status="failed", error=f"{type(exc).__name__}: {exc}",
                       finished_at=_now())
            runs.save(rec)

    threading.Thread(target=_bg, name=f"agent-def-{run_id}", daemon=True).start()
    return run_id


def stop(run_id: str) -> bool:
    with _LIVE_LOCK:
        ev = _LIVE.get(run_id)
    if ev is None:
        return False
    ev.set()
    return True


def is_live(run_id: str) -> bool:
    with _LIVE_LOCK:
        return run_id in _LIVE


__all__ = ["execute", "start", "stop", "is_live", "build_prompt", "policy_for",
           "prepare_workspace", "cleanup_worktree"]
