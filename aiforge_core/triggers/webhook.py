"""Webhook authentication — every comparison constant-time.

A webhook endpoint is exempt from the API token (a tracker cannot send it),
so the shared secret configured per source is the ONLY thing standing between
the internet and "create a ticket". No secret configured → every delivery is
refused. Accepted proofs, per tracker:

* GitHub  — ``X-Hub-Signature-256: sha256=<HMAC-SHA256(secret, raw body)>``
* GitLab  — ``X-Gitlab-Token: <secret>``
* Jira    — ``X-Hub-Signature: sha256=<HMAC>`` (Cloud webhooks with a secret);
  Server/DC webhooks cannot sign, so ``?secret=<secret>`` on the URL
* any     — ``X-AIForge-Secret: <secret>`` (a proxy in front can add it)
"""
from __future__ import annotations

import hashlib
import hmac


def _hdr(headers: dict, name: str) -> str:
    name = name.lower()
    for k, v in (headers or {}).items():
        if str(k).lower() == name:
            return str(v)
    return ""


def _eq(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(
        a.encode("utf-8"), b.encode("utf-8"))


def _sig_ok(header_value: str, secret: str, raw: bytes) -> bool:
    if not header_value:
        return False
    algo, _, given = header_value.partition("=")
    if algo.strip().lower() != "sha256" or not given:
        return False
    want = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return _eq(given.strip().lower(), want)


def verify(source: str, headers: dict, raw: bytes, query: dict, secret: str) -> bool:
    if not secret:
        return False
    if _eq(_hdr(headers, "x-aiforge-secret"), secret):
        return True
    if source == "github":
        return _sig_ok(_hdr(headers, "x-hub-signature-256"), secret, raw)
    if source == "gitlab":
        return _eq(_hdr(headers, "x-gitlab-token"), secret)
    if source == "jira":
        if _sig_ok(_hdr(headers, "x-hub-signature"), secret, raw):
            return True
        return _eq(str((query or {}).get("secret") or ""), secret)
    return False


__all__ = ["verify"]
