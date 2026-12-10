"""Unit tests for the live_verifier stage.

Covers:
  * Recipe loader picks the project-specific markdown when present
    and falls back to ``_default.md`` (then to an inline stub) when
    the file is missing.
  * ``adk_runner._extract_live_verifier`` parses the fenced ```json```
    block the agent is told to emit and survives extra prose around
    it; returns ``None`` cleanly on garbage / missing state.
"""
from __future__ import annotations

from pathlib import Path

import pytest


_VERIFY_MD = {
    "OrderService": ("# Live verify — OrderService\n\nkubectl port-forward svc/orders "
                     "8080:8080, then curl -s -o /dev/null -w '%{http_code}' and "
                     "emit the verdict JSON.\n"),
    "BillingConnector": ("# Live verify — BillingConnector\n\nThe service runs on a "
                         "Windows host: emit a live_handoff block.\n"),
}
_DEPLOY_MD = {
    "OrderService": ("# Deploy — OrderService\n\nWait for the tekton pipeline, then the "
                     "argocd sync; skip unless ${AIFORGE_AUTO_MERGE:-0} = 1.\n"),
    "BillingConnector": ("# Deploy — BillingConnector\n\nWindows host; hand off. "
                         "Gated by AIFORGE_AUTO_MERGE.\n"),
}


@pytest.fixture(autouse=True)
def _user_recipes(tmp_path, monkeypatch):
    """Project recipes live in the per-user config folder, not the package."""
    cfg = tmp_path / "cfg"
    for kind, docs in (("live_verify", _VERIFY_MD), ("deploy", _DEPLOY_MD)):
        d = cfg / "recipes" / kind
        d.mkdir(parents=True)
        for name, body in docs.items():
            (d / f"{name}.md").write_text(body, encoding="utf-8")
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(cfg))
    return cfg


def test_recipe_loader_returns_project_specific_when_present() -> None:
    from aiforge_core.agents import live_verifier as lv

    md = lv.load_recipe("OrderService")
    assert "OrderService" in md
    assert "port-forward" in md
    assert "verdict" in md.lower()


def test_recipe_loader_returns_second_project_recipe() -> None:
    from aiforge_core.agents import live_verifier as lv

    md = lv.load_recipe("BillingConnector")
    assert "BillingConnector" in md
    assert "live_handoff" in md


def test_package_ships_only_default_recipes() -> None:
    from aiforge_core.agents import live_verifier as lv

    assert sorted(p.name for p in lv._VERIFY_DIR.glob("*.md")) == ["_default.md"]
    assert sorted(p.name for p in lv._DEPLOY_DIR.glob("*.md")) == ["_default.md"]


def test_user_default_overrides_packaged_default(_user_recipes) -> None:
    from aiforge_core.agents import live_verifier as lv

    (_user_recipes / "recipes" / "live_verify" / "_default.md").write_text(
        "# host default verify\n", encoding="utf-8")
    assert lv.load_recipe("NoSuchRepo_xyzzy") == "# host default verify\n"


def test_recipe_loader_falls_back_to_default() -> None:
    from aiforge_core.agents import live_verifier as lv

    md = lv.load_recipe("NoSuchRepo_xyzzy")
    assert "generic" in md.lower() or "default" in md.lower()


def test_recipe_loader_handles_none_project() -> None:
    from aiforge_core.agents import live_verifier as lv

    md = lv.load_recipe(None)
    assert isinstance(md, str)
    assert md


def test_extract_live_verifier_parses_fenced_json() -> None:
    from aiforge_core.runtime import adk_runner

    raw = (
        "Ran ./mvnw test, exit 0.\n\n"
        "```json\n"
        '{"ok": true, "rationale": "47 tests passed", "evidence": ["BUILD SUCCESS"]}\n'
        "```\n"
    )
    out = adk_runner._extract_live_verifier({"live_verifier_verdict": raw})
    assert out is not None
    assert out["ok"] is True
    assert "47 tests" in out["rationale"]


def test_extract_live_verifier_picks_last_block_when_multiple() -> None:
    from aiforge_core.runtime import adk_runner

    raw = (
        "First attempt:\n"
        "```json\n"
        '{"ok": false, "rationale": "interim"}\n'
        "```\n"
        "Retried, final:\n"
        "```json\n"
        '{"ok": true, "rationale": "final"}\n'
        "```\n"
    )
    out = adk_runner._extract_live_verifier({"live_verifier_verdict": raw})
    assert out is not None
    assert out["ok"] is True
    assert out["rationale"] == "final"


