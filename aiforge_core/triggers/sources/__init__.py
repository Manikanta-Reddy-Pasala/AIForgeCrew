"""One adapter per tracker. All of them speak the shapes in
:mod:`aiforge_core.triggers.model` and reach the tracker only through
:mod:`aiforge_core.triggers.http`."""
from __future__ import annotations

from aiforge_core.triggers.sources.base import Source


def make(name: str, cfg: dict) -> Source:
    """The adapter for ``name`` with its trigger settings."""
    if name == "jira":
        from aiforge_core.triggers.sources.jira import JiraSource
        return JiraSource(cfg)
    if name == "gitlab":
        from aiforge_core.triggers.sources.gitlab import GitlabSource
        return GitlabSource(cfg)
    if name == "github":
        from aiforge_core.triggers.sources.github import GithubSource
        return GithubSource(cfg)
    raise ValueError(f"unknown trigger source {name!r}")


__all__ = ["Source", "make"]
