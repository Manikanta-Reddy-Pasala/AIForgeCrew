"""Headless Playwright browser tool for the Doer agent (OH parity sub #2).

Single entry point :func:`browse` with a ``command`` dispatcher mirroring the
:mod:`editor` shape. One Playwright ``BrowserContext`` per ADK run, lazily
created and destroyed by :func:`destroy_context`.

Soft-error contract everywhere. Playwright is an optional dependency: when
absent, every call returns ``{ok: False, error: "playwright_missing"}`` so the
agent loop survives on dev boxes without the install.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
import threading
from typing import Any

from ._browser_cmds import (  # noqa: F401  # re-exported
    _BROWSE_COMMANDS,
    _LOAD_STATES,
    _NON_EMPTY_ARGS,
    _click,
    _console_cmd,
    _extract_text,
    _fill,
    _goto,
    _key_press,
    _missing,
    _mouse_click,
    _screenshot,
    _scroll,
    _type_text,
    _viewport,
    _wait_for,
    screenshot_bytes,
)
from ._trace import emit

log = logging.getLogger("aiforge.tools.browser")

# Run the browser context belongs to. The Doer FunctionTool wrapper omits
# ``_run_id``, so fall back to a contextvar the runner sets, then a STABLE
# "default" — a fresh uuid per call created a new BrowserContext each command
# (breaking goto→extract flows) and leaked it (destroy keys on session id).
_RUN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "browser_run_id", default=None)

# Hosts an in-process caller vouches for, for the duration of ITS call — the
# dev server ``ui_check`` just started, which no allowlist could name in
# advance. A ContextVar rather than a mutated env var because the API serves
# concurrent chats in threads: an env write is process-global, so one chat
# would grant (and later revoke) a host out from under another. Same reasoning
# as aiforge_core/runtime/request_context.
_EXTRA_ALLOW: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "browser_extra_allow", default=())


def set_run_id(run_id: str | None) -> None:
    _RUN_ID.set(run_id)


def _effective_run_id(explicit: str | None) -> str:
    return explicit or _RUN_ID.get() or "default"


# The same grants, keyed by run, for the request guard and the egress proxy:
# they run in Playwright callbacks and proxy threads, where the caller's
# ContextVar is not visible (checked live). Added and removed together with the
# ContextVar grant, so a vouch still dies with the call that made it.
_vouched: dict[str, list[str]] = {}
_vouched_lock = threading.Lock()


def allow_hosts(hosts, run_id: str | None = None):
    """Vouch for ``hosts`` (any iterable of names) in the current context.
    Returns a token — reset it in a ``finally`` so the grant dies with the
    call."""
    clean = tuple(h.strip().lower() for h in hosts if h and h.strip())
    rid = _effective_run_id(run_id)
    with _vouched_lock:
        _vouched.setdefault(rid, []).extend(clean)
    return (_EXTRA_ALLOW.set(_EXTRA_ALLOW.get() + clean), rid, clean)


def reset_allow(token) -> None:
    import contextlib
    if isinstance(token, tuple) and len(token) == 3:
        token, rid, clean = token
        with _vouched_lock:
            hosts = _vouched.get(rid, [])
            for h in clean:
                with contextlib.suppress(ValueError):
                    hosts.remove(h)
            if not hosts:
                _vouched.pop(rid, None)
    with contextlib.suppress(ValueError, LookupError):  # token from elsewhere
        _EXTRA_ALLOW.reset(token)

_SCREENSHOT_CAP_BYTES = 256 * 1024
_TEXT_CAP_BYTES = 32 * 1024

# Page-level diagnostics (console messages, uncaught JS errors, failed
# requests) per run. A UI bug usually announces itself HERE rather than in the
# DOM — a 404 on a JS chunk, a hydration mismatch, a thrown render error — so
# the listeners are attached at context-creation time, BEFORE the first goto.
# Attaching them later would miss every error the page threw while loading,
# which is precisely the class of failure this exists to catch.
_CONSOLE_RING = 200          # entries kept per run; oldest dropped
_CONSOLE_TEXT_CAP = 500      # per-entry text cap
_console: dict[str, list[dict[str, Any]]] = {}

# Browser-initiated cancellations, not page defects.
_ABORTED_RE = re.compile(r"(?i)ERR_ABORTED|ERR_CANCELED|ERR_CANCELLED"
                         r"|net::ERR_BLOCKED_BY_CLIENT")

# Schemes that never leave the browser process.
_INPROCESS_SCHEMES = ("data:", "blob:", "about:")

# Module-level Playwright instances, keyed by ADK run_id.
_contexts: dict[str, Any] = {}
_proxies: dict[str, Any] = {}       # run_id -> EgressProxy for that context
_pw_handle: Any = None
_browser: Any = None


def _playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


def _matches_operator_allowlist(host: str, raw: str) -> bool:
    """Exact-or-subdomain match of ``host`` against the operator's list.

    Matched against the HOSTNAME, never ``re.search`` over the whole URL —
    that let ``http://169.254.169.254/#github.com`` match a ``github.com``
    entry (SSRF to cloud IMDS via a fragment). A host the operator EXPLICITLY
    allowlisted is trusted even if it is a LAN/loopback dev server; that is
    the intended use of the browser tool.
    """
    for pattern in raw.split(","):
        pattern = pattern.strip().lower()
        if not pattern:
            continue
        if host == pattern or host.endswith("." + pattern):
            return True
    return False


def _is_local_host(host: str) -> bool:
    """Delegates to net.egress so there is ONE definition of "not egress".
    Kept as a name here because the tests and the allowlist logic both use it;
    two copies of this rule is how they drift and one becomes the hole."""
    from aiforge_core.net import egress as _egress
    return _egress.is_local_host(host)


def _open_browsing_ok(url: str) -> bool:
    """With no operator allowlist, browsing is off unless the operator opts in
    via ``AIFORGE_ALLOW_WEB_FETCH`` — and even then the target is SSRF-guarded
    so a model-chosen URL cannot pivot to cloud metadata or a private LAN host.
    A pure DNS failure falls through to the browser, which will simply fail to
    connect: it cannot be an SSRF target.
    """
    from aiforge_core.net import egress as _egress
    if not _egress.fetch_allowed():
        return False
    from aiforge_core.net.ssl import SSRFBlocked, guard_public_url
    try:
        guard_public_url(url)
    except SSRFBlocked as exc:
        return exc.kind == "dns"
    return True


def _allowlist_ok(url: str) -> bool:
    from urllib.parse import urlsplit

    from aiforge_core.net import egress as _egress

    host = (urlsplit(url).hostname or "").lower()
    # A host the current call vouched for (its own dev server) — checked before
    # the operator allowlist and never persisted anywhere. Loopback work
    # (ui_check, a local dev server) is NOT web egress and stays available even
    # under the lockdown; that is the whole point of vouching.
    if host and host in _EXTRA_ALLOW.get():
        return True
    # A search engine is refused here too: web search was removed, and driving
    # one through a headless browser is the same capability with more steps.
    if _egress.looks_like_search(url):
        return False
    # Loopback is not egress, whatever the switches say and whether or not the
    # operator keeps an allowlist. Checked BEFORE the allowlist branch: an
    # operator who locks the box down and clears the browser allowlist (the
    # natural thing to do) would otherwise lose ui_check against their own dev
    # server — a control doing something nobody asked it to do.
    if _is_local_host(host):
        return True
    # The EGRESS allowlist applies here too. Before the list defaulted to deny
    # this was moot — everything was allowed, so browse and web_fetch agreed.
    # Now they would disagree, and browse is the widest page tool in the system:
    # web_fetch would refuse attacker.example while browse drove a real page
    # there. An operator's browser allowlist narrows further; it cannot widen.
    if not _egress.host_allowed(url):
        return False
    raw = os.environ.get("AIFORGE_BROWSER_ALLOWLIST", "").strip()
    if raw:
        # An explicit operator allowlist IS the permission for those hosts —
        # naming a host is a deliberate act, unlike a model-chosen URL, so it is
        # not second-guessed by AIFORGE_ALLOW_WEB_FETCH. The HARD-off is
        # different: it means this box must not talk out at all, and it wins
        # over every allowlist.
        if _egress.hard_off():
            return False
        if _matches_operator_allowlist(host, raw):
            return True
        # "Allow all outbound hosts" (Settings / AIFORGE_EGRESS_ALLOW_ALL) is
        # the admin opening every PUBLIC host, and it outranks this list:
        # run.sh sets it to "127.0.0.1,localhost" by default, which kept
        # `browse` on this machine with the switch on. The open path still
        # SSRF-guards (no metadata, no private LAN by a public-looking name).
        if _every_host_allowed():
            return _open_browsing_ok(url)
        return False
    return _open_browsing_ok(url)


def _every_host_allowed() -> bool:
    try:
        from aiforge_core.config.egress_hosts import allow_all
        return bool(allow_all())
    except Exception:  # noqa: BLE001 — fail closed: the narrower list decides
        return False


def _record(run_id: str, entry: dict[str, Any]) -> None:
    """Append one diagnostic entry, oldest-out at :data:`_CONSOLE_RING`.

    Never raises: this runs inside a Playwright event callback, where an
    exception would surface on an unrelated later call.
    """
    try:
        buf = _console.setdefault(run_id, [])
        text = str(entry.get("text") or "")[:_CONSOLE_TEXT_CAP]
        entry["text"] = text
        buf.append(entry)
        if len(buf) > _CONSOLE_RING:
            del buf[:len(buf) - _CONSOLE_RING]
    except Exception:  # noqa: BLE001 — diagnostics must never break a page
        pass


def _attach_listeners(page: Any, run_id: str) -> None:
    """Wire console / pageerror / requestfailed into the run's ring buffer."""
    def _on_console(msg: Any) -> None:
        try:
            kind = msg.type
        except Exception:  # noqa: BLE001
            kind = "log"
        _record(run_id, {"kind": "console", "level": str(kind),
                         "text": str(getattr(msg, "text", "") or "")})

    def _on_pageerror(err: Any) -> None:
        _record(run_id, {"kind": "pageerror", "level": "error",
                         "text": str(err)})

    def _on_requestfailed(req: Any) -> None:
        try:
            failure = req.failure
        except Exception:  # noqa: BLE001
            failure = ""
        text = str(failure or "request failed")
        # A request the BROWSER cancelled — navigating away, an HMR socket torn
        # down at page close — is routine, not a defect. Levelling it "error"
        # would spend the agent's two fix rounds chasing a phantom.
        level = "info" if _ABORTED_RE.search(text) else "error"
        _record(run_id, {"kind": "requestfailed", "level": level,
                         "url": str(getattr(req, "url", ""))[:300],
                         "text": text})

    for event, handler in (("console", _on_console),
                           ("pageerror", _on_pageerror),
                           ("requestfailed", _on_requestfailed)):
        try:
            page.on(event, handler)
        except Exception:  # noqa: BLE001 — a driver without the event
            continue


