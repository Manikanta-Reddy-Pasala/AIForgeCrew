#!/usr/bin/env python3
"""The probes behind tools/email-doctor.sh (which runs this on the host, in the
box and in the mail exit). Never prints or sends a password, except that `box`
presses the same "Test connection" as the Settings page. Sends no mail.

    email_doctor.py box                    the box: code, settings, network, real test
    email_doctor.py probe WHERE HOST PORT  DNS + every mail port, from here
"""
from __future__ import annotations

import json
import os
import re
import socket
import ssl
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

APP = os.environ.get("AIFORGE_DOCTOR_APP", "/var/lib/aiforge/app")
PORTS = (25, 465, 587)
T = 8


def say(mark: str, text: str) -> None:
    print(f"  [{mark}] {text}", flush=True)


def fix(text: str) -> None:
    print(f"  FIX: {text}", flush=True)


def mask(v: str) -> str:
    return re.sub(r"([A-Za-z0-9])[A-Za-z0-9._%+-]*@", r"\1***@", str(v or ""))


# ── one SMTP port ───────────────────────────────────────────────────────────

def _reply(f) -> tuple[int, list[str]]:
    lines = []
    while True:
        raw = f.readline(2000)
        if not raw:
            raise OSError("the server closed the connection")
        t = raw.decode("utf-8", "replace").rstrip()
        lines.append(t[4:])
        if t[3:4] != "-":
            return (int(t[:3]) if t[:3].isdigit() else 0), lines


def _ehlo(s, f) -> dict:
    s.sendall(b"EHLO aiforge-doctor\r\n")
    code, lines = _reply(f)
    caps = [x.upper() for x in lines[1:]] if code == 250 else []
    return {"starttls": "STARTTLS" in caps,
            "auth": next((x[5:] for x in caps if x.startswith("AUTH")), "")}


def _tls(s, host: str) -> tuple:
    """(tls socket, certificate problem or ""). Unverified on purpose: no
    credential is sent; the certificate is judged separately."""
    bad = ssl.create_default_context()
    bad.check_hostname = False
    bad.verify_mode = ssl.CERT_NONE
    return bad.wrap_socket(s, server_hostname=host)


def _cert(dial, host: str, port: int) -> str:
    """Why this machine does not trust the certificate, or ""."""
    try:
        with dial(port) as s:
            s.settimeout(T)
            if port != 465:
                f = s.makefile("rb")
                _reply(f)
                _ehlo(s, f)
                s.sendall(b"STARTTLS\r\n")
                _reply(f)
            ssl.create_default_context().wrap_socket(s, server_hostname=host).close()
        return ""
    except ssl.SSLCertVerificationError as exc:
        return exc.verify_message or str(exc)
    except (OSError, ValueError):
        return ""


def probe_port(dial, host: str, port: int) -> dict:
    out = {"port": port, "open": False, "smtp": False, "starttls": False,
           "implicit": False, "auth": "", "auth_plain": "", "cert": "", "error": ""}
    try:
        with dial(port) as s:
            out["open"] = True
            s.settimeout(T)
            if port == 465:
                s = _tls(s, host)
                out["implicit"] = True
            f = s.makefile("rb")
            code, _ = _reply(f)
            if code != 220:
                out["error"] = f"greeting {code}"
                return out
            out["smtp"] = True
            caps = _ehlo(s, f)
            out["starttls"], out["auth"] = caps["starttls"], caps["auth"]
            out["auth_plain"] = "" if out["implicit"] else caps["auth"]
            if caps["starttls"] and not out["implicit"]:
                s.sendall(b"STARTTLS\r\n")
                if _reply(f)[0] == 220:
                    t = _tls(s, host)
                    out["auth"] = _ehlo(t, t.makefile("rb"))["auth"]
                    t.close()
    except (OSError, ValueError) as exc:
        out["error"] = str(exc) or type(exc).__name__
    if out["smtp"] and (out["starttls"] or out["implicit"]):
        out["cert"] = _cert(dial, host, port)
    return out


