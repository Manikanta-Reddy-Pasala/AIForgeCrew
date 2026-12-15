"""The ONE opt-in switch that turns TLS certificate verification OFF.

Everything else in ``net`` keeps verification on (a CA bundle, a pinned
certificate). This module is the operator's explicit "don't verify" — for an
estate behind a TLS-intercepting appliance whose CA they cannot get, where
every outbound call otherwise dies with ``CERTIFICATE_VERIFY_FAILED``.

Where the switch lives (read LIVE on every call, cached by file mtime, so a
toggle in Settings takes effect without a restart):

* global — ``AIFORGE_TLS_INSECURE=1`` or Settings → Network "Don't verify TLS
  certificates (all)", stored in ``$AIFORGE_CONFIG_DIR/security/tls.json``
  next to the CA bundle folder;
* per integration — ``integrations.json`` ``<name>.tls_no_verify`` (Email,
  Jira, Confluence, GitLab, Sonar, Black Duck; the checkbox on each card), or
  ``AIFORGE_TLS_INSECURE_<NAME>=1``;
* per service scope — ``tls.json`` ``scopes.<name>`` for ``llm`` (model,
  embedding and rerank endpoints), ``web`` (web fetch), ``mcp``, ``memory``
  and ``github`` (triggers), or ``AIFORGE_TLS_INSECURE_<NAME>=1``.

The integration key is ``tls_no_verify`` and NOT the older ``insecure_tls``:
that one already means "pin this endpoint's own certificate" (``net.trust``,
still verifying) and defaults to on, so reusing it would have silently switched
verification off for everyone who never asked.

Off means off: ``check_hostname=False`` + ``CERT_NONE``. One warning per scope
per process is logged, so the state is visible in the logs.
"""
from __future__ import annotations

import json
import logging
import os
import ssl
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("aiforge.tls")

#: Integrations configured in integrations.json (card in Settings → Integrations).
INTEGRATION_SCOPES = ("email", "jira", "confluence", "gitlab", "sonar",
                      "blackduck")
#: Service scopes configured in tls.json (Settings → Network).
SERVICE_SCOPES = ("llm", "web", "mcp", "memory", "github")
SCOPES = INTEGRATION_SCOPES + SERVICE_SCOPES

LABELS = {
    "email": "Email", "jira": "Jira", "confluence": "Confluence",
    "gitlab": "GitLab", "sonar": "SonarQube", "blackduck": "Black Duck",
    "llm": "model endpoints", "web": "web fetch", "mcp": "MCP servers",
    "memory": "the memory service", "github": "GitHub",
}

#: Env base-URL names per integration (the env value wins over the store).
_ENV_PREFIX = {"jira": "JIRA", "confluence": "CONFLUENCE", "gitlab": "GITLAB",
               "sonar": "SONAR", "blackduck": "BLACKDUCK"}

_TRUE = ("1", "true", "yes", "on")
_FILE = "tls.json"

_lock = threading.Lock()
_file_cache: dict[str, tuple[float, dict]] = {}
_warned: set[str] = set()
_hosts_cache: tuple[float, dict[str, set[str]]] | None = None
_HOSTS_TTL_S = 2.0


def _truthy(v) -> bool:
    return str(v if v is not None else "").strip().lower() in _TRUE


# ───────────────────────── storage ─────────────────────────

def settings_path(*, create: bool = False) -> Path:
    from aiforge_core.config.secure_store import security_dir
    return security_dir(create=create) / _FILE


def _read_json(p: Path) -> dict:
    """``p`` as a dict, cached on (path, mtime) so a hot call site costs a
    stat, and a save from Settings is seen on the very next call."""
    try:
        mt = p.stat().st_mtime_ns
    except OSError:
        return {}
    key = str(p)
    with _lock:
        hit = _file_cache.get(key)
        if hit and hit[0] == mt:
            return hit[1]
    try:
        data = json.loads(p.read_text() or "{}")
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    with _lock:
        _file_cache[key] = (mt, data)
    return data


def load_settings() -> dict:
    """``{"insecure_all": bool, "scopes": {scope: bool}}`` from tls.json."""
    raw = _read_json(settings_path())
    scopes = raw.get("scopes") if isinstance(raw.get("scopes"), dict) else {}
    return {"insecure_all": bool(raw.get("insecure_all")),
            "scopes": {s: bool(scopes.get(s)) for s in SERVICE_SCOPES}}


def save_settings(*, insecure_all: bool | None = None,
                  scopes: dict | None = None) -> dict:
    cur = load_settings()
    if insecure_all is not None:
        cur["insecure_all"] = bool(insecure_all)
    for k, v in (scopes or {}).items():
        if k in SERVICE_SCOPES and v is not None:
            cur["scopes"][k] = bool(v)
    from aiforge_core.config import _atomic
    _atomic.write_text(settings_path(create=True), json.dumps(cur, indent=2))
    _invalidate()
    return cur


