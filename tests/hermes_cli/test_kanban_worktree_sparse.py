"""Sparse worktrees: a big asset repo must not be fully checked out per parallel card."""
import os
import subprocess

import pytest
from types import SimpleNamespace

from hermes_cli import kanban_db_workspace as ws


def _git(cwd, *a):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


def test_sparse_worktree_checks_out_only_listed_dirs(tmp_path):
    repo = tmp_path / "repo"
    for d in ("core", "games/a", "games/b"):
        (repo / d).mkdir(parents=True)
        (repo / d / "f.txt").write_text(d)
    (repo / "AGENTS.md").write_text("root")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")

    task = SimpleNamespace(body="x\nSPARSE=core games/a\ny")
    sparse = ws._task_sparse(task, repo)
    assert sparse == ("core", "games/a")
    wt = repo / ".worktrees" / "t1"
    ws._ensure_git_worktree(repo, wt, "wt/t1", (), sparse)
    assert (wt / "core/f.txt").exists() and (wt / "games/a/f.txt").exists()
    assert (wt / "AGENTS.md").exists()
    assert not (wt / "games/b").exists()

    # no SPARSE line and no repo config -> full checkout (old behaviour)
    assert ws._task_sparse(SimpleNamespace(body="nada"), repo) == ()
    _git(repo, "config", "hermes.worktreeSparse", "core")
    assert ws._task_sparse(SimpleNamespace(body=""), repo) == ("core",)


@pytest.mark.skipif(os.name != "nt", reason="junction is Windows-only")
def test_merged_local_worktree_is_removed_without_emptying_junction(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("a")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    shared = tmp_path / "shared_nm"
    shared.mkdir()
    (shared / "keep.js").write_text("x")
    (repo / ".gitignore").write_text("node_modules\n.worktrees\n")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "ign")

    def mk(name):
        wt = repo / ".worktrees" / name
        ws._ensure_git_worktree(repo, wt, f"wt/{name}", ())
        (wt / "b.txt").write_text(name)
        _git(wt, "add", ".")
        _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", name)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(wt / "node_modules"), str(shared)], check=True, capture_output=True)
        return wt

    merged = mk("m1")
    _git(repo, "merge", "--ff-only", "-q", "wt/m1")
    ws._cleanup_worktree_workspace("m1", str(merged))
    assert not merged.exists()
    assert (shared / "keep.js").exists()

    unmerged = mk("u1")
    ws._cleanup_worktree_workspace("u1", str(unmerged))
    assert unmerged.exists()  # local-only work not in HEAD is preserved
