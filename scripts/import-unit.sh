#!/usr/bin/env bash
# Run `import` in a memory-capped transient systemd unit.
#
# A large import (1-minute series, a whole-catalog rebuild) must not be able to starve the
# host: the unit's cgroup kills it at MemoryMax instead. See
# docs/runbooks/market-data-import.md for the backup / verify / rollback checklist.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"

# Exports GLIBC_TUNABLES=glibc.rtld.execstack=2 (kept next to any tunables already set);
# Nautilus' extensions fail to load without it on glibc >= 2.41.
# shellcheck source=scripts/glibc_env.sh
source "$SCRIPT_DIR/glibc_env.sh"

# Target-selection settings the import reads (src/config.py, src/services/data_catalog.py).
FORWARD_NAMES=(
  DATABASE_URL CATALOG_BASE_PATH DEFAULT_CATALOG_NAME NAUTILUS_PATH ENV
  FMP_API_KEY FMP_BASE_URL
  FIRSTRATE_SOURCE_PATH FIRSTRATE_CATALOG_NAME
  FIRSTRATE_VENUE_OVERRIDES_PATH FIRSTRATE_VENUE_EXCLUSIONS_PATH
)

usage() {
  cat <<'EOF'
Usage: scripts/import-unit.sh [options] [--] <import arguments...>

Runs `uv run python -m src.cli.main import <import arguments>` in a transient systemd
unit with a memory cap, waits for it, and prints peak memory and wall time. The unit's
output goes to a log file on disk, never to /tmp.

Wrapper options (must come before `--`) and their environment variables:
  --memory-max SIZE   hard memory cap            IMPORT_UNIT_MEMORY_MAX  (default 2G)
  --swap-max SIZE     swap cap                   IMPORT_UNIT_SWAP_MAX    (default 0)
  --unit NAME         unit name                  IMPORT_UNIT_UNIT        (default ntrader-import-<UTC time>-<pid>)
  --log FILE          unit stdout + stderr       IMPORT_UNIT_LOG         (default $XDG_STATE_HOME/ntrader/import-logs/<unit>.log,
                                                                         i.e. ~/.local/state/...; /tmp, /var/tmp, /dev/shm, /run refused)
  --workdir DIR       working directory          IMPORT_UNIT_WORKDIR     (default: the repo root)
  --uv PATH           uv binary                  IMPORT_UNIT_UV          (default: `command -v uv`)
  --env NAME[=VALUE]  extra unit environment variable (repeatable). A secret-looking name (KEY,
                      SECRET, TOKEN, PASSWORD, URL...) is taken as NAME alone, with the value read
                      from your environment, so it never lands on a command line (--user only)
  --system            run as a system unit: `sudo -n systemd-run --uid=<you> --gid=<your group>`
                      (needs passwordless sudo for systemd-run; see the runbook for the caveat)
  --dry-run           print the exact systemd-run command and exit; runs nothing
  -h, --help          this text

SIZE is bytes with an optional K, M, G or T suffix, a percentage, or `infinity`.

The unit does not inherit your shell's environment. These variables are forwarded by name
when they are set, so the import targets the database and catalog your shell does:
EOF
  printf '%s\n' "${FORWARD_NAMES[*]}" | fold -s -w 88 | sed 's/^/  /;s/ *$//'
  cat <<'EOF'
Everything else, and anything unset, comes from <workdir>/.env as for a plain run. --system
cannot forward them (sudo resets the environment) and refuses to start while any is set.

The wrapper's --dry-run is not the importer's: put the importer's own flags after `--`.

Examples:
  # Capped 1-minute ETF import (user manager, 2G, no swap):
  scripts/import-unit.sh -- /data/raw/etf/bars \
      --format firstrate --asset-class etf --catalog firstrate-etf --timeframe 1min

  # See the command without running it:
  scripts/import-unit.sh --dry-run -- /data/bars --format firstrate --catalog firstrate-etf

  # Tighter cap, named unit, explicit log:
  scripts/import-unit.sh --memory-max 1500M --unit etf-1min --log ~/ntrader-etf.log -- \
      /data/bars --format firstrate --catalog firstrate-etf --timeframe 1min

  # System unit run through sudo:
  scripts/import-unit.sh --system -- /data/bars --format firstrate --catalog firstrate-etf

Exit status: the import's own (0 ok, 1 partial, 2 fatal), except 137 when the unit was killed
at the memory cap and 125 when the unit could not be started; 2 for a usage error and 127 for a
missing tool.
EOF
}

die() {
  printf 'import-unit: %s\n' "$*" >&2
  exit 2
}

