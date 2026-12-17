"""The commit gate in ``.claude/hooks/bash-guard.sh`` checks the repo the commit lands in.

The hook used to ``cd`` into ``$CLAUDE_PROJECT_DIR`` (the main checkout) before running
ruff and mypy, so a ``git commit`` issued from a linked worktree was gated against the
main checkout's index and tree, not the worktree's. These tests copy the real script
into a throwaway repo with a linked worktree, and drive it with a stub ``uv`` that
records the directory it was run in.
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


def _git(*args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
    )


class Repos:
    """A main checkout holding the hook, a linked worktree of it, and an unrelated repo."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.main = (tmp_path / "main").resolve()
        self.main.mkdir()
        _git("init", "-q", str(self.main))
        self.hook = self.main / ".claude" / "hooks" / "bash-guard.sh"
        self.hook.parent.mkdir(parents=True)
        shutil.copy(HOOK, self.hook)
        _git("-C", str(self.main), "add", ".")
        _git("-C", str(self.main), "commit", "-q", "-m", "init")
        self.worktree = (tmp_path / "wt").resolve()
        _git("-C", str(self.main), "worktree", "add", "-q", "--detach", str(self.worktree))
        self.other = (tmp_path / "other").resolve()
        self.other.mkdir()
        _git("init", "-q", str(self.other))

    def run(self, command: str, cwd: Path | None = None) -> list[str]:
        """Run the hook as Claude Code would; return the dirs the stub ``uv`` ran in."""
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        log = self.tmp / "uv.log"
        log.write_text("")
        stub = bin_dir / "uv"
        stub.write_text('#!/usr/bin/env bash\npwd -P >> "$UVLOG"\nexit 0\n')
        stub.chmod(0o755)
        payload: dict = {"tool_name": "Bash", "tool_input": {"command": command}}
        if cwd is not None:
            payload["cwd"] = str(cwd)
        result = subprocess.run(
            ["bash", str(self.hook)],
            input=json.dumps(payload),
            cwd=self.main,
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "UVLOG": str(log),
                "CLAUDE_PROJECT_DIR": str(self.main),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return sorted(set(log.read_text().split()))


@pytest.fixture
def repos(tmp_path: Path) -> Repos:
    return Repos(tmp_path)


def test_gate_runs_in_the_hook_input_cwd(repos):
    assert repos.run("git commit -m x", cwd=repos.worktree) == [str(repos.worktree)]


def test_gate_runs_in_the_repo_toplevel_from_a_subdirectory(repos):
    sub = repos.worktree / "src"
    sub.mkdir()
    assert repos.run("git commit -m x", cwd=sub) == [str(repos.worktree)]


@pytest.mark.parametrize(
    "template",
    [
        "cd {wt} && git commit -m x",
        'cd "{wt}" && git add . && git commit -m x',
        "cd '{wt}'; git commit -m x",
        "git status && cd {wt} && git commit -m x",
        "(cd {wt} && git commit -m x)",
        "cd {tmp} && cd wt && git commit -m x",
        "git -C {wt} commit -m x",
        'git -C "{wt}" commit -m x',
        "git -c user.name=x -C {wt} --no-pager commit -m x",
        "cd {wt}/sub && git -C .. commit -m x",
    ],
)
def test_gate_follows_a_directory_named_in_the_command(repos, template):
    (repos.worktree / "sub").mkdir()
    command = template.format(wt=repos.worktree, tmp=repos.tmp)
    assert repos.run(command, cwd=repos.main) == [str(repos.worktree)]


@pytest.mark.parametrize(
    "command",
    ['cd "$WT" && git commit -m x', 'git -C "$(pwd)" commit -m x', "cd `pwd` && git commit"],
)
def test_a_directory_built_at_run_time_falls_back_to_the_cwd(repos, command):
    assert repos.run(command, cwd=repos.worktree) == [str(repos.worktree)]


def test_gate_falls_back_to_project_dir_without_a_cwd(repos):
    assert repos.run("git commit -m x") == [str(repos.main)]


@pytest.mark.parametrize(
    "template",
    [
        "cd {other} && git commit -m x",  # another repo, or a submodule
        "git -C {other} commit -m x",
        "cd {tmp}/new && git init && git commit -m x",  # repo does not exist yet
    ],
)
def test_commits_outside_this_repository_skip_the_gate(repos, template):
    command = template.format(other=repos.other, tmp=repos.tmp)
    assert repos.run(command, cwd=repos.main) == []


def test_commits_in_a_submodule_skip_the_gate(repos):
    _git("-C", str(repos.other), "commit", "-q", "--allow-empty", "-m", "init")
    _git(
        "-C",
        str(repos.main),
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(repos.other),
        "custom",
    )
    assert repos.run("cd custom && git commit -m x", cwd=repos.main) == []


@pytest.mark.parametrize("command", ["git status", "git commit-tree x", "echo legit commits"])
def test_non_commit_commands_skip_the_gate(repos, command):
    assert repos.run(command, cwd=repos.worktree) == []
