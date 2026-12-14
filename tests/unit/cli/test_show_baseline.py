"""``show <run_id>`` prints the run's stored baseline; a run without one prints nothing extra."""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from click.testing import CliRunner
from rich.console import Console

from src.cli.commands import show

pytestmark = pytest.mark.unit

PARTS = [{"part": "full", "status": "not_supported", "reason": "this is a futures run",
          "iterations": 1000, "seed": 0}]  # fmt: skip


def _invoke(monkeypatch, parts):
    @contextmanager
    def session():
        yield SimpleNamespace()

    monkeypatch.setattr(show, "get_sync_session", session)
    monkeypatch.setattr(
        show, "SyncBacktestRepository",
        lambda s: SimpleNamespace(find_by_run_id=lambda run_id: object()),
    )  # fmt: skip
    monkeypatch.setattr(
        show, "SyncBaselineRepository",
        lambda s: SimpleNamespace(find_parts=lambda run_id: parts),
    )  # fmt: skip
    monkeypatch.setattr(show, "_display_backtest", lambda backtest: show.console.print("RUN"))
    monkeypatch.setattr(show, "console", Console(width=200))
    return CliRunner().invoke(show.show_backtest_details, [str(uuid4())])


def test_show_prints_the_stored_baseline(monkeypatch):
    out = _invoke(monkeypatch, PARTS)
    assert out.exit_code == 0, out.output
    assert "Random-entry baseline (full): not_supported: this is a futures run" in out.output


def test_a_run_without_a_baseline_prints_nothing_extra(monkeypatch):
    out = _invoke(monkeypatch, None)
    assert out.exit_code == 0, out.output
    assert out.output.strip() == "RUN"