memory_max="${IMPORT_UNIT_MEMORY_MAX:-2G}"
swap_max="${IMPORT_UNIT_SWAP_MAX:-0}"
unit="${IMPORT_UNIT_UNIT:-ntrader-import-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
log="${IMPORT_UNIT_LOG:-}"
workdir="${IMPORT_UNIT_WORKDIR:-$REPO_ROOT}"
uv_bin="${IMPORT_UNIT_UV:-}"
extra_env=()
system_mode=0
dry_run=0
import_args=()

while (($#)); do
  case "$1" in
    -h | --help) usage; exit 0 ;;
    --dry-run) dry_run=1 ;;
    --system) system_mode=1 ;;
    --memory-max | --swap-max | --unit | --log | --workdir | --uv | --env)
      (($# >= 2)) || die "$1 needs a value"
      case "$1" in
        --memory-max) memory_max="$2" ;;
        --swap-max) swap_max="$2" ;;
        --unit) unit="$2" ;;
        --log) log="$2" ;;
        --workdir) workdir="$2" ;;
        --uv) uv_bin="$2" ;;
        --env) extra_env+=("$2") ;;
      esac
      shift
      ;;
    --) shift; import_args=("$@"); break ;;
    -*) die "unknown option $1 (the importer's arguments go after --)" ;;
    *) import_args=("$@"); break ;;
  esac
  shift
done