def _request_ok(run_id: str, url: str) -> bool:
    """May the page itself reach ``url``? Same rule as ``goto``."""
    from urllib.parse import urlsplit

    if url.startswith(_INPROCESS_SCHEMES):
        return True
    host = (urlsplit(url).hostname or "").lower()
    with _vouched_lock:
        if host and host in _vouched.get(run_id, ()):
            return True
    try:
        return _allowlist_ok(url)
    except Exception:  # noqa: BLE001 — fail closed
        return False


def _record_blocked(run_id: str, url: str, what: str) -> None:
    # A proxy thread can finish after destroy_context; recording then would
    # bring the run's buffer back to life.
    if run_id not in _console:
        return
    _record(run_id, {"kind": "blocked", "level": "warning",
                     "url": url[:300],
                     "text": f"{what} blocked: host not local or allowlisted"})


def _proxy_allows(run_id: str, host: str, port: int) -> bool:
    netloc = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return _request_ok(run_id, f"https://{netloc}/")


def _start_proxy(run_id: str) -> Any:
    """This run's egress proxy. It is the guard: every non-loopback connection
    the page makes (redirect hops, workers, WebSockets, preconnects) is decided
    there. A Playwright ``route`` guard was tried first and dropped — it sees
    only a redirect's first hop, its sync callbacks stall page requests between
    tool calls, and interception turns the HTTP cache off."""
    from ._egress_proxy import EgressProxy
    proxy = EgressProxy(
        allow=lambda host, port: _proxy_allows(run_id, host, port),
        on_block=lambda url: _record_blocked(run_id, url, "connection"))
    proxy.start()
    return proxy


