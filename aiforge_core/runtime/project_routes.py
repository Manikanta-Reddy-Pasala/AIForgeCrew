"""Config-driven project routing for tickets that arrive without a project.

The ticket runner needs ``ticket.project`` = a directory under the worktree
root. Ticket creators (forms, chat, integrations) often leave it empty, and the
run then blocks with "no target repo". This module picks the project from the
ticket's title and body using a routing table the DEPLOYMENT supplies — the
table is data, never code: nothing here knows any project's name.

Where the table comes from (first that is set wins):

* ``AIFORGE_PROJECT_ROUTES`` — path to a YAML or JSON file. ``off`` / ``0`` /
  ``false`` / ``none`` turns routing off.
* ``<AIFORGE_CONFIG_DIR>/project_routes.yaml`` (or ``.yml`` / ``.json``) when it
  exists.

File format (YAML shown; JSON with the same shape works too)::

    default_project: web-app          # optional; used on no hit or a tie
    default_also: [billing-api]       # optional; related repos for the default
    min_score: 1                      # optional; hits below it count as none
    rules:
      - project: web-app              # a directory under the worktree root
        also: [billing-api]           # related repos, recorded for the agent
        match:
          keywords: [dashboard, "report builder", checkout page]
          prefixes: ["[web]", "UI:"]  # optional; a title starting with one wins

Scoring, per rule: each distinct keyword found in the TITLE scores
``TITLE_WEIGHT``, in the BODY ``BODY_WEIGHT`` (both may add up). Matching is
case-insensitive and on word boundaries; a multi-word keyword matches across
any whitespace. A title that starts with one of the rule's prefixes scores
``PREFIX_WEIGHT``. The best-scoring project wins; a tie between two different
projects, or no score reaching ``min_score``, falls to ``default_project``.

A bad file (unreadable, unparsable, wrong shape) logs a warning and turns
routing OFF — it never raises into the runner. A single bad rule is skipped
with a warning; the rest still route.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ENV_VAR = "AIFORGE_PROJECT_ROUTES"
DEFAULT_FILENAMES = ("project_routes.yaml", "project_routes.yml",
                     "project_routes.json")
_OFF_VALUES = {"0", "off", "false", "no", "none", "disabled"}

TITLE_WEIGHT = 3
BODY_WEIGHT = 1
PREFIX_WEIGHT = 100

# A project / also entry is ONE directory name under the worktree root: no
# path separators, no parent references, no hidden directories.
_DIR_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")


class RouteConfigError(ValueError):
    """The routing file cannot be used at all (routing is turned off)."""


@dataclass(frozen=True)
class RouteRule:
    project: str
    also: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = ()
    _patterns: tuple[tuple[str, re.Pattern[str]], ...] = field(
        default=(), repr=False, compare=False)

    @classmethod
    def build(cls, project: str, also: tuple[str, ...], keywords: tuple[str, ...],
              prefixes: tuple[str, ...]) -> RouteRule:
        return cls(project=project, also=also, keywords=keywords,
                   prefixes=prefixes,
                   _patterns=tuple((k, keyword_pattern(k)) for k in keywords))


@dataclass(frozen=True)
class RouteConfig:
    rules: tuple[RouteRule, ...]
    default_project: str | None = None
    default_also: tuple[str, ...] = ()
    min_score: int = 1
    source: str = ""


@dataclass(frozen=True)
class RouteDecision:
    project: str
    also: tuple[str, ...]
    matched: tuple[str, ...]
    score: int
    reason: str                     # "keywords" | "prefix" | "default"

    def as_metadata(self) -> dict[str, Any]:
        return {"project": self.project, "also": list(self.also),
                "matched": list(self.matched), "score": self.score,
                "reason": self.reason, "source": "routes"}


# ───────────────────────────── matching ─────────────────────────────


def keyword_pattern(keyword: str) -> re.Pattern[str]:
    """Case-insensitive, word-boundary pattern for ``keyword``.

    Boundaries are look-arounds on word characters rather than ``\\b`` so a
    keyword that starts or ends with punctuation (``c++``, ``.net``) still
    matches; inner whitespace matches any run of whitespace."""
    words = [re.escape(w) for w in keyword.split()]
    return re.compile(r"(?<![A-Za-z0-9_])" + r"\s+".join(words)
                      + r"(?![A-Za-z0-9_])", re.IGNORECASE)


def score_rule(rule: RouteRule, title: str, body: str) -> tuple[int, list[str]]:
    """``(score, matched)`` of one rule against a ticket's title and body."""
    score = 0
    matched: list[str] = []
    head = (title or "").strip().lower()
    for prefix in rule.prefixes:
        if head.startswith(prefix.lower()):
            score += PREFIX_WEIGHT
            matched.append(f"prefix:{prefix}")
            break
    for keyword, pattern in rule._patterns:
        hit = 0
        if title and pattern.search(title):
            hit += TITLE_WEIGHT
        if body and pattern.search(body):
            hit += BODY_WEIGHT
        if hit:
            score += hit
            matched.append(keyword)
    return score, matched


