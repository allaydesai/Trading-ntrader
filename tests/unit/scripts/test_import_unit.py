"""``scripts/import-unit.sh`` wraps ``import`` in a memory-capped transient systemd unit.

The real script runs here with stub ``systemd-run``, ``sudo`` and ``uv`` binaries first on
``PATH``, so nothing starts a unit. ``--dry-run`` prints the exact ``systemd-run`` command;
the other tests let the stub record its argv and play back a systemd-style summary.

Scratch files live under the repo's gitignored ``logs/`` (or ``~/.cache``) rather than pytest's
``tmp_path``: the script refuses any log path on tmpfs (``/tmp``), and ``tmp_path`` is in there.
"""

import getpass
import grp
import os
import re
import shlex
import shutil
import stat
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("bash") is None, reason="the script needs bash"),
]

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "import-unit.sh"
TMPFS_PREFIXES = ("/tmp", "/var/tmp", "/dev/shm", "/run")


def _scratch_root() -> Path:
    """A directory the script accepts for logs, wherever the checkout lives."""
    for base in (REPO_ROOT / "logs", Path.home() / ".cache"):
        if not str(base).startswith(TMPFS_PREFIXES):
            return base / "pytest-import-unit"
    pytest.skip("no scratch location outside tmpfs", allow_module_level=True)


SCRATCH_ROOT = _scratch_root()
# The variables the script forwards by name, read from the script so they cannot drift.
FORWARDED = re.findall(
    r"\b([A-Z][A-Z0-9_]+)\b",
    re.search(r"FORWARD_NAMES=\((.*?)\)", SCRIPT.read_text(), re.DOTALL).group(1),  # type: ignore[union-attr]
)
IMPORT_ARGS = ["/srv/data/etf/bars", "--format", "firstrate", "--catalog", "firstrate-etf"]
# Not under /tmp, /var/tmp, /dev/shm or /run: dry-run never creates it.
FAKE_HOME = "/home/import-unit-test-user"

# Records its argv (one arg per line, then a blank separator) and plays back a systemd-run
# summary, exiting with $STUB_RC.
STUB_SYSTEMD_RUN = """#!/usr/bin/env bash
{ printf '%s\\n' "$@"; echo '---'; } >> "$STUB_LOG"
echo "Running as unit: stub.service"
echo "          Finished with result: ${STUB_RESULT:-success}"
echo "Main processes terminated with: code=exited, status=${STUB_RC:-0}"
echo "               Service runtime: 8.371s"
echo "             CPU time consumed: 8.857s"
echo "                   Memory peak: ${STUB_PEAK:-330M} (swap: 0B)"
exit "${STUB_RC:-0}"
"""
STUB_SYSTEMD_RUN_LAUNCH_FAILURE = """#!/usr/bin/env bash
echo "Failed to connect to user scope bus" >&2
exit 1
"""
STUB_SUDO = """#!/usr/bin/env bash
echo "sudo $*" >> "$STUB_LOG"
exec "$@"
"""


@pytest.fixture
def scratch() -> Iterator[Path]:
    path = SCRATCH_ROOT / uuid.uuid4().hex
    path.mkdir(parents=True)
    yield path
    shutil.rmtree(path, ignore_errors=True)
    try:
        SCRATCH_ROOT.rmdir()  # only when no sibling test is still using it
    except OSError:
        pass


@pytest.fixture
def stubs(scratch: Path) -> Path:
    bin_dir = scratch / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("systemd-run", STUB_SYSTEMD_RUN),
        ("sudo", STUB_SUDO),
        ("uv", "#!/usr/bin/env bash\nexit 0\n"),
    ):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    write_controllers(scratch / "cgroup", "cpu memory pids")
    return bin_dir


def write_controllers(root: Path, controllers: str) -> None:
    """A fake cgroup tree holding this user's manager ``cgroup.controllers``."""
    uid = os.getuid()
    manager = root / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
    manager.mkdir(parents=True, exist_ok=True)
    (manager / "cgroup.controllers").write_text(controllers + "\n")


