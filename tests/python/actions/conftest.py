"""Actions tests: config dir + db in a temp dir, no env interval override,
and fake sources cleaned out of the registry after each test."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def actions_env(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AIFORGE_ACTIONS_DB_PATH", str(tmp_path / "actions.db"))
    monkeypatch.delenv("AIFORGE_ACTIONS_SCAN_S", raising=False)
    from aiforge_core.actions import sources
    sources._load_builtin()
    before = dict(sources._REGISTRY)
    yield tmp_path
    sources._REGISTRY.clear()
    sources._REGISTRY.update(before)
