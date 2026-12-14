"""``backtest run`` baseline flags reach the request; the section prints unless it is off."""

from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from src.cli.commands import backtest as backtest_cli
from src.models.backtest_request import BacktestRequest
from src.models.backtest_result import BacktestResult

pytestmark = pytest.mark.unit

BASELINE = {
    "iterations": 200,
    "seed": 7,
    "parts": [{"part": "full", "status": "no_trades", "reason": "full: nothing to mirror"}],
}


@pytest.fixture
def seen(monkeypatch):
    """Stub the resolver, the loader and the orchestrator; record the executed request."""
    captured: dict = {}
    request = BacktestRequest(
        strategy_type="connors_rsi_mean_rev",
        strategy_path="x:Y",
        symbol="SPY",
        instrument_id="SPY.ARCA",
        start_date=datetime(2010, 1, 1, tzinfo=timezone.utc),
        end_date=datetime(2024, 12, 31, tzinfo=timezone.utc),
        bar_type="1-DAY-LAST",
        persist=False,
    )
    monkeypatch.setattr(backtest_cli, "resolve_backtest_request", lambda **kw: (request, "catalog"))

    async def load(**_kw):
        from types import SimpleNamespace

        return SimpleNamespace(bars=[], instrument=None, data_source_used="catalog",
                               rate_sources=())  # fmt: skip

    async def execute(request, **_kw):
        captured["request"] = request
        result = BacktestResult()
        result.baseline = None if request.baseline_iterations == 0 else BASELINE
        return result, None

    monkeypatch.setattr(backtest_cli, "load_backtest_data", load)
    monkeypatch.setattr(backtest_cli, "execute_backtest", execute)
    monkeypatch.setattr(backtest_cli, "display_backtest_results", lambda **_kw: None)
    return captured


def _invoke(*args):
    base = ["--symbol", "SPY", "--start", "2010-01-01", "--end", "2024-12-31"]
    return CliRunner().invoke(backtest_cli.run_backtest, [*base, *args])


def test_flags_reach_the_request(seen):
    out = _invoke(
        "--baseline-iterations", "200", "--baseline-seed", "7", "--holdout-start", "2020-01-01"
    )
    assert out.exit_code == 0, out.output
    request = seen["request"]
    assert request.baseline_iterations == 200
    assert request.baseline_seed == 7
    assert str(request.holdout_start) == "2020-01-01"
    assert "Random-entry baseline (full): no_trades" in out.output


def test_defaults_are_on_with_1000_iterations(seen):
    out = _invoke()
    assert out.exit_code == 0, out.output
    assert seen["request"].baseline_iterations == 1000
    assert seen["request"].baseline_seed == 0 and seen["request"].holdout_start is None


def test_no_baseline_turns_it_off_and_prints_nothing(seen):
    out = _invoke("--no-baseline")
    assert out.exit_code == 0, out.output
    assert seen["request"].baseline_iterations == 0
    assert "Random-entry baseline" not in out.output


def test_zero_iterations_is_refused_pointing_at_no_baseline(seen):
    out = _invoke("--baseline-iterations", "0")
    assert out.exit_code == 2
    assert "--no-baseline" in out.output
    assert "request" not in seen


@pytest.mark.parametrize("holdout", ["2009-06-01", "2010-01-01", "2025-01-01"])
def test_a_holdout_outside_the_window_is_refused(seen, holdout):
    out = _invoke("--holdout-start", holdout)
    assert out.exit_code == 2
    assert "holdout" in out.output.lower()
    assert "request" not in seen


def test_a_negative_seed_is_refused(seen):
    out = _invoke("--baseline-seed", "-1")
    assert out.exit_code == 2
    assert "request" not in seen


def test_the_request_refuses_a_negative_seed():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        BacktestRequest(
            strategy_type="x", strategy_path="x:Y", symbol="SPY", instrument_id="SPY.ARCA",
            start_date=datetime(2010, 1, 1, tzinfo=timezone.utc),
            end_date=datetime(2011, 1, 1, tzinfo=timezone.utc),
            bar_type="1-DAY-LAST", baseline_seed=-1,
        )  # fmt: skip