def run(
    stubs: Path, *args: str, env: dict[str, str] | None = None, path: str | None = None
) -> subprocess.CompletedProcess[str]:
    base = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("IMPORT_UNIT_", "XDG_")) and k not in FORWARDED
    }
    base.pop("GLIBC_TUNABLES", None)
    full_env = {
        **base,
        "PATH": path or f"{stubs}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": FAKE_HOME,
        "STUB_LOG": str(stubs.parent / "stub.log"),
        "IMPORT_UNIT_CGROUP_ROOT": str(stubs.parent / "cgroup"),
        **(env or {}),
    }
    return subprocess.run(
        [str(SCRIPT), *args],
        env=full_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def dry_run(stubs: Path, *args: str, env: dict[str, str] | None = None) -> list[str]:
    result = run(stubs, "--dry-run", *args, env=env)
    assert result.returncode == 0, result.stderr
    return shlex.split(result.stdout.strip().splitlines()[-1])


def test_script_is_an_executable_bash_script() -> None:
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    assert SCRIPT.read_text().startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in SCRIPT.read_text()


def test_help_shows_usage_and_examples(stubs: Path) -> None:
    result = run(stubs, "--help")
    assert result.returncode == 0
    for needle in ("Usage:", "--memory-max", "--system", "--dry-run", "--log", "--unit"):
        assert needle in result.stdout
    assert "--format firstrate --asset-class etf --catalog firstrate-etf" in result.stdout


def test_glibc_tunables_set_by_the_caller_reach_the_unit(stubs: Path) -> None:
    cmd = dry_run(stubs, "--", *IMPORT_ARGS, env={"GLIBC_TUNABLES": "glibc.malloc.arena_max=2"})

    assert "--setenv=GLIBC_TUNABLES=glibc.malloc.arena_max=2" in cmd


def test_dry_run_prints_the_default_command_without_running_it(stubs: Path) -> None:
    cmd = dry_run(stubs, "--", *IMPORT_ARGS)

    assert cmd[:2] == ["systemd-run", "--user"]
    assert "--property=MemoryMax=2G" in cmd
    assert "--property=MemorySwapMax=0" in cmd
    assert f"--working-directory={REPO_ROOT}" in cmd
    assert not any("GLIBC_TUNABLES" in a for a in cmd)
    assert "--wait" in cmd and "--collect" in cmd
    assert "--expand-environment=no" in cmd  # a literal `$` in an argument stays literal
    tail = cmd[cmd.index(str(stubs / "uv")) :]
    assert tail == [
        str(stubs / "uv"),
        "run",
        "python",
        "-m",
        "src.cli.main",
        "import",
        *IMPORT_ARGS,
    ]
    assert not (stubs.parent / "stub.log").exists()


def test_default_unit_and_log_are_on_disk_never_in_tmp(stubs: Path) -> None:
    cmd = dry_run(stubs, "--", *IMPORT_ARGS)

    unit = next(a for a in cmd if a.startswith("--unit=")).split("=", 1)[1]
    assert unit.startswith("ntrader-import-")
    log = f"{FAKE_HOME}/.local/state/ntrader/import-logs/{unit}.log"
    assert f"--property=StandardOutput=append:{log}" in cmd
    assert f"--property=StandardError=append:{log}" in cmd
    log_args = [a for a in cmd if a.startswith("--property=Standard")]
    assert len(log_args) == 2
    assert not any(a.split("append:")[1].startswith(TMPFS_PREFIXES) for a in log_args)


def test_default_log_follows_xdg_state_home(stubs: Path) -> None:
    cmd = dry_run(stubs, "--", *IMPORT_ARGS, env={"XDG_STATE_HOME": "/data/xdg-state"})

    assert any(
        a.startswith("--property=StandardOutput=append:/data/xdg-state/ntrader/") for a in cmd
    )


def test_flags_override_the_defaults(stubs: Path, scratch: Path) -> None:
    log = scratch / "run.log"
    cmd = dry_run(
        stubs,
        "--memory-max", "1500M",
        "--swap-max", "100M",
        "--unit", "my-import",
        "--log", str(log),
        "--workdir", str(scratch),
        "--uv", "/opt/bin/uv",
        "--env", "FOO=bar",
        "--",
        *IMPORT_ARGS,
    )  # fmt: skip

    assert "--property=MemoryMax=1500M" in cmd
    assert "--property=MemorySwapMax=100M" in cmd
    assert "--unit=my-import" in cmd
    assert f"--property=StandardOutput=append:{log}" in cmd
    assert f"--working-directory={scratch}" in cmd
    assert "--setenv=FOO=bar" in cmd
    assert "/opt/bin/uv" in cmd


def test_env_vars_override_defaults_and_flags_override_env_vars(stubs: Path) -> None:
    env = {"IMPORT_UNIT_MEMORY_MAX": "3G", "IMPORT_UNIT_SWAP_MAX": "512M", "IMPORT_UNIT_UNIT": "e"}

    from_env = dry_run(stubs, "--", *IMPORT_ARGS, env=env)
    assert "--property=MemoryMax=3G" in from_env
    assert "--property=MemorySwapMax=512M" in from_env
    assert "--unit=e" in from_env

    flagged = dry_run(stubs, "--memory-max", "1G", "--", *IMPORT_ARGS, env=env)
    assert "--property=MemoryMax=1G" in flagged


def test_system_mode_runs_through_sudo_as_the_calling_user(stubs: Path) -> None:
    cmd = dry_run(stubs, "--system", "--", *IMPORT_ARGS)

    group = grp.getgrgid(os.getgid()).gr_name
    assert cmd[:3] == ["sudo", "-n", "systemd-run"]
    assert f"--uid={getpass.getuser()}" in cmd
    assert f"--gid={group}" in cmd
    assert "--user" not in cmd
    assert "--property=MemoryMax=2G" in cmd


def test_forwarded_arguments_keep_spaces_and_a_dry_run_flag_of_their_own(stubs: Path) -> None:
    args = ["/data/my dir", "--dry-run", "--timeframe", "1min,5min"]
    cmd = dry_run(stubs, "--", *args)

    assert cmd[-len(args) :] == args


def test_a_bare_positional_starts_the_forwarded_arguments(stubs: Path) -> None:
    cmd = dry_run(stubs, "/data/bars", "--memory-max", "9G")

    assert cmd[-3:] == ["/data/bars", "--memory-max", "9G"]
    assert "--property=MemoryMax=2G" in cmd


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "missing import arguments"),
        (["--"], "missing import arguments"),
        (["--format", "firstrate"], "unknown option --format"),
        (["--memory-max"], "--memory-max needs a value"),
        (["--memory-max", "lots", "--", "x"], "invalid --memory-max"),
        (["--memory-max", "2G -p X=1", "--", "x"], "invalid --memory-max"),
        (["--swap-max", "-1", "--", "x"], "invalid --swap-max"),
        (["--unit", "bad name", "--", "x"], "invalid --unit"),
        (["--log", "/tmp/import.log", "--", "x"], "tmpfs"),
        (["--log", "/var/tmp/import.log", "--", "x"], "tmpfs"),
        (["--log", "/dev/shm/import.log", "--", "x"], "tmpfs"),
        (["--log", "/tmp/../tmp/a/../import.log", "--", "x"], "tmpfs"),
    ],
)
def test_bad_invocations_exit_2_with_a_message(stubs: Path, args: list[str], message: str) -> None:
    result = run(stubs, "--dry-run", *args)

    assert result.returncode == 2
    assert message in result.stderr
    assert not (stubs.parent / "stub.log").exists()