def scan(host: str, port: int, dial) -> list[dict]:
    ports = sorted({*PORTS, port} - {0})
    with ThreadPoolExecutor(len(ports)) as ex:
        rows = list(ex.map(lambda p: probe_port(dial, host, p), ports))
    for r in rows:
        if r["smtp"]:
            bits = ["SMTP answers",
                    "SSL" if r["implicit"] else
                    "STARTTLS yes" if r["starttls"] else "STARTTLS no",
                    f"login: {r['auth']}" if r["auth"] else "login not offered"]
            if r["cert"]:
                bits.append(f"certificate not trusted here ({r['cert']})")
            say("OK", f"port {r['port']}: " + ", ".join(bits))
        else:
            say("--", f"port {r['port']}: {'open, but ' if r['open'] else ''}{r['error'] or 'no answer'}")
    return rows


def recommend(rows: list[dict], conf: "dict | None" = None) -> str:
    """The settings this server supports, best first; "" when no port works."""
    by = {r["port"]: r for r in rows if r["smtp"]}
    order = [by[p] for p in (587, 465, 25) if p in by] + \
        [r for p, r in by.items() if p not in (587, 465, 25)]
    secure = [r for r in order if r["starttls"] or r["implicit"]]
    pick = next((r for r in secure if r["auth"]), None) or (secure[0] if secure else None)
    if pick:
        user = "your login" if pick["auth"] else "BLANK (no login offered)"
        return (f"port {pick['port']}, STARTTLS {'UNCHECKED' if pick['implicit'] else 'CHECKED'}, "
                f"No encryption UNCHECKED, username {user}")
    if order:
        return (f"port {order[0]['port']}, No encryption CHECKED, username BLANK, "
                "From address filled in")
    return ""


def judge(rows: list[dict], conf: dict) -> bool:
    """Compare the saved settings with what the server offers. True = they fit."""
    r = next((x for x in rows if x["port"] == conf["port"]), None)
    best = recommend(rows)
    use = f" Use: {best}." if best else ""
    if r is None or not r["smtp"]:
        if best:
            fix(f"the saved port {conf['port']} does not answer as SMTP here, another does.{use}")
        return False
    why = ""
    if conf["plain"]:
        if conf["user"]:
            why = "'No encryption' is on but a username is set (refused, to protect the password)"
        elif not conf["from"]:
            why = "'No encryption' needs a From address"
    elif conf["starttls"] and r["implicit"]:
        why = "STARTTLS is checked, but port 465 is implicit SSL"
    elif conf["starttls"] and not r["starttls"]:
        why = f"STARTTLS is checked, but port {r['port']} does not offer it"
    elif not conf["starttls"] and not r["implicit"]:
        why = f"STARTTLS is unchecked (= implicit SSL), but port {r['port']} is not an SSL port"
    if not why and not conf["plain"]:
        if conf["user"] and not r["auth"]:
            why = f"a username is set, but port {r['port']} offers no login"
        elif conf["user"] and not conf["password"]:
            why = "a username is set but no password is saved"
    if why:
        fix(f"Settings → Integrations → Email: {why}.{use}")
        return False
    if r["cert"] and not conf["no_verify"] and not conf["plain"]:
        say("!!", "the server's certificate is not trusted here — if the real test below fails on "
                  "it, add the company CA in Settings → Network → CA bundle")
    say("OK", "the saved port / encryption / login settings fit this server")
    return True


# ── from the host or the exit ───────────────────────────────────────────────

def lookup(host: str, port: int) -> list[str]:
    return sorted({i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})


def cmd_probe(where: str, host: str, port: int) -> int:
    try:
        addrs = lookup(host, port or 25)
        say("OK", f"DNS: {host} → {', '.join(addrs)}")
    except (OSError, UnicodeError) as exc:
        say("XX", f"DNS: {host} does not resolve from {where}: {exc}")
        print(f"@@{where} dns=fail smtp=no")
        return 1
    rows = scan(host, port, lambda p: socket.create_connection((host, p), T))
    ok = any(r["smtp"] for r in rows)
    print(f"@@{where} dns=ok smtp={'yes' if ok else 'no'}")
    return 0 if ok else 1


