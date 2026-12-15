#!/usr/bin/env python3
"""Why does Jira / Confluence / GitLab / Sonar / Black Duck fail from AIForge
when the browser works? Run this where AIForge runs (same machine, or inside
its container) and paste the output. Tokens are never printed — only their
last 4 characters.

    python tools/diag_integrations.py            # every configured integration
    python tools/diag_integrations.py jira       # just one

For each integration it tries the Test-connection URL four ways and prints the
status, the Server header, where it ended up and the first bytes of the body:

  1. exactly as AIForge sends it (token, proxy from the environment, TLS)
  2. the same, but NOT through any proxy
  3. without the token (a real Jira/GitLab answers 401 or 200 here, not 404)
  4. with a browser User-Agent (some gateways refuse unknown clients)
"""
from __future__ import annotations

import os
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_PATH = {"jira": "/rest/api/2/myself", "confluence": "/rest/api/space",
             "gitlab": "/api/v4/user", "sonar": "/api/authentication/validate",
             "blackduck": "/api/tokens/authenticate"}
PREFIX = {"jira": "JIRA", "confluence": "CONFLUENCE", "gitlab": "GITLAB",
          "sonar": "SONAR", "blackduck": "BLACKDUCK"}
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def _conf(name: str) -> dict:
    from aiforge_core.runtime.tools import _http_integration as h
    extra = (("user", f"{PREFIX[name]}_USER"),) if name in ("jira", "confluence") else ()
    return h.integration_conf(name, PREFIX[name], str_fields=extra)


def _headers(name: str, c: dict) -> dict:
    import base64
    tok = c.get("token") or ""
    h = {"Accept": "application/json", "User-Agent": f"AIForgeCrew-{name}/1.0"}
    if name == "gitlab":
        h["PRIVATE-TOKEN"] = tok
    elif name == "blackduck":
        h["Authorization"] = "token " + tok
    elif name == "sonar":
        h["Authorization"] = "Basic " + base64.b64encode(f"{tok}:".encode()).decode()
    elif c.get("user"):
        h["Authorization"] = "Basic " + base64.b64encode(
            f"{c['user']}:{tok}".encode()).decode()
    else:
        h["Authorization"] = "Bearer " + tok
    return h


def _ctx(url: str):
    if not url.lower().startswith("https://"):
        return None
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE           # diagnosing reachability, not TLS
    return c


def _try(label: str, url: str, headers: dict, *, no_proxy: bool = False) -> None:
    handlers = [urllib.request.HTTPSHandler(context=_ctx(url))]
    if no_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    method = "POST" if url.endswith("/api/tokens/authenticate") else "GET"
    req = urllib.request.Request(url, headers=headers, method=method,
                                 data=b"" if method == "POST" else None)
    try:
        with opener.open(req, timeout=15) as r:
            status, hdrs, final = r.status, r.headers, r.geturl()
            body = r.read(300)
    except urllib.error.HTTPError as e:
        status, hdrs, final = e.code, e.headers, e.geturl()
        try:
            body = e.read(300)
        except Exception:  # noqa: BLE001
            body = b""
    except Exception as e:  # noqa: BLE001
        print(f"   {label:<22} ERROR {type(e).__name__}: {e}")
        return
    server = (hdrs.get("Server") or "-") if hdrs else "-"
    via = (hdrs.get("Via") or "") if hdrs else ""
    snippet = " ".join(body.decode("utf-8", "replace").split())[:160]
    moved = f" -> {final}" if final and final != url else ""
    print(f"   {label:<22} {status}  server={server}{' via=' + via if via else ''}"
          f"{moved}\n   {'':<22} body: {snippet!r}")


def diag(name: str) -> None:
    c = _conf(name)
    base, tok = c.get("base_url") or "", c.get("token") or ""
    print(f"\n== {name} ==")
    if not base:
        print("   not configured")
        return
    env = [f"{PREFIX[name]}_{k}" for k in ("BASE_URL", "TOKEN", "USER")
           if (os.environ.get(f"{PREFIX[name]}_{k}") or "").strip()]
    print(f"   base_url   {base}")
    print(f"   token      {'…' + tok[-4:] if len(tok) > 8 else '(missing/short)'}"
          f"  len={len(tok)}  from={'ENV ' + ','.join(env) if env else 'Settings form'}")
    url = base.rstrip("/") + TEST_PATH[name]
    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        ips = sorted({a[4][0] for a in socket.getaddrinfo(host, None)})
        print(f"   dns        {host} -> {', '.join(ips)}")
    except Exception as e:  # noqa: BLE001
        print(f"   dns        {host} -> FAILED {e}")
    px = urllib.request.getproxies().get(urllib.parse.urlsplit(url).scheme, "")
    bypass = urllib.request.proxy_bypass(host) if px else True
    print(f"   proxy      {px or 'none'}{' (bypassed for this host)' if px and bypass else ''}")
    h = _headers(name, c)
    _try("1 as AIForge", url, h)
    _try("2 no proxy", url, h, no_proxy=True)
    _try("3 no token", url, {k: v for k, v in h.items()
                             if k not in ("Authorization", "PRIVATE-TOKEN")})
    _try("4 browser UA", url, {**h, "User-Agent": BROWSER_UA})


def main() -> None:
    names = sys.argv[1:] or list(TEST_PATH)
    print("python", sys.version.split()[0], "| AIFORGE_CONFIG_DIR =",
          os.environ.get("AIFORGE_CONFIG_DIR", "(default)"))
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "NO_PROXY", "no_proxy"):
        if os.environ.get(k):
            print(f"env {k}={os.environ[k]}")
    for n in names:
        if n in TEST_PATH:
            diag(n)
        else:
            print(f"\nunknown integration {n!r} (use: {', '.join(TEST_PATH)})")


if __name__ == "__main__":
    main()