def _project_exists(root: str, name: str) -> bool:
    return bool(name) and os.path.isdir(os.path.join(root, name))


def choose_project(config: RouteConfig, title: str, body: str,
                   root: str) -> RouteDecision | None:
    """The routing decision for a ticket, or None (no hit and no usable
    default). Only projects that exist as directories under ``root`` are
    candidates; missing ``also`` entries are dropped."""
    best: dict[str, tuple[int, list[str], RouteRule]] = {}
    for rule in config.rules:
        if not _project_exists(root, rule.project):
            log.debug("project_routes: rule project %r is not under %s — skipped",
                      rule.project, root)
            continue
        score, matched = score_rule(rule, title, body)
        if score < max(1, config.min_score):
            continue
        prior = best.get(rule.project)
        if prior is None or score > prior[0]:
            best[rule.project] = (score, matched, rule)

    ranked = sorted(best.items(), key=lambda kv: kv[1][0], reverse=True)
    if ranked and (len(ranked) == 1 or ranked[0][1][0] > ranked[1][1][0]):
        project, (score, matched, rule) = ranked[0]
        reason = "prefix" if any(m.startswith("prefix:") for m in matched) \
            else "keywords"
        return RouteDecision(project, _existing(root, rule.also, project),
                             tuple(matched), score, reason)
    if ranked:
        log.info("project_routes: tie between %s — using default_project",
                 [p for p, _ in ranked[:2]])

    default = config.default_project
    if default and _project_exists(root, default):
        return RouteDecision(default, _existing(root, config.default_also, default),
                             (), 0, "default")
    if default:
        log.warning("project_routes: default_project %r is not under %s",
                    default, root)
    return None


def _existing(root: str, names: tuple[str, ...], primary: str) -> tuple[str, ...]:
    out = []
    for n in names:
        if n != primary and n not in out and _project_exists(root, n):
            out.append(n)
    return tuple(out)


# ───────────────────────────── loading ──────────────────────────────


def config_path() -> Path | None:
    """The routing file to use, or None when routing is not configured/off."""
    raw = (os.environ.get(ENV_VAR) or "").strip()
    if raw:
        if raw.lower() in _OFF_VALUES:
            return None
        return Path(os.path.expanduser(raw))
    try:
        from aiforge_core.config.paths import config_dir
        for name in DEFAULT_FILENAMES:
            p = config_dir() / name
            if p.is_file():
                return p
    except Exception:  # noqa: BLE001
        pass
    return None


