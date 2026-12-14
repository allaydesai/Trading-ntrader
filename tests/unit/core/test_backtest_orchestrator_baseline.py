"""``execute()`` attaches the random-entry baseline, and a baseline failure never fails the run."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.core import backtest_orchestrator as module
from src.core.backtest_orchestrator import BacktestOrchestrator
from src.models.backtest_request import BacktestRequest
from src.models.backtest_result import BacktestResult

pytestmark = pytest.mark.unit


def _request(**kw) -> BacktestRequest:
    fields = dict(
        strategy_type="sma_crossover",
        strategy_path="x:Y",
        symbol="SPY",
        instrument_id="SPY.XNAS",
        start_date=datetime(2020, 1, 1, tzinfo=timezone.utc),
        end_date=datetime(2021, 1, 1, tzinfo=timezone.utc),
        bar_type="1-DAY-LAST",
        persist=False,
    )
    fields.update(kw)
    return BacktestRequest(**fields)


def _orchestrator(monkeypatch) -> BacktestOrchestrator:
    orchestrator = BacktestOrchestrator()
    engine = SimpleNamespace(add_strategy=lambda s: None, run=lambda: None)

    def setup(*_args, **_kw):
        orchestrator.engine = engine

    monkeypatch.setattr(orchestrator, "_setup_engine", setup)
    monkeypatch.setattr(orchestrator, "_create_strategy", lambda *a, **k: object())
    monkeypatch.setattr(orchestrator, "_make_extractor", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_extract_results", lambda *a, **k: BacktestResult())
    return orchestrator


def _execute(orchestrator, request):
    instrument = SimpleNamespace(id="SPY.XNAS")
    return asyncio.run(orchestrator.execute(request, [object()], instrument))


def test_execute_attaches_the_baseline(monkeypatch):
    seen = {}

    def fake(engine, request, bars, instrument):
        seen["request"] = request
        return {"parts": [{"part": "full", "status": "ok"}]}

    monkeypatch.setattr(module, "baseline_for_run", fake)
    request = _request(baseline_iterations=200)
    result, run_id = _execute(_orchestrator(monkeypatch), request)
    assert result.baseline == {"parts": [{"part": "full", "status": "ok"}]}
    assert seen["request"] is request and run_id is None
    assert "baseline" not in result.to_dict()


def test_a_raising_baseline_is_an_error_status_and_the_run_still_returns(monkeypatch):
    def boom(*_a):
        raise RuntimeError("no bars to mark")

    monkeypatch.setattr(module, "baseline_for_run", boom)
    result, _ = _execute(_orchestrator(monkeypatch), _request())
    (part,) = result.baseline["parts"]
    assert part["status"] == "error"
    assert "no bars to mark" in part["reason"]


def test_zero_iterations_gives_no_baseline(monkeypatch):
    result, _ = _execute(_orchestrator(monkeypatch), _request(baseline_iterations=0))
    assert result.baseline is None


def test_result_has_no_baseline_by_default():
    assert BacktestResult().baseline is None
