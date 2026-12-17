"""The commit gate in ``.claude/hooks/bash-guard.sh`` checks the repo the commit lands in.

The hook used to ``cd`` into ``$CLAUDE_PROJECT_DIR`` (the main checkout) before running
ruff and mypy, so a ``git commit`` issued from a linked worktree was gated against the
main checkout's index and tree, not the worktree's. These tests drive the real script
with a stub ``uv`` that records the directory it was run in.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
HOOK = REPO_ROOT / ".claude" / "hooks" / "bash-guard.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the hook needs bash and jq",
)


def _git_repo(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path.resolve()


def _run_hook(payload: dict, *, project_dir: Path, tmp_path: Path) -> list[str]:
    """Run the hook from ``project_dir`` and return the dirs the stub ``uv`` ran in."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "uv.log"
    log.write_text("")
    stub = bin_dir / "uv"
    stub.write_text('#!/usr/bin/env bash\npwd -P >> "$UVLOG"\nexit 0\n')
    stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "UVLOG": str(log),
        "CLAUDE_PROJECT_DIR": str(project_dir),
    }
    result = subprocess.run(
        ["bash", str(HOOK)],
        input=json.dumps(payload),
        cwd=project_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return log.read_text().split()


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path]:
    return _git_repo(tmp_path / "main"), _git_repo(tmp_path / "worktree")


def _commit(command: str, cwd: Path | None = None) -> dict:
    payload: dict = {"tool_name": "Bash", "tool_input": {"command": command}}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return payload


def test_gate_runs_in_the_hook_input_cwd(repos, tmp_path):
    main, worktree = repos
    ran_in = _run_hook(
        _commit("git commit -m x", cwd=worktree), project_dir=main, tmp_path=tmp_path
    )
    assert ran_in and set(ran_in) == {str(worktree)}


def test_gate_runs_in_the_repo_toplevel_from_a_subdirectory(repos, tmp_path):
    main, worktree = repos
    sub = worktree / "src"
    sub.mkdir()
    ran_in = _run_hook(_commit("git commit -m x", cwd=sub), project_dir=main, tmp_path=tmp_path)
    assert ran_in and set(ran_in) == {str(worktree)}


@pytest.mark.parametrize(
    "template",
    [
        "cd {wt} && git commit -m x",
        'cd "{wt}" && git add . && git commit -m x',
        "cd '{wt}'; git commit -m x",
        "git -C {wt} commit -m x",
        'git -C "{wt}" commit -m x',
    ],
)
def test_gate_follows_a_directory_named_in_the_command(repos, tmp_path, template):
    main, worktree = repos
    command = template.format(wt=worktree)
    ran_in = _run_hook(_commit(command, cwd=main), project_dir=main, tmp_path=tmp_path)
    assert ran_in and set(ran_in) == {str(worktree)}


def test_gate_falls_back_to_project_dir_without_a_cwd(repos, tmp_path):
    main, _ = repos
    ran_in = _run_hook(_commit("git commit -m x"), project_dir=main, tmp_path=tmp_path)
    assert ran_in and set(ran_in) == {str(main)}


def test_non_commit_commands_skip_the_gate(repos, tmp_path):
    main, worktree = repos
    ran_in = _run_hook(_commit("git status", cwd=worktree), project_dir=main, tmp_path=tmp_path)
    assert ran_in == []
