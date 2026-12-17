"""``.claude/hooks/bash-guard.sh`` blocks destructive commands but no longer gates commits.

The ruff/mypy commit gate used to live here, matched against the command text, and ran in
``$CLAUDE_PROJECT_DIR`` (the main checkout) even for a commit in a linked worktree. It now
lives in ``.githooks/pre-commit`` (see ``test_pre_commit_hook.py``), so the guard must not
run ``uv`` for any command, and must keep its other protections.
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


def _run(tmp_path: Path, command: str) -> tuple[int, str, list[str]]:
    """Run the guard as Claude Code would; return (exit code, stderr, stub ``uv`` calls)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "uv.log"
    log.write_text("")
    stub = bin_dir / "uv"
    stub.write_text('#!/usr/bin/env bash\necho "$*" >> "$UVLOG"\nexit 0\n')
    stub.chmod(0o755)
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path)}
    result = subprocess.run(
        ["bash", str(HOOK)],
        input=json.dumps(payload),
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "UVLOG": str(log),
            "CLAUDE_PROJECT_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode, result.stderr, log.read_text().splitlines()


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m x",
        "cd /tmp/wt && git add . && git commit -m x",
        "git -C /tmp/wt commit -m x",
        "gh pr create --body 'run git commit first'",
    ],
)
def test_commit_commands_pass_without_running_a_gate(tmp_path, command):
    code, stderr, uv_calls = _run(tmp_path, command)
    assert code == 0, stderr
    assert uv_calls == []


@pytest.mark.parametrize(
    "command",
    [
        "git reset --hard HEAD~1",
        "git clean -fd",
        "git push origin --force main",
        "psql -c 'DROP TABLE trades'",
        "pip install requests",
        "sed -i 's/a/b/' pyproject.toml",
    ],
)
def test_destructive_commands_are_still_blocked(tmp_path, command):
    code, stderr, uv_calls = _run(tmp_path, command)
    assert code == 2
    assert "BLOCKED" in stderr
    assert uv_calls == []


@pytest.mark.parametrize("command", ["git status", "ls", "uv run pytest tests/unit"])
def test_ordinary_commands_pass(tmp_path, command):
    code, stderr, _ = _run(tmp_path, command)
    assert code == 0, stderr