def test_extract_live_verifier_handles_raw_dict() -> None:
    from aiforge_core.runtime import adk_runner

    out = adk_runner._extract_live_verifier({
        "live_verifier_verdict": {"ok": False, "rationale": "boot timed out"},
    })
    assert out == {"ok": False, "rationale": "boot timed out"}


def test_extract_live_verifier_returns_none_for_garbage() -> None:
    from aiforge_core.runtime import adk_runner

    for v in (None, "", "no json here", "```not actually json```", 42):
        assert adk_runner._extract_live_verifier(
            {"live_verifier_verdict": v},
        ) is None


def test_extract_live_verifier_returns_none_when_missing() -> None:
    from aiforge_core.runtime import adk_runner

    assert adk_runner._extract_live_verifier({}) is None


# ── stage attribution ─────────────────────────────────────────────────


def test_resolve_stage_attribution_returns_model_provider() -> None:
    from aiforge_core.runtime import observability as o

    attr = o._resolve_stage_attribution("doer")
    assert attr["effective_provider"] in {"local", "openai_compatible",
                                          "ollama_cloud", "openrouter"}
    assert attr["model_configured"] is not None
    # No leading slash — long LM Studio paths are stripped to the leaf.
    assert not (attr["model_configured"] or "").startswith("/")


def test_resolve_stage_attribution_force_provider_wins(monkeypatch) -> None:
    from aiforge_core.runtime import observability as o, pipeline as p

    monkeypatch.setattr(p, "_FORCE_PROVIDER", "ollama_cloud")
    attr = o._resolve_stage_attribution("doer")
    assert attr["effective_provider"] == "ollama_cloud"
    assert attr["force_provider"] == "ollama_cloud"


def test_resolve_stage_attribution_unknown_role_returns_safe_default() -> None:
    from aiforge_core.runtime import observability as o

    attr = o._resolve_stage_attribution("__not_a_role__")
    assert attr["effective_provider"] == "unknown"


# ── deploy recipe loader ──────────────────────────────────────────────


def test_load_deploy_recipe_project_has_tekton_steps() -> None:
    from aiforge_core.agents import live_verifier as lv

    md = lv.load_deploy_recipe("OrderService")
    assert "tekton" in md.lower()
    assert "argocd" in md.lower()
    assert "AIFORGE_AUTO_MERGE" in md


def test_load_deploy_recipe_windows_project_emits_handoff() -> None:
    from aiforge_core.agents import live_verifier as lv

    md = lv.load_deploy_recipe("BillingConnector")
    assert "windows" in md.lower()
    assert "AIFORGE_AUTO_MERGE" in md


def test_load_deploy_recipe_falls_back_to_default() -> None:
    from aiforge_core.agents import live_verifier as lv

    md = lv.load_deploy_recipe("NoSuchRepo")
    assert "AIFORGE_AUTO_MERGE" in md


def test_live_verifier_prompt_contains_both_sections() -> None:
    from aiforge_core.agents import live_verifier as lv

    prompt = lv._prompt_for_project("OrderService")
    # Both placeholders resolved (no unfilled braces left).
    assert "{deploy_md}" not in prompt
    assert "{recipe_md}" not in prompt
    # Deploy section appears BEFORE Verify section in prompt order.
    assert prompt.index("### Deploy") < prompt.index("### Verify")
    # Both project recipes actually inlined.
    assert "tekton" in prompt.lower()
    assert "port-forward" in prompt.lower()


# ── ADK templating bypass (regression) ──────────────────────────


def test_live_verifier_instruction_is_callable_not_templated() -> None:
    """An early ticket blocked with 'Context variable not found: http_code' because
    the recipe's ``%{http_code}`` was treated as an ADK state var. The
    live_verifier must pass its prompt as an InstructionProvider
    callable so braces survive verbatim."""
    from aiforge_core.runtime import pipeline

    lv = pipeline.build_live_verifier_agent(project="OrderService")
    inst = lv.instruction
    assert callable(inst), "instruction must be a provider callable"
    rendered = inst(None)
    # The exact tokens that broke that ticket must be present untouched.
    assert "%{http_code}" in rendered
    assert "${AIFORGE_AUTO_MERGE:-0}" in rendered or "AIFORGE_AUTO_MERGE" in rendered


def test_the_verifier_gets_one_bash_tool() -> None:
    """The run_shell ``bash`` alias shared the real tool's name: the verifier
    filtered by name and got two ``bash`` tools."""
    pytest.importorskip("google.adk")
    from aiforge_core.agents import live_verifier
    names = [getattr(t, "name", "") for t in live_verifier._tools_factory()]
    assert names.count("bash") == 1, names
    assert "file_read" in names