def drain_console(run_id: str | None = None, *, clear: bool = True,
                  errors_only: bool = False) -> list[dict[str, Any]]:
    """Return the diagnostics collected for ``run_id`` (and clear them by
    default, so a second page-load reports only its OWN errors)."""
    rid = _effective_run_id(run_id)
    buf = _console.get(rid) or []
    out = [e for e in buf if not errors_only or e.get("level") == "error"]
    if clear:
        _console[rid] = []
    return out


def _teardown_globals() -> None:
    """Close + null the shared browser/playwright handles (best-effort)."""
    global _pw_handle, _browser
    # Every context dies with the browser, so every proxy goes too.
    for proxy in list(_proxies.values()):
        with contextlib.suppress(Exception):
            proxy.stop()
    _proxies.clear()
    if _browser is not None:
        try:
            _browser.close()
        except Exception:  # noqa: BLE001
            pass
        _browser = None
    if _pw_handle is not None:
        try:
            _pw_handle.stop()
        except Exception:  # noqa: BLE001
            pass
        _pw_handle = None


# Playwright's own wording when the PACKAGE is installed but its browser build
# is not — the state a fresh sandbox is in, since the image ships the package
# and not the ~150MB Chromium download.
_BROWSER_MISSING_HINTS = ("executable doesn't exist", "playwright install",
                          "browsertype.launch", "please run the following")


