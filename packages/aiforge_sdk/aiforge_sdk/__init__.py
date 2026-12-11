"""AIForge SDK — run agents-as-code from Python.

    from aiforge_sdk import AIForge

    af = AIForge("http://127.0.0.1:8799", token=None)
    run = af.agents.run("add-function", {"name": "slugify"}, repo="/work/myrepo")
    for ev in run.events():          # live chat-loop events (SSE)
        if ev["type"] == "tool":
            print(ev["name"])
    rec = run.wait()                 # the final record
    print(rec["status"], rec["final"], rec.get("output"))

    report = af.agents.eval("add-function", repeat=3, repo="/work/myrepo").wait()
    print(report["pass_rate"])

Only depends on httpx. Pass ``client=`` to reuse an ``httpx.Client`` (a FastAPI
``TestClient`` works too).
"""
from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

import httpx

__all__ = ["AIForge", "AIForgeError", "Run", "Eval", "TERMINAL"]
__version__ = "0.1.0"

TERMINAL = frozenset({"succeeded", "failed", "stopped", "timeout", "needs_input"})
SECRET_HEADER = "X-AIForge-Agent-Secret"


class AIForgeError(RuntimeError):
    def __init__(self, status: int, detail: Any):
        self.status = status
        self.detail = detail
        super().__init__(f"{status}: {detail}")


class AIForge:
    def __init__(self, base_url: str = "http://127.0.0.1:8799", token: str | None = None,
                 *, timeout: float = 60.0, client: httpx.Client | None = None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if client is not None:
            client.headers.update(headers)
            self._http = client
            self._own = False
        else:
            self._http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout,
                                      headers=headers)
            self._own = True
        self.agents = Agents(self)

    def close(self) -> None:
        if self._own:
            self._http.close()

    def __enter__(self) -> AIForge:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _call(self, method: str, path: str, **kw) -> Any:
        r = self._http.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise AIForgeError(r.status_code, detail)
        return r.json() if r.content else {}

    def _stream(self, path: str, params: dict | None = None) -> Iterator[dict]:
        with self._http.stream("GET", path, params=params,
                               headers={"Accept": "text/event-stream"},
                               timeout=httpx.Timeout(15.0, read=130.0)) as r:
            if r.status_code >= 400:
                r.read()
                raise AIForgeError(r.status_code, r.text)
            for line in r.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    yield ev


class Agents:
    def __init__(self, af: AIForge):
        self._af = af

    def list(self, repo: str | None = None) -> list[dict]:
        return self._af._call("GET", "/api/agent-defs", params=_p(repo=repo))["agents"]

    def get(self, name: str, repo: str | None = None) -> dict:
        return self._af._call("GET", f"/api/agent-defs/{name}", params=_p(repo=repo))

    def validate(self, names: list[str] | None = None, *, repo: str | None = None,
                 yaml: str | None = None) -> dict:
        return self._af._call("POST", "/api/agent-defs/validate",
                              json={"repo": repo, "names": names, "yaml": yaml})

    def run(self, name: str, inputs: dict | None = None, *, repo: str | None = None,
            secret: str | None = None) -> Run:
        """Start a run. ``secret`` makes it a webhook-triggered run."""
        headers = {SECRET_HEADER: secret} if secret else None
        res = self._af._call("POST", f"/api/agent-defs/{name}/run",
                             json={"repo": repo, "inputs": inputs or {}}, headers=headers)
        return Run(self._af, res["run_id"])

    def runs(self, agent: str | None = None) -> list[dict]:
        return self._af._call("GET", "/api/agent-defs/runs", params=_p(agent=agent))["runs"]

    def eval(self, name: str, *, repo: str | None = None, repeat: int | None = None,
             threshold: float | None = None, cases: list[str] | None = None) -> Eval:
        body = {"repo": repo, "repeat": repeat, "threshold": threshold, "cases": cases}
        res = self._af._call("POST", f"/api/agent-defs/{name}/eval",
                             json={k: v for k, v in body.items() if v is not None})
        return Eval(self._af, res["eval_id"])

    def deploy(self, name: str, inputs: dict | None = None, *, repo: str | None = None,
               rotate_secret: bool = False) -> dict:
        return self._af._call("POST", f"/api/agent-defs/{name}/deploy",
                              json={"repo": repo, "inputs": inputs or {},
                                    "rotate_secret": rotate_secret})


class Run:
    def __init__(self, af: AIForge, run_id: str):
        self._af = af
        self.id = run_id
        self.record: dict = {}

    def __repr__(self) -> str:
        return f"Run({self.id!r}, status={self.status!r})"

    @property
    def status(self) -> str | None:
        return self.record.get("status")

    def refresh(self) -> dict:
        self.record = self._af._call("GET", f"/api/agent-defs/runs/{self.id}")
        return self.record

    def events(self, offset: int = 0) -> Iterator[dict]:
        """The run's events as they happen (pings skipped), ending with
        ``{"type": "run_end", ...}``."""
        for ev in self._af._stream(f"/api/agent-defs/runs/{self.id}/events",
                                   params={"offset": offset}):
            if ev.get("type") in ("ping", "done"):
                continue
            yield ev

    def wait(self, timeout: float | None = None, poll: float = 1.0) -> dict:
        t0 = time.monotonic()
        while True:
            rec = self.refresh()
            if rec.get("status") in TERMINAL:
                return rec
            if timeout is not None and time.monotonic() - t0 > timeout:
                raise TimeoutError(f"run {self.id} still {rec.get('status')}")
            time.sleep(poll)

    def stop(self) -> bool:
        return bool(self._af._call("POST", f"/api/agent-defs/runs/{self.id}/stop")
                    .get("stopped"))


class Eval:
    def __init__(self, af: AIForge, eval_id: str):
        self._af = af
        self.id = eval_id
        self.state: dict = {}

    def refresh(self) -> dict:
        self.state = self._af._call("GET", f"/api/agent-defs/evals/{self.id}")
        return self.state

    def wait(self, timeout: float | None = None, poll: float = 2.0) -> dict:
        """The report once the evals finish (raises on a crashed eval)."""
        t0 = time.monotonic()
        while True:
            st = self.refresh()
            if st.get("status") != "running":
                if st.get("status") == "error":
                    raise AIForgeError(500, st.get("error"))
                return st.get("report") or {}
            if timeout is not None and time.monotonic() - t0 > timeout:
                raise TimeoutError(f"eval {self.id} still running")
            time.sleep(poll)


def _p(**kw) -> dict:
    return {k: v for k, v in kw.items() if v is not None}
