#!/usr/bin/env bash
set -eo pipefail

INPUT=$(cat)
COMMAND=$(echo "$INPUT" | jq -r '.tool_input.command // empty')
[[ -z "$COMMAND" ]] && exit 0

# --- Destructive commands ---
if echo "$COMMAND" | grep -qE 'git\s+reset\s+--hard'; then
  echo "BLOCKED: 'git reset --hard' destroys uncommitted changes." >&2; exit 2
fi
if echo "$COMMAND" | grep -qE 'git\s+clean\s+-[a-zA-Z]*f'; then
  echo "BLOCKED: 'git clean -f' deletes untracked files." >&2; exit 2
fi
if echo "$COMMAND" | grep -qE 'git\s+push\s+.*--force.*\s+(main|master)'; then
  echo "BLOCKED: Force-push to main/master is prohibited." >&2; exit 2
fi
if echo "$COMMAND" | grep -qiE 'DROP\s+(TABLE|DATABASE)|TRUNCATE\s+TABLE'; then
  echo "BLOCKED: Destructive SQL operations not allowed." >&2; exit 2
fi

# --- UV-only enforcement ---
if echo "$COMMAND" | grep -qE '(^|\s|&&|\|)pip\s+install'; then
  echo "BLOCKED: Use 'uv add <package>' instead of pip install." >&2; exit 2
fi
if echo "$COMMAND" | grep -qE '(sed|awk|echo|tee).*pyproject\.toml'; then
  echo "BLOCKED: Don't edit pyproject.toml directly. Use 'uv add/remove'." >&2; exit 2
fi

# The ruff/mypy commit gate lives in the git pre-commit hook (.githooks/pre-commit,
# installed by `make install-hooks`). Git runs it only on a real commit, in the worktree
# being committed, so this guard no longer matches "git commit" in command text.

exit 0
