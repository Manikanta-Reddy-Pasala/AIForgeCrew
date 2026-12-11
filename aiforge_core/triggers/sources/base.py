"""The adapter contract every tracker implements.

Soft-error throughout: a tracker that is down returns ``ok: False`` / an
empty list and the poll pass moves on; nothing here raises into the loop.
"""
from __future__ import annotations

import urllib.parse
from datetime import datetime, timedelta, timezone

from aiforge_core.triggers import http
from aiforge_core.triggers.model import (
    ExternalAttachment, ExternalComment, ExternalIssue,
)

# A poll looks this far behind its cursor: trackers stamp `updated` on their
# own clock, so a small overlap is cheaper than a missed issue (the ticket
# store dedupes the repeat).
OVERLAP = timedelta(minutes=2)
MAX_PAGES = 5


class Source:
    name = ""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        # The bot's primary handle (username / login) once resolved — what a
        # tracker's "assigned to" filter takes. Set by the service.
        self.bot_primary = ""

    # ── connection ───────────────────────────────────────────────────────
    def base(self) -> str:                     # API base URL
        raise NotImplementedError

    def headers(self) -> dict:
        raise NotImplementedError

    def context(self):                         # TLS context (None = default)
        return None

    def configured(self) -> bool:
        raise NotImplementedError

    def _req(self, method: str, path: str, *, params: "dict | None" = None,
             body: "dict | None" = None) -> dict:
        if not self.configured():
            return {"ok": False, "error": f"{self.name}_not_configured"}
        return http.request(method, self.base(), path, headers=self.headers(),
                            params=params, body=body, context=self.context())

    def host(self) -> str:
        return (urllib.parse.urlsplit(self.base()).hostname or "").lower()

    # ── reads ────────────────────────────────────────────────────────────
    def whoami(self) -> dict:
        """``{ok, ids: [...], display}`` for the token's own account."""
        raise NotImplementedError

    def poll(self, since: "datetime | None", bots: "set[str]") -> "tuple[list[ExternalIssue], str]":
        """Issues in the allowlisted projects changed since ``since`` (with
        :data:`OVERLAP`); ``since=None`` = first sighting, only issues already
        carrying the label or assigned to the bot. Returns ``(issues, error)``.
        """
        raise NotImplementedError

    def fetch(self, ref: dict) -> "ExternalIssue | None":
        raise NotImplementedError

    def comments(self, ref: dict) -> list[ExternalComment]:
        raise NotImplementedError

    def check_project(self, project: str) -> dict:
        raise NotImplementedError

    def download(self, att: ExternalAttachment, cap: int) -> dict:
        """Attachment bytes — same host as the tracker only."""
        if not att.url:
            return {"ok": False, "error": "no url"}
        return http.get_bytes(att.url, headers=self.headers(),
                              context=self.context(), allow_host=self.host(),
                              cap=cap)

    # ── writes ───────────────────────────────────────────────────────────
    def post_comment(self, ref: dict, body: str) -> dict:
        """``{ok, id}``."""
        raise NotImplementedError

    def transition(self, ref: dict, name: str) -> dict:
        return {"ok": False, "error": "transitions_unsupported"}

    # ── webhooks ─────────────────────────────────────────────────────────
    def webhook_target(self, headers: dict, payload: dict) -> dict:
        """``{ref, project, sender: [ids], ignore: reason|None}`` from a
        webhook payload. The payload only NAMES the issue: the issue itself is
        re-read from the tracker, so nothing in the body is trusted."""
        raise NotImplementedError


def since_with_overlap(since: "datetime | None") -> "datetime | None":
    if since is None:
        return None
    return since - OVERLAP


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = ["Source", "OVERLAP", "MAX_PAGES", "since_with_overlap", "iso_utc"]
