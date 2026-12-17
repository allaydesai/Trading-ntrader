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

# --- Pre-commit quality gate ---
#
# NOTE ON THE $(...) IDIOM BELOW: `set -e` is active, so a bare
# `OUT=$(failing-cmd)` assignment aborts the whole script at that line — the
# following `$?` check never runs and the hook exits 1 instead of 2. Only exit 2
# blocks a tool call, so writing it that way silently disables the gate. Every
# capture here must stay inside an `if ! OUT=$(...)` condition, where `set -e` is
# suppressed. Same idiom as .githooks/pre-commit.
#
# WHICH REPO: the gate must check the repo the commit lands in, not
# $CLAUDE_PROJECT_DIR — a session in the main checkout can commit in a linked
# worktree. Start from the hook input's cwd (the shell's directory), follow every
# `cd <dir>` before the commit and any `git -C <dir>`, and gate that repo's toplevel.
# A directory built at run time ("$WT", $(...)) cannot be known here; the cwd is used
# instead. The gate is NTrader's (mypy src/core ...), so it only runs for a checkout
# of this repository: a submodule, another repo or a not-yet-created repo is skipped.
DIR_ARG='("[^"]+"|'"'"'[^'"'"']+'"'"'|[^[:space:];&|()]+)'
GIT_OPT="-C[[:space:]]+$DIR_ARG|-c[[:space:]]+[^[:space:]]+|--[^[:space:]]+"
GIT_COMMIT_RE="(^|[[:space:];&|(])git(([[:space:]]+($GIT_OPT))*)[[:space:]]+commit"
GIT_COMMIT_RE+="([[:space:]]|$)"
CD_RE="(^|[;&|(])[[:space:]]*cd[[:space:]]+$DIR_ARG[[:space:]]*(&&|;|$)"

