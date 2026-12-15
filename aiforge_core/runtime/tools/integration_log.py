"""Connection log for integration calls (Jira, Confluence, GitLab, SonarQube,
Black Duck): one line per request, so "it says 404 / 401 / timeout" can be
diagnosed from the screen without a debugger.

Each entry: time, integration, method, URL (query trimmed), auth KIND (never
the token), proxy used, TLS mode, status, elapsed ms, final URL after
redirects, and on failure the error, the server's first 300 body chars and
any Atlassian denial header.

Written to the ``aiforge.integrations`` logger (stdout / journald like every
other line) AND to ``$AIFORGE_CONFIG_DIR/logs/integrations.log`` (rotating,
1 MB × 3). :func:`tail` serves the newest entries to Settings → Integrations
→ Connection log. ``AIFORGE_INTEGRATION_LOG=0`` turns the file off.

Never logged: Authorization / PRIVATE-TOKEN values, request bodies, cookies.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import ssl
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("aiforge.integrations")

_LOCK = threading.Lock()
_HANDLER: "logging.Handler | None" = None
_HANDLER_PATH = ""
_FILE_LOG = logging.getLogger("aiforge.integrations.file")
_FILE_LOG.propagate = False
_FILE_LOG.setLevel(logging.INFO)
_MAX_BYTES = 1_000_000
_BACKUPS = 3
_QUERY_CAP = 200


def _enabled() -> bool:
    return (os.environ.get("AIFORGE_INTEGRATION_LOG") or "1").strip().lower() \
        not in ("0", "false", "no", "off")


def path() -> Path:
    from aiforge_core.config.paths import config_dir
    return Path(str(config_dir())) / "logs" / "integrations.log"


def _file_logger() -> "logging.Logger | None":
    """The rotating-file logger for the CURRENT config dir (tests and the
    live app may switch it)."""
    global _HANDLER, _HANDLER_PATH
    if not _enabled():
        return None
    p = path()
    with _LOCK:
        if _HANDLER is None or _HANDLER_PATH != str(p):
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                h = logging.handlers.RotatingFileHandler(
                    p, maxBytes=_MAX_BYTES, backupCount=_BACKUPS, encoding="utf-8")
                h.setFormatter(logging.Formatter("%(message)s"))
            except OSError:
                return None
            if _HANDLER is not None:
                _FILE_LOG.removeHandler(_HANDLER)
                try:
                    _HANDLER.close()
                except Exception:  # noqa: BLE001
                    pass
            _FILE_LOG.addHandler(h)
            _HANDLER, _HANDLER_PATH = h, str(p)
    return _FILE_LOG


def safe_url(url: str) -> str:
    """URL with the query trimmed and any ``token=`` / ``password=`` style
    parameter value masked."""
    try:
        sp = urllib.parse.urlsplit(url)
    except ValueError:
        return str(url)[:300]
    q = sp.query
    if q:
        parts = []
        for k, v in urllib.parse.parse_qsl(q, keep_blank_values=True):
            if any(s in k.lower() for s in ("token", "password", "secret", "key", "auth")):
                v = "***"
            parts.append(f"{k}={v}")
        q = "&".join(parts)
        if len(q) > _QUERY_CAP:
            q = q[:_QUERY_CAP] + "…"
    netloc = sp.hostname or ""
    if sp.port:
        netloc += f":{sp.port}"
    return urllib.parse.urlunsplit((sp.scheme, netloc, sp.path, q, ""))


def auth_kind(headers: dict) -> str:
    """Which credential the request carries — the KIND only."""
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    a = h.get("authorization", "")
    if a:
        return a.split(" ", 1)[0] or "authorization"
    if "private-token" in h:
        return "PRIVATE-TOKEN"
    return "none"


def proxy_for(url: str) -> str:
    try:
        sp = urllib.parse.urlsplit(url)
        px = urllib.request.getproxies().get(sp.scheme or "https") or ""
        if px and sp.hostname and not urllib.request.proxy_bypass(sp.hostname):
            return px
    except Exception:  # noqa: BLE001
        pass
    return ""


def tls_mode(url: str, context) -> str:
    if not str(url).lower().startswith("https"):
        return "plain-http"
    if context is None:
        return "verify(default)"
    if isinstance(context, ssl.SSLContext) and context.verify_mode == ssl.CERT_NONE:
        return "NO-VERIFY"
    return "verify(custom CA/pinned)"


_ENV_BASE = {"jira": "JIRA_BASE_URL", "confluence": "CONFLUENCE_BASE_URL",
             "gitlab": "GITLAB_BASE_URL", "sonar": "SONAR_BASE_URL",
             "blackduck": "BLACKDUCK_BASE_URL"}


def integration_of(url: str) -> str:
    """The integration whose Base URL is the longest prefix of ``url`` (two
    integrations may share a host: /jira and /confluence); else by host."""
    best, best_len = "", -1
    try:
        from aiforge_core.config import integrations
        for name, env in _ENV_BASE.items():
            stored = integrations.get(name) or {}
            base = (os.environ.get(env) or stored.get("base_url") or "").rstrip("/")
            if base and str(url).startswith(base) and len(base) > best_len:
                best, best_len = name, len(base)
    except Exception:  # noqa: BLE001
        pass
    if best:
        return best
    try:
        from aiforge_core.net import tls
        return tls.scope_for_url(url) or "?"
    except Exception:  # noqa: BLE001
        return "?"


def record(*, method: str, url: str, headers: dict, context, started: float,
           status: "int | None" = None, error: str = "", detail: str = "",
           final_url: str = "", denied: str = "") -> dict:
    """Log one integration request. Never raises."""
    try:
        ok = not error and (status is None or status < 400)
        entry = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "integration": integration_of(url),
            "method": method.upper(), "url": safe_url(url),
            "auth": auth_kind(headers), "proxy": proxy_for(url) or "none",
            "tls": tls_mode(url, context), "status": status,
            "ms": int((time.monotonic() - started) * 1000), "ok": ok,
        }
        if final_url and safe_url(final_url) != entry["url"]:
            entry["redirected_to"] = safe_url(final_url)
        if error:
            entry["error"] = str(error)[:300]
        if detail and not ok:
            entry["body"] = " ".join(str(detail).split())[:300]
        if denied:
            entry["denied"] = str(denied)[:200]
        line = (f"{entry['integration']} {entry['method']} {entry['url']} → "
                f"{status if status is not None else '-'} {entry['ms']}ms "
                f"auth={entry['auth']} proxy={entry['proxy']} tls={entry['tls']}"
                + (f" redirected_to={entry['redirected_to']}" if "redirected_to" in entry else "")
                + (f" error={entry['error']!r}" if error else "")
                + (f" body={entry['body']!r}" if "body" in entry else ""))
        (log.info if ok else log.warning)("integration %s", line)
        fl = _file_logger()
        if fl is not None:
            fl.info(json.dumps(entry, ensure_ascii=False))
        return entry
    except Exception:  # noqa: BLE001 — logging must never break a call
        return {}


def tail(limit: int = 200, integration: str = "") -> list[dict]:
    """Newest-first entries from the log file (and its last backup)."""
    p = path()
    lines: list[str] = []
    for f in (Path(str(p) + ".1"), p):
        try:
            lines.extend(f.read_text(encoding="utf-8").splitlines())
        except OSError:
            continue
    out: list[dict] = []
    for ln in reversed(lines):
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if integration and e.get("integration") != integration:
            continue
        out.append(e)
        if len(out) >= max(1, min(int(limit), 1000)):
            break
    return out


def clear() -> None:
    for f in (path(), Path(str(path()) + ".1"), Path(str(path()) + ".2"),
              Path(str(path()) + ".3")):
        try:
            if f == path():
                f.write_text("", encoding="utf-8")
            else:
                f.unlink()
        except OSError:
            pass


__all__ = ["record", "tail", "clear", "path", "safe_url", "auth_kind",
           "proxy_for", "tls_mode"]