((${#import_args[@]})) || die "missing import arguments (usage: import-unit.sh [options] -- <dir> --format firstrate ...)"

size_re='^([0-9]+[KMGT]?|[0-9]+%|infinity)$'
[[ "$memory_max" =~ $size_re ]] || die "invalid --memory-max '$memory_max' (e.g. 2G, 1500M, 50%)"
[[ "$swap_max" =~ $size_re ]] || die "invalid --swap-max '$swap_max' (e.g. 0, 512M)"
[[ "$unit" =~ ^[A-Za-z0-9:_.-]{1,200}$ ]] || die "invalid --unit '$unit' (letters, digits, : _ . - only)"
secret_re='KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|URL|DSN'
for kv in "${extra_env[@]+"${extra_env[@]}"}"; do
  name="${kv%%=*}"  # never echo the value: it may be a secret
  [[ "$kv" =~ ^[A-Za-z_][A-Za-z0-9_]*(=.*)?$ ]] || die "invalid --env name '$name' (expected NAME or NAME=VALUE)"
  if [[ "$kv" == *=* && "${name^^}" =~ $secret_re ]]; then
    die "--env $name=... would put a secret on the command line; pass --env $name and export it"
  fi
  if [[ "$kv" != *=* ]]; then
    ((system_mode == 0)) || die "--env $name (no value) cannot be forwarded with --system; give NAME=VALUE or use --user"
    [[ -n "${!name:-}" ]] || die "--env $name: $name is not set in your environment"
  fi
done

# The unit starts from the service manager's environment, which may hold stale values. A
# setting set in your shell (even to an empty string) is forwarded by name, so the value
# never appears on a command line; one that is not set is unset in the unit, so only
# <workdir>/.env can supply it. Under sudo nothing can be forwarded, and silently importing
# into another target is worse than refusing.
forwarded_names=()
unset_names=()
for name in "${FORWARD_NAMES[@]}"; do
  if [[ -z "${!name+x}" ]]; then
    unset_names+=("$name")
  elif ((system_mode)); then
    die "$name is set in your environment, which --system cannot forward; unset it (the unit reads <workdir>/.env) or use --user"
  else
    forwarded_names+=("$name")
  fi
done

if [[ -z "$log" ]]; then
  log="${XDG_STATE_HOME:-$HOME/.local/state}/ntrader/import-logs/$unit.log"
fi
log="$(realpath -m -- "$log")"
case "$log" in
  /tmp | /tmp/* | /var/tmp | /var/tmp/* | /dev/shm | /dev/shm/* | /run | /run/*)
    die "log path $log is on tmpfs; pick a path on disk (--log FILE)" ;;
esac
# Refuse memory-backed filesystems wherever they are mounted, judged by the nearest existing parent.
probe="$log"
until [[ -e "$probe" ]]; do probe="$(dirname -- "$probe")"; done
case "$(stat -f -c %T -- "$probe" 2>/dev/null || true)" in
  tmpfs | ramfs) die "log path $log is on a memory-backed filesystem; pick a path on disk (--log FILE)" ;;
esac
workdir="$(realpath -m -- "$workdir")"

if [[ -z "$uv_bin" ]]; then
  uv_bin="$(command -v uv || true)"
  if [[ -z "$uv_bin" ]]; then
    printf 'import-unit: uv not found on PATH (pass --uv PATH)\n' >&2
    exit 127
  fi
fi

if ((system_mode)); then
  runner=(sudo -n systemd-run "--uid=$(id -un)" "--gid=$(id -gn)")
else
  runner=(systemd-run --user)
fi
cmd=(
  "${runner[@]}"
  "--unit=$unit"
  "--description=NTrader import ($unit)"
  --wait --collect
  --expand-environment=no
  "--property=MemoryMax=$memory_max"
  "--property=MemorySwapMax=$swap_max"
  "--working-directory=$workdir"
  "--property=StandardOutput=append:$log"
  "--property=StandardError=append:$log"
  "--setenv=GLIBC_TUNABLES=${GLIBC_TUNABLES:-glibc.rtld.execstack=2}"
)
for name in "${forwarded_names[@]+"${forwarded_names[@]}"}"; do
  cmd+=("--setenv=$name")
done
((${#unset_names[@]})) && cmd+=("--property=UnsetEnvironment=${unset_names[*]}")
for kv in "${extra_env[@]+"${extra_env[@]}"}"; do
  cmd+=("--setenv=$kv")
done
cmd+=("$uv_bin" run python -m src.cli.main import "${import_args[@]}")

if ((dry_run)); then
  printf '%q ' "${cmd[@]}"
  printf '\n'
  exit 0
fi

# A property the manager cannot enforce is accepted silently, so check the memory controller
# is delegated to the user manager before relying on MemoryMax.
if ((system_mode == 0)); then
  controllers="${IMPORT_UNIT_CGROUP_ROOT:-/sys/fs/cgroup}/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers"
  if [[ -r "$controllers" ]]; then
    [[ " $(<"$controllers") " == *" memory "* ]] ||
      die "the memory controller is not delegated to your user manager ($controllers), so MemoryMax would not be enforced; use --system or ask an admin to delegate it"
  else
    printf 'import-unit: warning: cannot verify memory-limit enforcement (%s is unreadable)\n' "$controllers" >&2
  fi
fi

command -v systemd-run >/dev/null 2>&1 || { echo "import-unit: systemd-run not found" >&2; exit 127; }
((system_mode == 0)) || command -v sudo >/dev/null 2>&1 || { echo "import-unit: sudo not found" >&2; exit 127; }

# Create the log first, as this user: a system unit opens it as root and would otherwise
# leave a root-owned file behind.
mkdir -p -- "$(dirname -- "$log")"
: >>"$log"

mem_available_mib="$(awk '/^MemAvailable:/ {printf "%d", $2 / 1024}' /proc/meminfo 2>/dev/null || true)"
psi_some="$(awk '/^some/ {print $2}' /proc/pressure/memory 2>/dev/null || true)"
printf 'unit:      %s  (MemoryMax=%s, MemorySwapMax=%s)\n' "$unit" "$memory_max" "$swap_max"
printf 'log:       %s\nfollow:    tail -f %q\n' "$log" "$log"
printf 'target:    %s from your shell; the rest from %s/.env\n' \
  "${forwarded_names[*]:-nothing}" "$workdir"
printf 'headroom:  MemAvailable=%s MiB, memory pressure %s\n' "${mem_available_mib:-n/a}" "${psi_some:-n/a}"

start="$(date +%s)"
rc=0
out="$("${cmd[@]}" 2>&1)" || rc=$?
wall=$(($(date +%s) - start))

# No "Running as unit" line: the runner failed before a unit existed (no user manager, sudo
# refused, unit name taken), which says nothing about the import.
if ((rc != 0)) && ! grep -q 'Running as unit' <<<"$out"; then
  printf 'import-unit: could not start the unit (%s):\n%s\n' "$unit" "$out" >&2
  exit 125
fi

# systemd-run reports a unit the kernel killed at MemoryMax as exit 1, which an import also
# uses for "partial". Give the kill its own status.
oom=0
if grep -q 'Finished with result: oom-kill' <<<"$out"; then
  oom=1
  rc=137
fi

# `systemd-run --wait` prints these on a recent systemd (older ones print nothing, shown as
# n/a below); the memory line needs memory accounting, which a MemoryMax= property turns on.
summary="$(grep -E 'Finished with result|terminated with|Service runtime|CPU time consumed' <<<"$out" || true)"
peak="$(sed -n 's/^ *Memory peak: *//p' <<<"$out" | head -n1)"

printf '\n== import-unit summary ==\n'
[[ -z "$summary" ]] || printf '%s\n' "$summary"
printf 'Memory peak: %s\n' "${peak:-n/a}"
printf 'wall time: %ss\n' "$wall"
((oom == 0)) || printf 'killed at the memory cap (%s): raise --memory-max or narrow the import\n' "$memory_max"
printf 'exit status: %s\n' "$rc"
if ((rc != 0)); then
  printf '\n-- last lines of %s --\n' "$log"
  tail -n 20 -- "$log" || true
  [[ -n "$summary" ]] || printf '%s\n' "$out"
fi
exit "$rc"