def _browser_install_allowed() -> bool:
    """Same switch ensure_runtime uses, same default (on)."""
    return os.environ.get("AIFORGE_ALLOW_INSTALL", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _install_chromium() -> str:
    """Download the Chromium build Playwright drives. ``""`` on success.

    The sandbox is a disposable box the agent is expected to fit out for the
    task — a missing browser is a thing to install, not a dead end. Without
    this the first ui_check on a fresh box died on "Executable doesn't exist"
    and the agent had no way to get past it.
    """
    import subprocess
    import sys
    try:
        p = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            return ((p.stderr or p.stdout or "").strip()[-200:]
                    or f"playwright install exited {p.returncode}")
    except Exception as exc:  # noqa: BLE001
        return str(exc)[:200]
    # The shared libraries Chromium links against (libnss3, libatk…) are a
    # separate step and need root; best-effort, because the image may already
    # carry them and a refusal here should not sink a working download.
    import shutil as _shutil
    if _shutil.which("sudo"):
        with contextlib.suppress(Exception):
            subprocess.run(["sudo", "-n", sys.executable, "-m", "playwright",
                            "install-deps", "chromium"],
                           capture_output=True, text=True, timeout=1800)
    return ""


# Contexts set their own proxy (the run's egress proxy); the launch-level one is
# a placeholder Chromium on Windows needs before per-context proxies work.
# WebRTC may only use proxied connections, and Chromium itself resolves nothing
# but localhost names — every other name is resolved by the proxy, after the
# allowlist said yes, so no lookup leaks the host either.
_LAUNCH = {
    "headless": True,
    "proxy": {"server": "http://per-context"},
    "args": ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
             # 127.0.0.1 is excluded or Chromium cannot reach the proxy itself.
             "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, "
             "EXCLUDE *.localhost, EXCLUDE 127.0.0.1, EXCLUDE [::1]"],
}


def _launch_chromium(pw: Any) -> Any:
    """Headless Chromium, installing the browser build ONCE if it is missing."""
    try:
        return pw.chromium.launch(**_LAUNCH)
    except Exception as exc:  # noqa: BLE001 — decide then re-raise or retry
        msg = str(exc).lower()
        if not (_browser_install_allowed()
                and any(h in msg for h in _BROWSER_MISSING_HINTS)):
            raise
        log.info("browser: chromium build missing — installing it once")
        err = _install_chromium()
        if err:
            raise RuntimeError(f"chromium install failed: {err}") from exc
        return pw.chromium.launch(**_LAUNCH)


def _get_context(run_id: str) -> Any:
    """Lazy-create the per-run BrowserContext. Returns the context or raises."""
    global _pw_handle, _browser
    if run_id in _contexts:
        return _contexts[run_id]
    from playwright.sync_api import sync_playwright
    # On ANY partial-init failure, tear down + null the shared handles so a
    # half-launched browser doesn't leak its driver subprocess and poison
    # every later call (which would reuse the dead _browser forever).
    try:
        if _pw_handle is None:
            _pw_handle = sync_playwright().start()
        if _browser is None:
            _browser = _launch_chromium(_pw_handle)
        # Every non-loopback connection goes through this run's egress proxy.
        # Service workers are blocked: a page should not keep code running
        # (and fetching) after the agent has looked at it.
        proxy = _proxies.get(run_id) or _start_proxy(run_id)
        _proxies[run_id] = proxy
        # Saved logins (opt-in, Settings → Browser): yesterday's cookies.
        from . import browser_logins
        saved = browser_logins.load_state()
        ctx = _browser.new_context(
            service_workers="block",
            proxy={"server": f"http://127.0.0.1:{proxy.port}",
                   "username": proxy.username, "password": proxy.password},
            **({"storage_state": saved} if saved else {}))
        _console[run_id] = []
        page = ctx.new_page()
        _attach_listeners(page, run_id)
    except Exception:
        _console.pop(run_id, None)
        stale = _proxies.pop(run_id, None)
        if stale is not None:
            with contextlib.suppress(Exception):
                stale.stop()
        _teardown_globals()
        raise
    _contexts[run_id] = (ctx, page)
    emit("Browse", {"action": "context_created", "run_id": run_id})
    return _contexts[run_id]