def test_a_missing_uv_is_an_error(stubs: Path) -> None:
    if shutil.which("uv", path="/usr/bin:/bin"):
        pytest.skip("uv is installed in a system directory")
    (stubs / "uv").unlink()
    result = run(stubs, "--dry-run", "--", "x", path=f"{stubs}{os.pathsep}/usr/bin{os.pathsep}/bin")

    assert result.returncode == 127
    assert "uv not found" in result.stderr


def test_real_run_creates_the_log_dir_and_prints_the_peak_memory_summary(
    stubs: Path, scratch: Path
) -> None:
    log = scratch / "logs" / "import.log"
    result = run(stubs, "--log", str(log), "--unit", "u1", "--", *IMPORT_ARGS)

    assert result.returncode == 0, result.stderr
    assert log.parent.is_dir() and log.exists()
    assert "Memory peak: 330M" in result.stdout
    assert "wall time:" in result.stdout
    assert str(log) in result.stdout
    recorded = (stubs.parent / "stub.log").read_text().splitlines()
    assert "--unit=u1" in recorded and "firstrate-etf" in recorded


def test_the_exit_code_of_the_import_is_propagated_and_the_log_tail_shown(
    stubs: Path, scratch: Path
) -> None:
    log = scratch / "import.log"
    log.write_text("a line from the importer\n")
    result = run(
        stubs, "--log", str(log), "--", "x", env={"STUB_RC": "3", "STUB_RESULT": "exit-code"}
    )

    assert result.returncode == 3
    assert "a line from the importer" in result.stdout
    assert "exit-code" in result.stdout


def test_a_unit_killed_at_the_memory_cap_exits_137_not_the_importers_1(
    stubs: Path, scratch: Path
) -> None:
    # systemd-run --wait reports an oom-kill as exit 1, the same as a partial import.
    result = run(
        stubs,
        "--log", str(scratch / "i.log"),
        "--",
        "x",
        env={"STUB_RC": "1", "STUB_RESULT": "oom-kill"},
    )  # fmt: skip

    assert result.returncode == 137
    assert "killed at the memory cap" in result.stdout


def test_a_systemd_without_a_summary_degrades_to_wall_time_only(stubs: Path, scratch: Path) -> None:
    (stubs / "systemd-run").write_text("#!/usr/bin/env bash\necho 'Running as unit: old.service'\n")
    result = run(stubs, "--log", str(scratch / "i.log"), "--", "x")

    assert result.returncode == 0
    assert "Memory peak: n/a" in result.stdout
    assert "wall time:" in result.stdout


