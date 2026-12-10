"""A child ticket with no project runs in its ROOT's repo (it shares the root's
worktree), and the branch chosen for a run is the one the PR step pushes on
that same run — not only on reruns that read it back from the store."""
import os
import types

import pytest


def _t(**kw):
    base = {"id": 1, "identifier": "T-1", "title": "root work", "body": "",
            "project": "", "parent_id": None, "branch": None}
    base.update(kw)
    return types.SimpleNamespace(**base)


@pytest.fixture
def ws(monkeypatch, tmp_path):
    from aiforge_core.runtime import workspace as w
    base = tmp_path / "codeRepo"
    for name in ("RepoA", "RepoB"):
        (base / name / ".git").mkdir(parents=True)
    monkeypatch.setenv("AIFORGE_WORKTREE_ROOT", str(base))
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path / "cfg"))
    return w, base


def test_a_child_without_a_project_uses_the_roots_repo(ws):
    w, base = ws
    root = _t(project="RepoA")
    child = _t(id=2, identifier="T-2", parent_id=1,
               title="also touch RepoB docs", body="see RepoB")
    got = w._repo_dir_for(child, root)
    assert os.path.basename(got.rstrip("/")) == "RepoA"


def test_a_child_with_its_own_project_keeps_it(ws):
    w, base = ws
    root = _t(project="RepoA")
    child = _t(id=2, identifier="T-2", parent_id=1, project="RepoB")
    got = w._repo_dir_for(child, root)
    assert os.path.basename(got.rstrip("/")) == "RepoB"


def test_a_root_ticket_resolves_on_its_own(ws):
    w, base = ws
    root = _t(project="RepoB")
    assert os.path.basename(w._repo_dir_for(root, root).rstrip("/")) == "RepoB"


def test_the_chosen_branch_is_set_on_the_ticket_in_memory(ws, monkeypatch):
    w, _ = ws
    saved = []
    monkeypatch.setattr(w.tickets, "set_branch",
                        lambda tid, br: saved.append((tid, br)))
    t = _t()
    w._persist_branch(t, "aiforge/T-1-root-work")
    assert t.branch == "aiforge/T-1-root-work"
    assert saved == [(1, "aiforge/T-1-root-work")]


def test_a_failed_branch_write_still_sets_it_in_memory(ws, monkeypatch):
    w, _ = ws
    monkeypatch.setattr(w.tickets, "set_branch",
                        lambda tid, br: (_ for _ in ()).throw(RuntimeError("db")))
    t = _t()
    w._persist_branch(t, "aiforge/T-1-root-work")
    assert t.branch == "aiforge/T-1-root-work"