# ── in the box ──────────────────────────────────────────────────────────────

def _api(method: str, path: str) -> dict:
    base = f"http://127.0.0.1:{os.environ.get('AIFORGE_PORT') or 8799}"
    req = urllib.request.Request(base + path, method=method)
    tok = os.environ.get("AIFORGE_API_TOKEN", "").strip()
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open(req, timeout=100) as r:
        return json.loads(r.read())


def _error_fix(err: str) -> str:
    e = err.lower()
    for pat, text in (
        ("not on the network allowlist|host_not_allowed",
         "add the mail host in Settings → Egress allowlist"),
        ("5.7.139|basic authentication is disabled|smtpclientauthentication",
         "Microsoft 365 has SMTP login switched off for this mailbox: ask IT to enable "
         "'Authenticated SMTP', or for an internal relay"),
        ("535|authentication failed|authentication unsuccessful|username and password",
         "the server refused the login: retype the password (often an APP password is needed), "
         "or ask IT whether SMTP login is allowed for this account"),
        ("auth extension not supported", "this port offers no login: clear the username"),
        ("wrong_version_number|wrong version number|record layer",
         "encryption does not match the port: 587 = STARTTLS checked, 465 = unchecked"),
        ("certificate", "add the company CA in Settings → Network → CA bundle"),
        ("does not resolve|cannot resolve|name or service|name resolution",
         "the mail host name does not resolve: see the DNS lines"),
        ("cannot reach the sandbox's mail exit", "the exit container is not running: ./run.sh"),
        ("timed out|refused|unreachable", "the port is blocked or closed: see the port lines"),
    ):
        if re.search(pat, e):
            return text
    return "send the report to whoever maintains AIForge"


def _saved(et) -> dict:
    c = et._smtp_conf()
    try:
        from aiforge_core.net import tls
        nov = tls.scope_insecure("email")
    except Exception:  # noqa: BLE001
        nov = False
    return {"host": c["host"], "port": c["port"], "user": c["user"], "from": c["from"],
            "password": bool(c["password"]), "starttls": c["starttls"],
            "plain": bool(c.get("plain")), "no_verify": nov}


def _live(conf: dict) -> dict:
    """The running API's own view (its environment can override the file)."""
    try:
        live = _api("GET", "/api/integrations/email")
    except Exception as exc:  # noqa: BLE001
        say("!!", f"the API does not answer in the box yet: {exc}")
        fix("AIForge is not up (or still installing): ./run.sh --logs, wait, run this again")
        return conf
    say("OK", "the API answers")
    if "smtp_plain" not in live:
        fix("the running API is an older version: ./run.sh, wait until it is up, run this again")
    conf.update(host=re.sub(r"^\w+://", "", live.get("smtp_host") or "").split("/")[0],
                port=live.get("smtp_port") or 587, user=live.get("smtp_user") or "",
                password=bool(live.get("has_smtp_password")),
                starttls=live.get("smtp_starttls", True), plain=bool(live.get("smtp_plain")))
    conf["from"] = live.get("smtp_from") or conf["user"]
    if live.get("env_managed"):
        say("!!", "email is set by environment variables — they override the Settings form")
    if live.get("imap_host"):
        say("!!", f"an IMAP host is still saved ({live['imap_host']}); Test connection tries it too")
    return conf