def destroy_context(run_id: str) -> None:
    """Close BrowserContext + cleanup global handles when last run is gone."""
    _console.pop(run_id, None)
    proxy = _proxies.pop(run_id, None)
    if proxy is not None:
        with contextlib.suppress(Exception):
            proxy.stop()
    pair = _contexts.pop(run_id, None)
    if pair is not None:
        ctx, _page = pair
        from . import browser_logins
        browser_logins.save_from(ctx)       # no-op unless saved logins are on
        try:
            ctx.close()
        except Exception:  # noqa: BLE001 — best-effort cleanup
            pass
        emit("Browse", {"action": "context_destroyed", "run_id": run_id})
    # Tear down the shared browser whenever no contexts remain — even if this
    # run never successfully created one (a partial-init failure would
    # otherwise leave the launched browser/driver running forever).
    if not _contexts:
        _teardown_globals()


# NOSONAR (S107) — this signature IS the tool schema. ADK derives the
# JSON schema the model sees from these parameter names and types; a
# params object or **kwargs here would hand the model an opaque blob
# and it would stop being able to call the tool correctly.
def browse(
    command: str,  # NOSONAR
    *,
    url: str | None = None,
    path: str | None = None,
    selector: str | None = None,
    text: str | None = None,
    x: int | None = None,
    y: int | None = None,
    button: str | None = None,
    key: str | None = None,
    dx: int | None = None,
    dy: int | None = None,
    width: int | None = None,
    height: int | None = None,
    state: str | None = None,
    ms: int | None = None,
    full_page: bool | None = None,
    clear: bool | None = None,
    errors_only: bool | None = None,
    _run_id: str | None = None,
) -> dict[str, Any]:
    """OpenHands-parity browser dispatcher.

    Commands: ``goto``, ``screenshot`` (path/full_page), ``click``, ``fill``,
    ``extract_text``, ``mouse_click`` (x/y/button), ``key_press`` (key),
    ``type`` (text), ``scroll`` (dx/dy), ``viewport`` (width/height),
    ``wait_for`` (selector | state | ms), ``console`` (clear/errors_only),
    ``close``. Soft-error contract.
    """
    if not _playwright_available():
        return {"ok": False, "error": "playwright_missing",
                "hint": "pip install playwright && playwright install chromium"}
    _run_id = _effective_run_id(_run_id)
    if command == "close":
        destroy_context(_run_id)
        return {"ok": True}
    if command == "console":
        # Reads the buffer only — deliberately does NOT create a context, so
        # asking for diagnostics can never launch a browser.
        return _console_cmd(_run_id, True if clear is None else bool(clear),
                            bool(errors_only))
    spec = _BROWSE_COMMANDS.get(command)
    if spec is None:
        return {"ok": False, "error": "unknown_command", "command": command}
    required, code, handler = spec
    args = {"url": url, "path": path, "selector": selector, "text": text,
            "x": x, "y": y, "button": button, "key": key, "dx": dx, "dy": dy,
            "width": width, "height": height, "state": state, "ms": ms,
            "full_page": full_page}
    missing = _missing(args, required, code)
    if missing:
        return {"ok": False, "error": missing}
    # Refuse a disallowed URL BEFORE launching anything. The check also lives
    # in _goto (other callers reach it directly), but doing it only there meant
    # a refused URL still paid for — and leaked — a whole headless Chromium.
    if command == "goto" and not _allowlist_ok(str(url or "")):
        return {"ok": False, "error": "url_not_in_allowlist", "url": url}
    try:
        _ctx, page = _get_context(_run_id)
    except Exception as exc:  # noqa: BLE001 — install/launch failures
        return {"ok": False, "error": "browser_launch_failed",
                "detail": str(exc)[:300]}
    try:
        out = handler(page, args)
    except Exception as exc:  # noqa: BLE001
        emit("Browse", {"action": "error", "command": command,
                        "error": str(exc)[:300]})
        return {"ok": False, "error": "browser_op_failed",
                "command": command, "detail": str(exc)[:300]}
    # Keep a login as soon as it happens (a run can end without "close").
    if command in ("goto", "click", "mouse_click", "key_press", "fill", "type"):
        from . import browser_logins
        browser_logins.save_from(_ctx)
    return out
