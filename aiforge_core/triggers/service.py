"""The trigger engine: one poll pass, one webhook delivery, one connection test.

* :func:`tick` — called by the periodic loop every few seconds; polls each
  ACTIVE source whose own interval has elapsed, then brings every linked
  ticket's issue up to date (:mod:`.writeback`).
* :func:`process_webhook` — authenticates a delivery, works out which issue it
  names, and re-reads THAT issue from the tracker (the payload is never
  trusted for content) before running the same handling as a poll.
* :func:`test_connection` — credentials, bot identity, allowlisted projects.

Safety rails, all here: the global ``AIFORGE_TRIGGERS=0`` switch, per-source
enable, the project allowlist, ignoring the bot's own events, and one lock so
a webhook racing a poll cannot double-handle an issue.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone

from aiforge_core.triggers import config, detect, intake, state, writeback
from aiforge_core.triggers.model import SOURCES, ExternalIssue, parse_ts
from aiforge_core.triggers.sources import Source, make

log = logging.getLogger("aiforge.triggers")

_LOCK = threading.RLock()
_BOT_TTL_S = 6 * 3600


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _store():
    from aiforge_core.tickets import store
    return store


def allowed(cfg: dict, project: str) -> bool:
    p = (project or "").strip().strip("/").lower()
    return bool(p) and p in {x.lower() for x in cfg.get("projects") or []}


def resolve_bots(src: Source, cfg: dict, *, refresh: bool = False) -> set[str]:
    """The bot identity: ``bot_user`` plus the token's own account (cached in
    the state file for a few hours — one "who am I" call, not one per pass)."""
    st = state.source(src.name)
    ids = st.get("bot") if isinstance(st.get("bot"), list) else []
    fresh = (time.time() - float(st.get("bot_at") or 0)) < _BOT_TTL_S
    if refresh or not ids or not fresh:
        try:
            r = src.whoami() if src.configured() else {"ok": False}
        except Exception as exc:  # noqa: BLE001
            r = {"ok": False, "error": str(exc)}
        if r.get("ok") and r.get("ids"):
            ids = [str(x) for x in r["ids"]]
            state.patch_source(src.name, {"bot": ids, "bot_at": time.time()})
    src.bot_primary = cfg.get("bot_user") or (ids[0] if ids else "")
    return detect.bot_ids(cfg, ids)


def _baseline(name: str) -> datetime:
    """When this source was first watched — @mentions older than that are
    history, not requests. Persisted on first use."""
    st = state.source(name)
    b = parse_ts(str(st.get("baseline") or ""))
    if b is None:
        b = _now()
        state.patch_source(name, {"baseline": b.isoformat(timespec="seconds")})
    return b


def handle_issue(src: Source, cfg: dict, issue: ExternalIssue, bots: set[str],
                 baseline: "datetime | None") -> dict:
    """Answers, new triggers and writeback for ONE issue. Never raises."""
    if not allowed(cfg, issue.project):
        return {"action": "skipped", "reason": "project not allowlisted",
                "key": issue.key}
    with _LOCK:
        try:
            return _handle_locked(src, cfg, issue, bots, baseline)
        except Exception as exc:  # noqa: BLE001 — one issue must not stop a pass
            log.warning("triggers: %s %s failed: %s", src.name, issue.key, exc)
            return {"action": "error", "key": issue.key, "error": str(exc)}


def _handle_locked(src, cfg, issue, bots, baseline) -> dict:
    store = _store()
    ident = intake.identifier_for(issue)
    t = store.get(ident)
    out: dict = {"action": "noop", "identifier": ident, "key": issue.key}
    if t is not None and writeback.fold_replies(t, issue.comments, bots, cfg):
        out["action"] = "answer"
        t = store.get(ident)
    handled = set(((t.metadata or {}).get("external") or {})
                  .get("handled_comments") or []) if t else set()
    triggers = detect.detect(issue, cfg, bots, baseline=baseline, handled=handled)
    if triggers:
        if t is None:
            out.update(intake.create(src, cfg, issue, triggers, bots))
        else:
            r = intake.follow_up(t, triggers, issue)
            if r["action"] != "noop":
                out.update(r)
    if out["action"] != "noop":
        t = store.get(ident)
    # Only tickets that carry the link back are tracked for writeback (a
    # ticket the old label resolver made has none until a trigger adds it).
    if t is not None and (t.metadata or {}).get("external") \
            and not writeback.finished(t):
        state.link(ident, src.name)
    return out


def _sync_linked(src: Source, cfg: dict, bots: set[str]) -> dict:
    posted = 0
    store = _store()
    for ident, name in state.linked().items():
        if name != src.name:
            continue
        t = store.get(ident)
        if t is None:
            state.unlink(ident)
            continue
        with _LOCK:
            try:
                posted += len(writeback.sync(src, cfg, t, bots))
            except Exception as exc:  # noqa: BLE001
                log.warning("triggers: writeback %s failed: %s", ident, exc)
                continue
            t = store.get(ident)
            if t is not None and writeback.finished(t):
                state.unlink(ident)
    return {"posted": posted}


def poll_source(name: str, *, force: bool = False) -> dict:
    """One pass for one source. ``force`` ignores the interval (Poll now)."""
    if not config.globally_enabled():
        return {"ok": False, "skipped": "AIFORGE_TRIGGERS=0"}
    cfg = config.get(name)
    if not cfg["enabled"]:
        return {"ok": False, "skipped": "disabled"}
    if not cfg["projects"]:
        return {"ok": False, "skipped": "no projects allowlisted"}
    st = state.source(name)
    if not force and time.time() - float(st.get("last_poll") or 0) < cfg["interval_s"]:
        return {"ok": True, "skipped": "not due"}
    src = make(name, cfg)
    started = _now()
    if not src.configured():
        state.patch_source(name, {"last_poll": time.time(),
                                  "last_error": f"{name} credentials not configured"})
        return {"ok": False, "error": f"{name}_not_configured"}
    bots = resolve_bots(src, cfg)
    baseline = _baseline(name)
    since = parse_ts(str(st.get("cursor") or ""))
    issues, err = src.poll(since, bots)
    results = [handle_issue(src, cfg, i, bots, baseline) for i in issues]
    synced = _sync_linked(src, cfg, bots)
    newest = max((d for d in (parse_ts(i.updated) for i in issues) if d), default=None)
    patch: dict = {"last_poll": time.time(), "last_error": err or "",
                   "last_result": {
                       "at": started.isoformat(timespec="seconds"),
                       "scanned": len(issues),
                       "created": sum(r.get("action") == "created" for r in results),
                       "updated": sum(r.get("action") in ("updated", "requeued", "answer")
                                      for r in results),
                       "posted": synced["posted"]}}
    if not err:
        # First pass: "now" (our clock — the overlap absorbs skew). After
        # that: the newest `updated` the tracker reported. A failed pass keeps
        # the old cursor so nothing in the gap is lost.
        cur = since or started
        if newest and newest > cur:
            cur = newest
        patch["cursor"] = cur.isoformat(timespec="seconds")
    state.patch_source(name, patch)
    return {"ok": not err, **patch["last_result"], **({"error": err} if err else {})}


def tick() -> None:
    """The periodic task. Never raises."""
    if not config.globally_enabled():
        return
    for name in SOURCES:
        try:
            if config.active(name):
                poll_source(name)
        except Exception as exc:  # noqa: BLE001
            log.warning("triggers: poll of %s failed: %s", name, exc)
            state.patch_source(name, {"last_poll": time.time(), "last_error": str(exc)[:300]})


# ── webhooks ──────────────────────────────────────────────────────────────
def _spawn(fn, name: str) -> None:
    """Seam: tests run the work inline."""
    from aiforge_core.runtime import background
    if background.spawn(fn, name=name) is None:
        fn()


def process_webhook(name: str, headers: dict, raw: bytes,
                    query: "dict | None" = None) -> "tuple[int, dict]":
    """``(http status, body)`` for one delivery."""
    from aiforge_core.triggers import webhook
    if name not in SOURCES:
        return 404, {"error": "unknown source"}
    if not config.globally_enabled():
        return 503, {"error": "triggers are switched off (AIFORGE_TRIGGERS=0)"}
    cfg = config.get(name)
    if not cfg["enabled"]:
        return 404, {"error": f"{name} triggers are not enabled"}
    if not cfg["webhook_secret"]:
        return 403, {"error": "no webhook secret configured for this source"}
    if not webhook.verify(name, headers, raw, query or {}, cfg["webhook_secret"]):
        return 401, {"error": "bad or missing webhook signature / secret"}
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, ValueError):
        return 400, {"error": "body is not JSON"}
    if not isinstance(payload, dict):
        return 400, {"error": "body is not a JSON object"}
    src = make(name, cfg)
    target = src.webhook_target(headers, payload)
    if target.get("ignore"):
        return 200, {"ignored": target["ignore"]}
    if not allowed(cfg, target.get("project", "")):
        return 200, {"ignored": "project not allowlisted"}
    bots = resolve_bots(src, cfg)
    sender = {str(x).lower() for x in target.get("sender") or []}
    if sender & bots:
        return 200, {"ignored": "event from the bot itself"}
    ref = target["ref"]

    def _work():
        issue = src.fetch(ref)
        if issue is None:
            log.warning("triggers: webhook %s: issue %s unreadable", name, ref)
            return
        if not allowed(cfg, issue.project):
            return
        r = handle_issue(src, cfg, issue, bots, _baseline(name))
        ident = r.get("identifier")
        t = _store().get(ident) if ident else None
        if t is not None:
            with _LOCK:
                writeback.sync(src, cfg, t, bots, comments=issue.comments)

    _spawn(_work, f"triggers-webhook:{name}")
    return 202, {"accepted": True}


# ── settings support ──────────────────────────────────────────────────────
def test_connection(name: str) -> dict:
    cfg = config.get(name)
    src = make(name, cfg)
    if not src.configured():
        return {"ok": False, "error": f"{name}_not_configured",
                "hint": f"set up the {name} credentials first"}
    who = src.whoami()
    if not who.get("ok"):
        return {"ok": False, "error": who.get("error") or "auth failed",
                "detail": who.get("detail")}
    resolve_bots(src, cfg, refresh=True)
    projects = [src.check_project(p) for p in cfg["projects"]]
    bad = [p["project"] for p in projects if not p.get("ok")]
    return {"ok": not bad, "user": who.get("display") or (who.get("ids") or [""])[0],
            "bot": cfg["bot_user"] or who.get("display"), "projects": projects,
            **({"error": "cannot read: " + ", ".join(bad)} if bad else {})}


def status() -> dict:
    out = {}
    for name in SOURCES:
        st = state.source(name)
        out[name] = {"active": config.active(name),
                     "last_poll": st.get("last_poll"),
                     "last_error": st.get("last_error") or "",
                     "last_result": st.get("last_result") or {},
                     "cursor": st.get("cursor") or ""}
    return out


def register_periodic() -> bool:
    """Put :func:`tick` on the periodic loop (every 15s; each source keeps
    its own interval). Not when globally off."""
    if not config.globally_enabled():
        return False
    from aiforge_core.runtime import periodic
    periodic.register("assign-to-agent-triggers", tick, every_s=15, debounce_s=5)
    periodic.start()
    return True


__all__ = ["allowed", "resolve_bots", "handle_issue", "poll_source", "tick",
           "process_webhook", "test_connection", "status", "register_periodic"]
