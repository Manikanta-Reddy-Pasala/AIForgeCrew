"""How SMTP / IMAP leave the box.

Mail is a raw TCP protocol: smtplib and imaplib ignore ``https_proxy`` and
connect directly. In the docker sandbox that never works for an internet host —
the isolated box cannot resolve one ("Name or service not known") and the
guarded box's firewall refuses the connection. There, mail goes through the
same CONNECT exit as ssh (docker/isolated/ssh-egress.py), which resolves the
name itself, opens only the mail ports and only hosts on the network allowlist.
TLS stays end to end: the certificate is still checked against the mail host.

Outside the sandbox (no ``AIFORGE_SSH_PROXY``) the connection is direct.
"""
from __future__ import annotations

import imaplib
import ipaddress
import os
import re
import smtplib
import socket
from urllib.parse import urlsplit

_HEAD_MAX = 16 * 1024
# The ranges the guarded box's firewall leaves free (docker/isolated/egress-guard.sh).
_FREE = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "::1/128", "fc00::/7", "fe80::/10")]


def split_host(value: str) -> "tuple[str, int | None]":
    """``(host, port or None)`` from what was typed as a mail host: a bare
    name, ``host:port`` or a URL. Passed on as typed, the last two fail to
    resolve. An address (``me@corp.com``) is kept, for :func:`connect_error`."""
    raw = str(value or "").strip()
    if not raw or "@" in raw:
        return raw, None
    if "://" not in raw:
        if raw.count(":") > 1 and not raw.startswith("["):
            return raw, None                       # a bare IPv6 address
        raw = "//" + raw
    try:
        parts = urlsplit(raw)
        host = parts.hostname or ""
    except ValueError:
        return str(value).strip(), None
    try:
        port = parts.port
    except ValueError:
        port = None
    return host.rstrip("."), port


def _is_free(host: str, port: int) -> bool:
    """Every address of ``host`` is this machine or the LAN."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    addrs = [ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos]
    return bool(addrs) and all(
        any(a in n for n in _FREE if n.version == a.version) for a in addrs)


def exit_for(host: str, port: int) -> "tuple[str, int] | None":
    """The exit to go through for ``host``, or None to connect directly."""
    phost, _, pport = (os.environ.get("AIFORGE_SSH_PROXY") or "").strip().rpartition(":")
    if not phost or not pport.isdigit():
        return None
    if host.lower() in ("localhost", "127.0.0.1", "::1"):
        return None
    # Guarded network: the LAN is reached directly, only the internet is gated.
    if os.environ.get("AIFORGE_SSH_DIRECT_PRIVATE") == "1" and _is_free(host, port):
        return None
    return phost, int(pport)


def _tunnel(proxy: "tuple[str, int]", host: str, port: int, timeout) -> socket.socket:
    """A socket to ``host:port`` opened by the exit. OSError says why not."""
    try:
        s = socket.create_connection(proxy, timeout=timeout)
    except OSError as exc:
        raise OSError(f"cannot reach the sandbox's mail exit "
                      f"{proxy[0]}:{proxy[1]}: {exc}") from exc
    try:
        target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii"))
        # One byte at a time: an SMTP server speaks first, and its greeting
        # must stay in the socket for smtplib to read.
        head = b""
        while not head.endswith(b"\r\n\r\n") and len(head) < _HEAD_MAX:
            b = s.recv(1)
            if not b:
                break
            head += b
        if re.match(rb"HTTP/1\.[01] 200\b", head):
            return s
        why = b""
        while len(why) < 2048:
            chunk = s.recv(2048)
            if not chunk:
                break
            why += chunk
        reason = why.decode("utf-8", "replace").strip() or \
            head.split(b"\r\n", 1)[0].decode("latin-1") or "no answer"
        hint = (" — add it in Settings → Egress allowlist"
                if "not on the network allowlist" in reason else "")
        raise OSError(f"mail to {target} refused by the sandbox network: {reason}{hint}")
    except BaseException:
        s.close()
        raise


class _ExitSMTP(smtplib.SMTP):
    def __init__(self, proxy, *a, **kw):
        self._proxy = proxy
        super().__init__(*a, **kw)

    def _get_socket(self, host, port, timeout):
        return _tunnel(self._proxy, host, port, timeout)


class _ExitSMTPSSL(smtplib.SMTP_SSL):
    def __init__(self, proxy, *a, **kw):
        self._proxy = proxy
        super().__init__(*a, **kw)

    def _get_socket(self, host, port, timeout):
        return self.context.wrap_socket(_tunnel(self._proxy, host, port, timeout),
                                        server_hostname=self._host)


class _ExitIMAP(imaplib.IMAP4):
    def __init__(self, proxy, *a, **kw):
        self._proxy = proxy
        super().__init__(*a, **kw)

    def _create_socket(self, timeout):
        return _tunnel(self._proxy, self.host, self.port, timeout)


class _ExitIMAPSSL(imaplib.IMAP4_SSL):
    def __init__(self, proxy, *a, **kw):
        self._proxy = proxy
        super().__init__(*a, **kw)

    def _create_socket(self, timeout):
        return self.ssl_context.wrap_socket(
            _tunnel(self._proxy, self.host, self.port, timeout),
            server_hostname=self.host)


def connect_error(host: str, exc: Exception) -> Exception:
    """A name-resolution failure that says which host and what to check; any
    other error unchanged."""
    if not isinstance(exc, (socket.gaierror, UnicodeError)):
        return exc
    why = getattr(exc, "strerror", None) or exc
    tip = ("that is an email address; enter the mail server's name, "
           "e.g. smtp.example.com" if "@" in host else
           "check the spelling, and that this machine's DNS/VPN can resolve it")
    return OSError(f"mail host {host!r} does not resolve ({why}) — {tip}")


def _open(host, port, direct, tunnelled):
    if "@" in host:
        raise connect_error(host, socket.gaierror(
            socket.EAI_NONAME, "Name or service not known"))
    proxy = exit_for(host, port)
    try:
        return tunnelled(proxy) if proxy else direct()
    except (socket.gaierror, UnicodeError) as exc:
        raise connect_error(host, exc) from exc


def smtp(host: str, port: int, *, timeout, context=None) -> smtplib.SMTP:
    """A connected SMTP client: implicit TLS with ``context``, else plain
    (the caller does STARTTLS)."""
    if context is not None:
        return _open(host, port,
                     lambda: smtplib.SMTP_SSL(host, port, timeout=timeout, context=context),
                     lambda p: _ExitSMTPSSL(p, host, port, timeout=timeout, context=context))
    return _open(host, port,
                 lambda: smtplib.SMTP(host, port, timeout=timeout),
                 lambda p: _ExitSMTP(p, host, port, timeout=timeout))


def imap(host: str, port: int, *, timeout, context=None) -> imaplib.IMAP4:
    """A connected IMAP client: TLS with ``context``, else plain."""
    if context is not None:
        return _open(host, port,
                     lambda: imaplib.IMAP4_SSL(host, port, timeout=timeout, ssl_context=context),
                     lambda p: _ExitIMAPSSL(p, host, port, timeout=timeout, ssl_context=context))
    return _open(host, port,
                 lambda: imaplib.IMAP4(host, port, timeout=timeout),
                 lambda p: _ExitIMAP(p, host, port, timeout=timeout))


__all__ = ["split_host", "exit_for", "connect_error", "smtp", "imap"]
