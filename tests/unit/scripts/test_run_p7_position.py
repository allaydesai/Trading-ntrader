"""``run_p7_position.sh``'s broker snapshots: real evidence, or a plain statement of none.

``snapshot()`` is lifted out of the script and run against a stub ``uv``, so nothing
starts a session or reaches a broker. The stub prints a report rendered by the real
``render_report``, so a change to its line prefixes fails here.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from src.services.reconciliation_service import render_report
from tests.unit.services.test_reconciliation_service import _bp, _broker, _compare, _local

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("bash") is None, reason="the snapshot is a bash function"),
]

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "diagnostics" / "run_p7_position.sh"
REPORT = render_report(_compare(_broker(_bp("NVDA.NASDAQ", "22")), _local()))


def _snapshot(tmp_path: Path, exit_code: int) -> tuple[str, str]:
    """What ``snapshot`` prints when ``live reconcile`` exits ``exit_code``, and its command."""
    function = re.search(
        r"^snapshot\(\) \{\n.*?^\}\n", SCRIPT.read_text(), re.DOTALL | re.MULTILINE
    )
    assert function is not None
    (tmp_path / "report.txt").write_text("\n".join(["2026-12-30 [info] log noise", *REPORT]) + "\n")
    stub = tmp_path / "uv"
    stub.write_text(
        f'#!/bin/bash\necho "$@" > "{tmp_path}/argv"\n'
        f'cat "{tmp_path}/report.txt"\nexit {exit_code}\n'
    )
    stub.chmod(0o755)
    done = subprocess.run(
        ["bash", "-uo", "pipefail", "-c", f"{function.group(0)}\nsnapshot"],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "SESSION": "p7", "LOG": f"{tmp_path}/p7.log"},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout, (tmp_path / "argv").read_text().strip()


@pytest.mark.parametrize("exit_code", [0, 5])
def test_both_answers_carry_the_brokers_position_and_cash(tmp_path, exit_code):
    printed, argv = _snapshot(tmp_path, exit_code)

    assert argv == "run python -m src.cli.main live reconcile p7"
    assert "position NVDA.NASDAQ" in printed and "broker=+22" in printed
    assert "cash USD" in printed
    assert "log noise" not in printed
    assert "NOT COLLECTED" not in printed


def test_a_failed_read_says_the_criterion_is_unproven(tmp_path):
    printed, _ = _snapshot(tmp_path, 4)

    assert "SNAPSHOT NOT COLLECTED (live reconcile exited 4)" in printed
    assert "unproven" in printed
