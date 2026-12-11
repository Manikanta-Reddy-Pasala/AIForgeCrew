"""Agents as code: versioned agent definitions, a headless runner and evals.

* ``schema``  — ``.aiforge/agents/<name>.yaml`` (repo) and
  ``$AIFORGE_CONFIG_DIR/agents/<name>.yaml`` (global): load + strict validation.
* ``runner``  — run a definition through the chat agent loop, unattended, with
  its tool allowlist enforced at call time (``policy``).
* ``runs``    — run records + transcripts under ``$AIFORGE_CONFIG_DIR/agent_runs``.
* ``evals``   — ``<name>.evals.yaml``: cases in fresh temp workspaces, checks,
  pass rate, JSON + markdown report, CI exit code.
* ``deploy``  — cron triggers in the jobs scheduler, webhook secrets.

Surfaces: ``/api/agent-defs`` (api/routes/agent_defs.py), ``aiforge agents``
(packages/aiforge_cli), ``python -m aiforge_core.agent_defs`` (in the sandbox /
CI) and the ``aiforge_sdk`` package. Docs: docs/AGENTS_AS_CODE.md.
"""
