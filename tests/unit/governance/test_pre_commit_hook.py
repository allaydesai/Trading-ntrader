"""``.githooks/pre-commit`` gates real commits in the checkout being committed.

These tests copy the real hook into a throwaway repo (with a linked worktree and a
submodule), install it the way ``make install-hooks`` does (repo-local ``core.hooksPath``),
and make real ``git commit`` calls. A stub ``uv`` logs the directory and arguments of each
call and can simulate formatter rewrites and check failures.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
HOOK = REPO_ROOT / ".githooks" / "pre-commit"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="the hook needs bash")

# `uv run ruff format .` rewrites $FMT_FILE (relative to the hook's cwd) when it is set;
# the staged-content check and mypy exit with $FMT_CHECK_RC / $MYPY_RC.
STUB_UV = """#!/usr/bin/env bash
printf '%s|%s\\n' "$(pwd -P)" "$*" >> "$UVLOG"
case "$*" in
  "run ruff format .") [[ -n "$FMT_FILE" && -f "$FMT_FILE" ]] && echo formatted > "$FMT_FILE" ;;
  "run ruff format --check"*) cat > /dev/null; exit "${FMT_CHECK_RC:-0}" ;;
  "run mypy"*) exit "${MYPY_RC:-0}" ;;
esac
exit 0
"""


class Repo:
    """A main checkout with the hook installed, a linked worktree and a submodule."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "uv").write_text(STUB_UV)
        (bin_dir / "uv").chmod(0o755)
        self.log = tmp_path / "uv.log"
        # Isolate from the caller's git config and from any hook that is running us.
        base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env = {
            **base,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "UVLOG": str(self.log),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        self.main = (tmp_path / "main").resolve()
        self.git("init", "-q", "-b", "main", str(self.main))
        (self.main / ".githooks").mkdir()
        shutil.copy(HOOK, self.main / ".githooks" / "pre-commit")
        (self.main / "a.py").write_text("a = 1\n")
        self.git("-C", str(self.main), "add", ".")
        self.git("-C", str(self.main), "commit", "-q", "-m", "init")
        self.git("-C", str(self.main), "config", "core.hooksPath", ".githooks")
        self.worktree = (tmp_path / "wt").resolve()
        self.git("-C", str(self.main), "worktree", "add", "-q", "--detach", str(self.worktree))

    def git(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def commit(self, where: Path, **env: str) -> subprocess.CompletedProcess:
        self.log.write_text("")
        return self.git("-C", str(where), "commit", "-q", "-m", "x", **env)

    def uv_calls(self) -> list[tuple[str, str]]:
        return [tuple(line.split("|", 1)) for line in self.log.read_text().splitlines()]

    def committed(self, where: Path, path: str) -> str:
        return self.git("-C", str(where), "show", f"HEAD:{path}").stdout


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def _stage(where: Path, repo: Repo, name: str = "a.py", text: str = "a = 2\n") -> None:
    (where / name).write_text(text)
    assert repo.git("-C", str(where), "add", name).returncode == 0


def test_install_is_repo_local(repo):
    assert repo.git("-C", str(repo.main), "config", "--local", "core.hooksPath").stdout == (
        ".githooks\n"
    )


def test_gate_runs_ruff_and_mypy_in_the_main_checkout(repo):
    _stage(repo.main, repo)
    result = repo.commit(repo.main)
    assert result.returncode == 0, result.stderr
    calls = repo.uv_calls()
    assert {d for d, _ in calls} == {str(repo.main)}
    args = [a for _, a in calls]
    assert args == ["run ruff format .", "run ruff check . --fix", "run mypy src/core src/services"]


def test_a_linked_worktree_is_gated_in_its_own_toplevel(repo):
    sub = repo.worktree / "sub"
    sub.mkdir()
    _stage(repo.worktree, repo)
    result = repo.commit(sub)  # `git -C <wt>/sub commit`, issued from anywhere
    assert result.returncode == 0, result.stderr
    assert {d for d, _ in repo.uv_calls()} == {str(repo.worktree)}


def test_a_type_check_failure_blocks_the_commit(repo):
    head = repo.git("-C", str(repo.main), "rev-parse", "HEAD").stdout
    _stage(repo.main, repo)
    result = repo.commit(repo.main, MYPY_RC="1")
    assert result.returncode != 0
    assert "type check errors" in result.stderr
    assert repo.git("-C", str(repo.main), "rev-parse", "HEAD").stdout == head


def test_formatter_changes_to_a_fully_staged_file_are_restaged(repo):
    _stage(repo.main, repo)
    result = repo.commit(repo.main, FMT_FILE="a.py")
    assert result.returncode == 0, result.stderr
    assert repo.committed(repo.main, "a.py") == "formatted\n"


def test_partial_staged_file_with_unformatted_index_content_blocks(repo):
    _stage(repo.main, repo)
    (repo.main / "a.py").write_text("a = 2\nb = 3\n")  # unstaged hunk held back
    result = repo.commit(repo.main, FMT_FILE="a.py", FMT_CHECK_RC="1")
    assert result.returncode != 0
    assert "partially staged" in result.stderr


def test_partial_staged_file_with_formatted_index_content_commits_only_the_index(repo):
    _stage(repo.main, repo)
    (repo.main / "a.py").write_text("a = 2\nb = 3\n")
    result = repo.commit(repo.main, FMT_FILE="a.py")
    assert result.returncode == 0, result.stderr
    assert repo.committed(repo.main, "a.py") == "a = 2\n"


def test_no_verify_skips_the_gate(repo):
    _stage(repo.main, repo)
    repo.log.write_text("")
    result = repo.git("-C", str(repo.main), "commit", "-q", "--no-verify", "-m", "x")
    assert result.returncode == 0, result.stderr
    assert repo.uv_calls() == []


def test_a_submodule_commit_does_not_run_the_gate(repo):
    other = (repo.tmp / "other").resolve()
    repo.git("init", "-q", str(other))
    repo.git("-C", str(other), "commit", "-q", "--allow-empty", "-m", "init")
    added = repo.git(
        "-C",
        str(repo.main),
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(other),
        "custom",
    )
    assert added.returncode == 0, added.stderr
    _stage(repo.main / "custom", repo, "s.py", "s = 1\n")
    result = repo.commit(repo.main / "custom")
    assert result.returncode == 0, result.stderr
    assert repo.uv_calls() == []


def test_a_pathspec_commit_that_needs_formatting_is_blocked_not_split(repo):
    """`git commit <paths>` hands the hook a temporary index; restaging there would commit
    formatted bytes while the real index kept the unformatted ones for the next commit."""
    (repo.main / "a.py").write_text("a = 2\n")
    head = repo.git("-C", str(repo.main), "rev-parse", "HEAD").stdout
    repo.log.write_text("")
    result = repo.git("-C", str(repo.main), "commit", "-q", "-m", "x", "a.py", FMT_FILE="a.py")
    assert result.returncode != 0
    assert "git add" in result.stderr
    assert repo.git("-C", str(repo.main), "rev-parse", "HEAD").stdout == head


def test_a_pathspec_commit_with_nothing_to_format_goes_through(repo):
    (repo.main / "a.py").write_text("a = 2\n")
    result = repo.git("-C", str(repo.main), "commit", "-q", "-m", "x", "a.py")
    assert result.returncode == 0, result.stderr
    assert repo.committed(repo.main, "a.py") == "a = 2\n"


def test_a_non_ascii_path_is_restaged(repo):
    _stage(repo.main, repo, "é.py", "e = 1\n")
    result = repo.commit(repo.main, FMT_FILE="é.py")
    assert result.returncode == 0, result.stderr
    assert repo.committed(repo.main, "é.py") == "formatted\n"