def _network(conf: dict, me) -> list[dict]:
    """The way out for this host, as the app takes it."""
    host = conf["host"]
    mode = ("isolated" if os.environ.get("AIFORGE_ISOLATED") == "1" else
            "guarded" if os.environ.get("AIFORGE_GUARDED") == "1" else "open")
    try:
        dns = ", ".join(lookup(host, conf["port"]))
    except (OSError, UnicodeError) as exc:
        dns = f"no ({exc})" + (" — normal in isolated mode" if mode == "isolated" else "")
    way = me.exit_for(host, conf["port"])
    say("..", f"network mode: {mode}; DNS in the box: {dns}")
    say("..", f"mail goes {'through the exit ' + way[0] + ':' + str(way[1]) if way else 'directly'}")
    print(f"@@box mode={mode} exit={'yes' if way else 'no'}")
    if way:
        from aiforge_core.config import egress_hosts
        pol = egress_hosts.network_policy() or {}
        hosts = pol.get("hosts") or []
        ok = pol.get("allow_all") or any(host == h or host.endswith("." + h) for h in hosts)
        say("OK" if ok else "XX", f"{host} is {'' if ok else 'NOT '}on the egress allowlist "
                                  f"({len(hosts)} hosts{', allow all' if pol.get('allow_all') else ''})")
        if not ok:
            fix(f"add {host} in Settings → Egress allowlist, save, run this again")
            return []
    dial = (lambda p: me._tunnel(way, host, p, T)) if way else \
        (lambda p: socket.create_connection((host, p), T))
    return scan(host, conf["port"], dial)


def _dry_run(et, conf: dict) -> None:
    """MAIL FROM / RCPT TO without DATA: would this sender be accepted?"""
    try:
        srv = et._smtp_open(et._smtp_conf())
        try:
            srv.ehlo_or_helo_if_needed()
            for what, (code, msg) in (("sender", srv.mail(conf["from"])),
                                      ("recipient", srv.rcpt(conf["from"]))):
                text = f"{code} {mask(msg.decode('utf-8', 'replace'))}"
                say("OK" if code in (250, 251) else "XX", f"{what} {mask(conf['from'])}: {text}")
                if code not in (250, 251):
                    fix(f"the server refuses the {what} ({text}): the From address must be one "
                        "this login / this machine may send as — ask IT")
                    break
            srv.rset()
        finally:
            srv.close()
    except Exception as exc:  # noqa: BLE001
        say("!!", f"send dry run stopped: {mask(exc)}")


def cmd_box() -> int:
    sys.path.insert(0, APP)
    try:
        from aiforge_core.runtime.tools import email_tool as et
    except Exception as exc:  # noqa: BLE001
        say("XX", f"the app is not importable in the box: {exc}")
        fix("the install in the box is not finished: ./run.sh --logs")
        return 1
    try:
        from aiforge_core.net import mail_exit as me
    except ImportError:
        say("XX", "the box runs code from BEFORE the email fix")
        fix("git checkout main && git pull && ./run.sh — then run this again")
        return 1
    conf = _live(_saved(et))
    print(f"@@conf host={conf['host'] or '-'} port={conf['port']}")
    if not conf["host"]:
        say("XX", "no SMTP host is saved")
        fix("fill in Settings → Integrations → Email and click Save")
        return 1
    say("..", f"saved: host={conf['host']} port={conf['port']} "
              f"starttls={'on' if conf['starttls'] else 'off'} "
              f"no_encryption={'on' if conf['plain'] else 'off'} "
              f"username={mask(conf['user']) or '(blank)'} "
              f"password={'saved' if conf['password'] else '(none)'} from={mask(conf['from']) or '(blank)'}")
    if "@" in conf["host"]:
        fix("the Host field holds an email address: enter the mail SERVER name")
        return 1
    rows = _network(conf, me)
    known = not judge(rows, conf) if rows else True     # the exact cause is already named
    if rows and not any(r["smtp"] for r in rows):
        known = False
    print("\n-- the real 'Test connection'")
    try:
        r = _api("POST", "/api/integrations/email/test")
    except Exception as exc:  # noqa: BLE001
        say("!!", f"through the API: {exc} — trying it directly")
        r = et.email_test()
    if r.get("ok"):
        say("OK", "Test connection PASSED")
        _dry_run(et, conf)
        print("@@test ok")
        return 0
    err = mask(f"{r.get('error')} {r.get('hint') or ''}".strip())
    say("XX", f"Test connection FAILED: {err}")
    if not known:
        fix(_error_fix(err) + ".")
    return 1


def main(argv: list[str]) -> int:
    if argv[:1] == ["box"]:
        return cmd_box()
    if argv[:1] == ["probe"] and len(argv) == 4 and argv[3].isdigit():
        return cmd_probe(argv[1], argv[2], int(argv[3]))
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