def test_shellcheck_is_clean_when_installed() -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck is not installed")
    result = subprocess.run(
        [shellcheck, "-x", str(SCRIPT)], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stdout


def test_selection_variables_are_forwarded_by_name_never_by_value(stubs: Path) -> None:
    env = {"DATABASE_URL": "postgresql://u:s3cret@db/x", "CATALOG_BASE_PATH": "/data/cats"}
    result = run(stubs, "--dry-run", "--", *IMPORT_ARGS, env=env)

    assert result.returncode == 0, result.stderr
    cmd = shlex.split(result.stdout.strip().splitlines()[-1])
    assert "--setenv=DATABASE_URL" in cmd
    assert "--setenv=CATALOG_BASE_PATH" in cmd
    assert "s3cret" not in result.stdout + result.stderr
    assert not any(a.startswith("--setenv=FMP_API_KEY") for a in cmd)
    # every other setting is unset in the unit, so a stale manager value cannot leak in
    unset = next(a for a in cmd if a.startswith("--property=UnsetEnvironment=")).split("=", 2)[2]
    assert "FMP_API_KEY" in unset.split()
    assert "DATABASE_URL" not in unset.split() and "CATALOG_BASE_PATH" not in unset.split()


def test_an_explicitly_empty_setting_is_forwarded_not_dropped(stubs: Path) -> None:
    cmd = dry_run(stubs, "--", *IMPORT_ARGS, env={"DATABASE_URL": ""})

    assert "--setenv=DATABASE_URL" in cmd
    unset = next(a for a in cmd if a.startswith("--property=UnsetEnvironment="))
    assert "DATABASE_URL" not in unset.split("=", 2)[2].split()


def test_every_forwarded_name_is_a_setting_the_code_reads() -> None:
    sources = "\n".join(p.read_text() for p in (REPO_ROOT / "src").rglob("*.py")).lower()

    assert FORWARDED
    for name in FORWARDED:
        assert name.lower() in sources, name


def test_system_mode_refuses_when_a_selection_variable_cannot_be_forwarded(stubs: Path) -> None:
    result = run(
        stubs, "--dry-run", "--system", "--", *IMPORT_ARGS, env={"CATALOG_BASE_PATH": "/data/cats"}
    )

    assert result.returncode == 2
    assert "CATALOG_BASE_PATH" in result.stderr and "--system" in result.stderr


def test_env_secrets_are_taken_by_name_so_they_stay_off_the_command_line(stubs: Path) -> None:
    malformed = run(stubs, "--dry-run", "--env", "MY-API-KEY=hunter2", "--", "x")
    assert malformed.returncode == 2
    assert "hunter2" not in malformed.stdout + malformed.stderr

    refused = run(stubs, "--dry-run", "--env", "MY_API_KEY=hunter2", "--", "x")
    assert refused.returncode == 2
    assert "secret" in refused.stderr and "hunter2" not in refused.stdout + refused.stderr

    unset = run(stubs, "--dry-run", "--env", "MY_API_KEY", "--", "x")
    assert unset.returncode == 2 and "not set" in unset.stderr

    by_name = run(
        stubs, "--dry-run", "--env", "MY_API_KEY", "--", "x", env={"MY_API_KEY": "hunter2"}
    )
    assert by_name.returncode == 0
    assert "--setenv=MY_API_KEY " in by_name.stdout and "hunter2" not in by_name.stdout


def test_a_log_on_a_memory_backed_filesystem_is_refused_wherever_it_is_mounted(
    stubs: Path, scratch: Path
) -> None:
    (stubs / "stat").write_text("#!/usr/bin/env bash\necho tmpfs\n")
    (stubs / "stat").chmod(0o755)
    result = run(stubs, "--dry-run", "--log", str(scratch / "deep" / "x.log"), "--", "x")

    assert result.returncode == 2
    assert "memory-backed" in result.stderr


def test_a_runner_that_cannot_start_the_unit_is_not_mistaken_for_a_partial_import(
    stubs: Path, scratch: Path
) -> None:
    (stubs / "systemd-run").write_text(STUB_SYSTEMD_RUN_LAUNCH_FAILURE)
    result = run(stubs, "--log", str(scratch / "i.log"), "--", "x")

    assert result.returncode == 125
    assert "could not start the unit" in result.stderr
    assert "Failed to connect" in result.stderr


def test_a_user_manager_without_the_memory_controller_is_refused(
    stubs: Path, scratch: Path
) -> None:
    write_controllers(scratch / "cgroup", "cpu pids")
    result = run(stubs, "--log", str(scratch / "i.log"), "--", "x")

    assert result.returncode == 2
    assert "memory controller" in result.stderr
    assert not (stubs.parent / "stub.log").exists()  # the importer never started


def test_an_unreadable_controller_list_only_warns(stubs: Path, scratch: Path) -> None:
    shutil.rmtree(scratch / "cgroup")
    result = run(stubs, "--log", str(scratch / "i.log"), "--", "x")

    assert result.returncode == 0
    assert "cannot verify memory-limit enforcement" in result.stderr