def _str_list(value: Any, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{what} must be a list of strings")
    out: list[str] = []
    for v in value:
        v = v.strip()
        if v and v not in out:
            out.append(v)
    return tuple(out)


def _dir_name(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _DIR_NAME.match(value.strip()) \
            or value.strip() in {".", ".."}:
        raise ValueError(f"{what} must be a single directory name, got {value!r}")
    return value.strip()


def _parse_rule(raw: Any) -> RouteRule:
    if not isinstance(raw, dict):
        raise ValueError("rule must be a mapping")
    project = _dir_name(raw.get("project"), "project")
    also = tuple(_dir_name(a, "also entry") for a in _str_list(raw.get("also"), "also"))
    match = raw.get("match") or {}
    if not isinstance(match, dict):
        raise ValueError("match must be a mapping")
    keywords = _str_list(match.get("keywords"), "match.keywords")
    prefixes = _str_list(match.get("prefixes"), "match.prefixes")
    if not keywords and not prefixes:
        raise ValueError("match needs at least one keyword or prefix")
    return RouteRule.build(project, also, keywords, prefixes)


def parse_config(data: Any, source: str = "") -> RouteConfig:
    """Validate parsed file content. Raises :class:`RouteConfigError` when the
    file as a whole is unusable; bad individual rules are skipped."""
    if not isinstance(data, dict):
        raise RouteConfigError("top level must be a mapping with 'rules'")
    rules_raw = data.get("rules")
    if not isinstance(rules_raw, list):
        raise RouteConfigError("'rules' must be a list")
    rules: list[RouteRule] = []
    for i, raw in enumerate(rules_raw):
        try:
            rules.append(_parse_rule(raw))
        except ValueError as exc:
            log.warning("project_routes: %s rule #%d skipped: %s", source, i, exc)
    default = data.get("default_project")
    if default is not None:
        try:
            default = _dir_name(default, "default_project")
        except ValueError as exc:
            raise RouteConfigError(str(exc)) from exc
    try:
        default_also = tuple(_dir_name(a, "default_also entry")
                             for a in _str_list(data.get("default_also"),
                                                "default_also"))
    except ValueError as exc:
        raise RouteConfigError(str(exc)) from exc
    min_score = data.get("min_score", 1)
    if isinstance(min_score, bool) or not isinstance(min_score, int) or min_score < 1:
        raise RouteConfigError("min_score must be a positive integer")
    if not rules and not default:
        raise RouteConfigError("no usable rules and no default_project")
    return RouteConfig(tuple(rules), default, default_also, min_score, source)


def _read(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    import yaml  # YAML is a superset of JSON, so .yaml/.yml/other all parse here
    return yaml.safe_load(text)


_cache: dict[str, tuple[float, RouteConfig | None]] = {}


def load_config(path: Path | None = None) -> RouteConfig | None:
    """The routing config, or None when not configured or unusable. Never
    raises. Re-read when the file's mtime changes, so editing the file takes
    effect on the next ticket without a restart."""
    path = path if path is not None else config_path()
    if path is None:
        return None
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        log.warning("project_routes: cannot read %s (%s) — routing off", path, exc)
        _cache.pop(key, None)
        return None
    hit = _cache.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    try:
        cfg: RouteConfig | None = parse_config(_read(path), key)
        log.info("project_routes: loaded %d rule(s) from %s (default=%s)",
                 len(cfg.rules), key, cfg.default_project or "-")
    except Exception as exc:  # noqa: BLE001 — a bad file must never crash the runner
        log.warning("project_routes: %s is invalid (%s) — routing off", key, exc)
        cfg = None
    _cache[key] = (mtime, cfg)
    return cfg


def route(title: str, body: str, root: str) -> RouteDecision | None:
    """Load the configured table and route one ticket. None when routing is
    off or nothing applies. Never raises."""
    try:
        cfg = load_config()
        if cfg is None:
            return None
        return choose_project(cfg, title or "", body or "", root)
    except Exception as exc:  # noqa: BLE001
        log.warning("project_routes: routing failed: %s", exc)
        return None


__all__ = ["ENV_VAR", "RouteConfig", "RouteConfigError", "RouteDecision",
           "RouteRule", "choose_project", "config_path", "keyword_pattern",
           "load_config", "parse_config", "route", "score_rule"]