# Print <base>/<arg> (or <arg> if absolute), unquoted; fail if <arg> is not literal.
join_dir() {
  local arg="${2#[\"\']}"; arg="${arg%[\"\']}"
  [[ "$arg" == *[\$\`]* ]] && return 1
  [[ "$arg" == "~" || "$arg" == "~/"* ]] && arg="$HOME${arg#\~}"
  if [[ "$arg" == /* ]]; then printf '%s' "$arg"; else printf '%s' "$1/$arg"; fi
}

# Print the directory the first `git ... commit` in $COMMAND runs in.
commit_dir() {
  local dir="$1" prefix opts
  [[ "$COMMAND" =~ $GIT_COMMIT_RE ]] || { printf '%s' "$dir"; return; }
  opts="${BASH_REMATCH[2]}"
  prefix="${COMMAND%%"${BASH_REMATCH[0]}"*}"
  while [[ "$prefix" =~ $CD_RE ]]; do
    dir=$(join_dir "$dir" "${BASH_REMATCH[2]}") || { printf '%s' "$1"; return; }
    prefix="${prefix#*"${BASH_REMATCH[0]}"}"
  done
  while [[ "$opts" =~ -C[[:space:]]+$DIR_ARG ]]; do
    dir=$(join_dir "$dir" "${BASH_REMATCH[1]}") || { printf '%s' "$1"; return; }
    opts="${opts#*"${BASH_REMATCH[0]}"}"
  done
  printf '%s' "$dir"
}

if [[ "$COMMAND" =~ $GIT_COMMIT_RE ]]; then
  BASE_DIR=$(echo "$INPUT" | jq -r '.cwd // empty')
  BASE_DIR="${BASE_DIR:-${CLAUDE_PROJECT_DIR:-$PWD}}"
  TARGET_DIR=$(commit_dir "$BASE_DIR")
  PROJECT_DIR=$(git -C "$TARGET_DIR" rev-parse --show-toplevel 2>/dev/null) || exit 0
  HOOK_REPO=$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --path-format=absolute \
    --git-common-dir 2>/dev/null) || HOOK_REPO=""
  TARGET_REPO=$(git -C "$PROJECT_DIR" rev-parse --path-format=absolute --git-common-dir) \
    || exit 0
  [[ -n "$HOOK_REPO" && "$TARGET_REPO" != "$HOOK_REPO" ]] && exit 0
  cd "$PROJECT_DIR"

  # Snapshot the staged set BEFORE formatting. Only files already in the index can
  # land in this commit, so they are the only ones this gate may block on. Anything
  # else the formatter touches belongs to the working tree and is left alone — that
  # is what allows a partial commit (stage a subset, commit, repeat).
  # bash 3.2 on macOS has no associative arrays, hence the temp file.
  SNAP=$(mktemp -t bashguard.XXXXXX) || { echo "PRE-COMMIT: mktemp failed." >&2; exit 2; }
  trap 'rm -f "$SNAP"' EXIT

  git diff --cached --name-only --diff-filter=ACMR 2>/dev/null | while IFS= read -r f; do
    [[ -z "$f" || ! -f "$f" ]] && continue
    # "partial" = the file has unstaged edits too, so re-staging it after the
    # formatter runs would sweep in hunks the user deliberately held back.
    if git diff --quiet -- "$f" 2>/dev/null; then state=clean; else state=partial; fi
    printf '%s\t%s\t%s\n' "$(git hash-object -- "$f")" "$state" "$f"
  done > "$SNAP"

  if ! FORMAT_OUTPUT=$(uv run ruff format . 2>&1); then
    echo "PRE-COMMIT: ruff format failed:" >&2
    echo "$FORMAT_OUTPUT" >&2; exit 2
  fi

  if ! LINT_OUTPUT=$(uv run ruff check . --fix 2>&1); then
    echo "PRE-COMMIT: Unfixable lint errors. Fix before committing:" >&2
    echo "$LINT_OUTPUT" >&2; exit 2
  fi

  # Reconcile only what the formatter actually changed, and only among staged files.
  RESTAGE=""; CONFLICT=""
  while IFS=$'\t' read -r before_hash state f; do
    [[ -z "$f" || ! -f "$f" ]] && continue
    [[ "$(git hash-object -- "$f")" == "$before_hash" ]] && continue
    if [[ "$state" == "clean" ]]; then
      RESTAGE="${RESTAGE}${f}"$'\n'
    else
      CONFLICT="${CONFLICT}${f}"$'\n'
    fi
  done < "$SNAP"

  # A partially-staged file cannot be re-staged safely (that would sweep in the hunks
  # the user held back), but it also does not need to be: what gets committed is the
  # INDEX content, not the worktree the formatter just rewrote. So check the staged
  # bytes directly and only block when those are genuinely unformatted.
  BAD=""
  while IFS= read -r f; do
    [[ -z "$f" ]] && continue
    case "$f" in
      *.py|*.pyi) ;;
      *) continue ;;   # ruff format only rewrites Python; nothing to verify
    esac
    if ! git cat-file -p ":$f" 2>/dev/null \
         | uv run ruff format --check --stdin-filename "$f" - >/dev/null 2>&1; then
      BAD="${BAD}${f}"$'\n'
    fi
  done <<< "$CONFLICT"

  if [[ -n "$BAD" ]]; then
    echo "PRE-COMMIT: these files are partially staged AND their staged content is" >&2
    echo "unformatted, so the commit would land unformatted code:" >&2
    printf '%s' "$BAD" >&2
    echo "The hook cannot fix this for you — re-staging would pull in the unstaged" >&2
    echo "hunks you held back. Either 'git add' the formatted file in full, or stash" >&2
    echo "the work-in-progress hunks and retry." >&2; exit 2
  fi

  if [[ -n "$RESTAGE" ]]; then
    while IFS= read -r f; do
      [[ -n "$f" ]] && git add -- "$f"
    done <<< "$RESTAGE"
    echo "PRE-COMMIT: re-staged formatter changes in:"
    printf '%s' "$RESTAGE"
  fi

  if ! MYPY_OUTPUT=$(uv run mypy src/core src/services 2>&1); then
    echo "PRE-COMMIT: Type check errors. Fix before committing:" >&2
    echo "$MYPY_OUTPUT" >&2; exit 2
  fi
fi

exit 0