def _integrations() -> dict:
    try:
        from aiforge_core.config import integrations
        return _read_json(integrations._path())
    except Exception:  # noqa: BLE001 — never fail a connection over a config read
        return {}


def _invalidate() -> None:
    global _hosts_cache
    with _lock:
        _file_cache.clear()
        _hosts_cache = None


# ───────────────────────── the decision ─────────────────────────

def global_insecure() -> bool:
    return _truthy(os.environ.get("AIFORGE_TLS_INSECURE")) \
        or load_settings()["insecure_all"]


def scope_insecure(scope: str | None) -> bool:
    """The scope's OWN flag (env, integrations.json or tls.json); not global."""
    if not scope:
        return False
    s = scope.strip().lower()
    if _truthy(os.environ.get(f"AIFORGE_TLS_INSECURE_{s.upper()}")):
        return True
    if s in INTEGRATION_SCOPES:
        entry = _integrations().get(s)
        return isinstance(entry, dict) and bool(entry.get("tls_no_verify"))
    if s in SERVICE_SCOPES:
        return load_settings()["scopes"].get(s, False)
    return False


def verify_enabled(scope: str | None = None, *, insecure: bool = False) -> bool:
    """False when the operator turned verification off — globally, for
    ``scope``, or by the caller's own explicit ``insecure`` flag."""
    off = bool(insecure) or global_insecure() or scope_insecure(scope)
    if off:
        _warn_once(scope or "all")
    return not off


def _warn_once(scope: str) -> None:
    with _lock:
        if scope in _warned:
            return
        _warned.add(scope)
    log.warning("TLS certificate verification is OFF for %s (operator opt-in: "
                "Settings → Network / Integrations, or AIFORGE_TLS_INSECURE). "
                "Anyone on the network path can impersonate these servers.",
                LABELS.get(scope, scope))


# ───────────────────────── url → scope ─────────────────────────

def _host(val: str | None) -> str:
    if not val:
        return ""
    v = str(val).strip()
    try:
        h = urlsplit(v if "://" in v else "//" + v).hostname
    except ValueError:
        return ""
    return (h or "").lower()


def _scope_hosts() -> dict[str, set[str]]:
    """Hosts each scope covers, so a call site that only knows a URL is still
    governed by the matching integration's checkbox."""
    global _hosts_cache
    now = time.monotonic()
    with _lock:
        if _hosts_cache and _hosts_cache[0] > now:
            return _hosts_cache[1]
    env = os.environ
    out: dict[str, set[str]] = {s: set() for s in SCOPES}

    def add(scope: str, val) -> None:
        h = _host(val)
        if h:
            out[scope].add(h)

    stored = _integrations()
    for name, prefix in _ENV_PREFIX.items():
        entry = stored.get(name) if isinstance(stored.get(name), dict) else {}
        add(name, env.get(f"{prefix}_BASE_URL") or entry.get("base_url"))
    em = stored.get("email") if isinstance(stored.get("email"), dict) else {}
    add("email", env.get("AIFORGE_SMTP_HOST") or em.get("smtp_host"))
    add("email", env.get("AIFORGE_IMAP_HOST") or em.get("imap_host"))
    for key in ("AIFORGE_LM_BASE_URL", "AIFORGE_OPENAI_COMPAT_BASE_URL",
                "AIFORGE_EMBED_URL", "AIFORGE_RERANK_URL"):
        add("llm", env.get(key))
    try:
        from aiforge_core.net._ssl_hosts import _agent_config_hosts
        _agent_config_hosts(lambda v: add("llm", v))
    except Exception:  # noqa: BLE001
        pass
    try:
        from aiforge_core.config import model_registry
        for row in model_registry.list_models() or []:
            add("llm", (row or {}).get("base_url"))
    except Exception:  # noqa: BLE001
        pass
    add("memory", env.get("AIFORGE_MEMORY_URL"))
    for pair in (env.get("AIFORGE_MCP_ENDPOINTS") or "").split(","):
        if pair.strip():
            add("mcp", pair.split("=", 1)[-1])
    try:
        from aiforge_core.config import mcp_registry
        for row in mcp_registry.list_servers() or []:
            add("mcp", (row or {}).get("url"))
    except Exception:  # noqa: BLE001
        pass
    with _lock:
        _hosts_cache = (now + _HOSTS_TTL_S, out)
    return out


def scope_for_url(url: str | None) -> str | None:
    """The scope whose configured host ``url`` points at, or None."""
    h = _host(url)
    if not h:
        return None
    for scope, hosts in _scope_hosts().items():
        if h in hosts:
            return scope
    return None


def _any_scope_flag() -> bool:
    if any(_truthy(v) for k, v in os.environ.items()
           if k.startswith("AIFORGE_TLS_INSECURE_")):
        return True
    if any(load_settings()["scopes"].values()):
        return True
    stored = _integrations()
    return any(isinstance(stored.get(s), dict) and stored[s].get("tls_no_verify")
               for s in INTEGRATION_SCOPES)


def off_for_url(url: str | None, scope: str | None = None,
                *, insecure: bool = False) -> bool:
    """Is verification off for a call to ``url``? ``scope`` names the caller's
    own scope; the scope whose configured host ``url`` is counts as well."""
    if insecure or global_insecure():
        _warn_once(scope or "all")
        return True
    if scope and scope_insecure(scope):
        _warn_once(scope)
        return True
    if not _any_scope_flag():      # fast path: nothing switched off anywhere
        return False
    hs = scope_for_url(url)
    if hs and hs != scope and scope_insecure(hs):
        _warn_once(hs)
        return True
    return False


# ───────────────────────── contexts for clients ─────────────────────────

def unverified_context() -> ssl.SSLContext:
    """No certificate or hostname check. Only ever handed out behind an
    explicit operator opt-in (see ``verify_enabled``)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _ca_bundle() -> str | None:
    try:
        from aiforge_core.net import ca
        return ca.bundle() or None
    except Exception:  # noqa: BLE001
        return None


def verifying_context() -> ssl.SSLContext:
    """Verification ON: the configured CA bundle, plus the system / certifi
    roots so an estate CA does not lose the public web."""
    from aiforge_core.net import ssl as _nssl
    ctx = _nssl._verifying_context()
    bundle = _ca_bundle()
    if bundle:
        try:
            ctx.load_verify_locations(cafile=bundle)
        except (OSError, ValueError):
            log.exception("tls: CA bundle %s is unusable", bundle)
    return ctx


def ssl_context(scope: str | None = None, *, url: str | None = None,
                insecure: bool = False) -> ssl.SSLContext:
    """The context for a raw socket client (smtplib / imaplib / urllib)."""
    if off_for_url(url, scope, insecure=insecure):
        return unverified_context()
    return verifying_context()


def httpx_verify(scope: str | None = None, *, url: str | None = None,
                 insecure: bool = False):
    """``verify=`` for httpx: False when verification is off; with a CA bundle
    configured, a verifying SSLContext trusting the bundle AND the usual roots
    (a bare path would drop the public roots); else True."""
    if off_for_url(url, scope, insecure=insecure):
        return False
    return verifying_context() if _ca_bundle() else True


def requests_verify(scope: str | None = None, *, url: str | None = None,
                    insecure: bool = False):
    """``verify=`` for requests: False | CA-bundle path | True."""
    if off_for_url(url, scope, insecure=insecure):
        return False
    return _ca_bundle() or True


def context_or_none(scope: str | None = None, *, url: str | None = None):
    """An unverified context when verification is off for this call, else
    None — for a call site that otherwise keeps urllib's own default."""
    return unverified_context() if off_for_url(url, scope) else None


# ───────────────────────── errors ─────────────────────────

_CERT_MARKERS = ("certificate verify failed", "certificate_verify_failed",
                 "self signed certificate", "self-signed certificate",
                 "unable to get local issuer", "hostname mismatch",
                 "certificate has expired", "unable to verify the first certificate")


_FRIENDLY_PREFIX = "certificate not trusted"


def is_cert_error(exc_or_text) -> bool:
    if isinstance(exc_or_text, BaseException):
        if isinstance(exc_or_text, ssl.SSLCertVerificationError):
            return True
        reason = getattr(exc_or_text, "reason", None)
        if isinstance(reason, ssl.SSLCertVerificationError):
            return True
    text = str(exc_or_text or "").lower()
    return any(m in text for m in _CERT_MARKERS)


def friendly_error(exc_or_text, scope: str | None = None,
                   url: str | None = None) -> str:
    """A certificate failure rewritten as what to DO about it; any other error
    is returned unchanged."""
    raw = str(exc_or_text or "")
    if raw.startswith(_FRIENDLY_PREFIX) or not is_cert_error(exc_or_text):
        return raw
    s = scope or scope_for_url(url)
    where = LABELS.get(s or "", "this connection")
    host = _host(url)
    return (f"{_FRIENDLY_PREFIX}{f' ({host})' if host else ''} — add your "
            "company CA in Settings → Network → CA bundle, or turn on "
            f"'Don't verify TLS' for {where}. [{raw[:200]}]")


def status() -> dict:
    st = load_settings()
    stored = _integrations()
    return {
        "insecure_all": st["insecure_all"],
        "env_insecure_all": _truthy(os.environ.get("AIFORGE_TLS_INSECURE")),
        "scopes": st["scopes"],
        "integrations": {s: bool(isinstance(stored.get(s), dict)
                                 and stored[s].get("tls_no_verify"))
                         for s in INTEGRATION_SCOPES},
        "ca_bundle": _ca_bundle() or "",
    }


__all__ = ["SCOPES", "INTEGRATION_SCOPES", "SERVICE_SCOPES", "verify_enabled",
           "scope_insecure", "global_insecure", "off_for_url", "scope_for_url",
           "ssl_context", "httpx_verify", "requests_verify", "context_or_none",
           "unverified_context", "verifying_context", "is_cert_error",
           "friendly_error", "load_settings", "save_settings", "status"]
