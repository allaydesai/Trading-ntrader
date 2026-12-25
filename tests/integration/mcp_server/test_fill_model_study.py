"""A study's ``fill_model`` in every run made for it, and a worker run that fills at next open.

The preparation tests need Postgres only (catalog coverage is stubbed). The worker test runs
the real engine through the MCP's worker on synthetic bars, with a strategy that sends one
bracket whose entry is tagged ``NEXT_OPEN``. Requires --forked.
"""

from datetime import date
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from src.core.backtest_orchestrator import BacktestOrchestrator
from src.db import session_sync
from src.db.models.backtest import BacktestRun
from src.db.models.trade import Trade
from src.db.repositories.research_repository import SyncResearchRepository
from src.mcp_server import runs, worker
from src.mcp_server.errors import ToolFailure
from src.mcp_server.studies import (
    candidates,
    evidence_robustness,
    ledger,
    lifecycle,
    references,
    robustness,
    sweeps,
    walkforward,
)
from src.mcp_server.studies.batch import reserve_trials
from src.mcp_server.studies.checks_base import RunFacts
from src.mcp_server.studies.submit import prepare_in_sample, reserve_trial
from src.mcp_server.worker import run_job
from tests.integration.core.test_next_open_brackets import (
    QUIET_START,
    SIDES,
    SIGNAL,
    ListProbeConfig,
    OrderListProbe,
    _bars,
)
from tests.integration.core.test_next_open_entries import _instrument
from tests.integration.mcp_server.conftest import requires_postgres
from tests.integration.mcp_server.study_fixtures import freeze_fake, make_ctx, open_study

pytestmark = [pytest.mark.integration, requires_postgres]

GAP = "gap_aware"
CENTRE = {"fast_period": 5, "slow_period": 20}
IN_SAMPLE = dict(
    strategy=None,
    symbol=None,
    start=None,
    end=None,
    timeframe=None,
    catalog=None,
    params={},
    starting_balance=None,
    over_budget_reason="test",
)
SWEEP = dict(
    grid_axes=None, around=CENTRE, around_pct=0.2, over_budget_reason="test", max_cells=200
)
BENCHMARK = dict(strategy="buy_and_hold", params={}, symbol=None, start=None, end=None)
WALK = dict(is_years=1, oos_years=1, mode="rolling", select_by="sharpe_ratio", max_cells=50)


@pytest.fixture
def ctx(tmp_path, monkeypatch, isolated_results):
    return make_ctx(tmp_path, monkeypatch)


def _models(*payloads) -> set[tuple]:
    """The model each job would run with, and the one its resolved request reports."""
    return {(p["spec"]["fill_model"], p["resolved"].get("fill_model")) for p in payloads}


def _open(ctx, **overrides):
    space = {
        "fast_period": {"values": [5, 10]},
        "slow_period": {"min": 20, "max": 30, "step": 10},
    }
    return open_study(ctx, symbols=["AAPL"], param_space=space, **overrides)["study"]


def _before_freeze() -> dict[str, list[dict]]:
    return {
        "in_sample": [prepare_in_sample("sma-aapl", **IN_SAMPLE)[0].payload],
        "sweep": sweeps.prepare_sweep("sma-aapl", **SWEEP)[0].payloads,
        "breadth": robustness.prepare_breadth(
            "sma-aapl", symbols=["MSFT"], window="in_sample", params=CENTRE
        )[0].payloads,
        "benchmark": [
            references.prepare_benchmark("sma-aapl", window="in_sample", **BENCHMARK)[0].payload
        ],
    }


def _after_freeze() -> dict[str, list[dict]]:
    def breadth(window: str) -> list[dict]:
        return robustness.prepare_breadth(
            "sma-aapl", symbols=["MSFT", "GOOG"], window=window, params=None
        )[0].payloads

    return {
        "sweep": sweeps.prepare_sweep("sma-aapl", **SWEEP)[0].payloads,
        "out_of_sample": [candidates.prepare_out_of_sample("sma-aapl", None)[0].payload],
        "walk_forward": walkforward.prepare_walk_forward("sma-aapl", grid_axes=None, **WALK)[
            0
        ].payloads,
        "breadth": breadth("in_sample") + breadth("out_of_sample"),
        "cost_stress": robustness.prepare_cost_stress(
            "sma-aapl", multiplier=2, gate_multiplier=None
        )[0].payloads,
        "benchmark": [
            references.prepare_benchmark("sma-aapl", window=w, **BENCHMARK)[0].payload
            for w in ("in_sample", "out_of_sample")
        ],
    }


@pytest.mark.parametrize(
    ("given", "stored", "expected"),
    [({"fill_model": GAP}, GAP, (GAP, GAP)), ({}, "default", ("default", None))],
)
def test_every_run_of_a_study_takes_its_model(ctx, monkeypatch, given, stored, expected):
    study = _open(ctx, **given)
    assert study["fill_model"] == stored
    listed = lifecycle.list_studies(ctx.runner.store)["studies"]
    assert [s["fill_model"] for s in listed] == [stored]
    for role, payloads in _before_freeze().items():
        assert _models(*payloads) == {expected}, role

    freeze_fake(ctx, monkeypatch, params=CENTRE, fill_model=given.get("fill_model"))
    (candidate,) = lifecycle.get_study(ctx.runner.store, "sma-aapl")["study"]["candidates"]
    assert candidate["fill_model"] == stored
    for role, payloads in _after_freeze().items():
        assert payloads and _models(*payloads) == {expected}, role


@pytest.mark.parametrize(("studys", "other"), [(GAP, "default"), ("default", GAP)])
def test_a_run_may_repeat_its_studys_model_but_not_change_it(ctx, studys, other):
    _open(ctx, fill_model=studys)
    job, _ = prepare_in_sample("sma-aapl", **IN_SAMPLE, fill_model=studys)
    assert job.payload["spec"]["fill_model"] == studys
    with pytest.raises(ToolFailure) as exc:
        prepare_in_sample("sma-aapl", **IN_SAMPLE, fill_model=other)
    assert exc.value.code == "study_mismatch" and "fill_model" in exc.value.message
    assert ctx.runner.store.names() == []


def _neighbourhood(ctx):
    with session_sync.get_sync_session() as session:  # patched by isolated_results
        repo = SyncResearchRepository(session)
        study = lifecycle.load_study(repo, "sma-aapl")
        ledger.settle(repo, ctx.runner.store, study)
        return evidence_robustness.neighbourhood_facts(
            session,
            repo,
            study,
            candidates.current_candidate(repo, study),
            lambda s, run_id: RunFacts(str(run_id), {"sharpe_ratio": 1.0}, git_dirty=False),
        )


@pytest.mark.parametrize("when", ["before the freeze", "after the freeze"])
def test_g2_finds_the_candidates_own_cell_in_a_gap_aware_sweep(ctx, monkeypatch, when):
    """The cell is matched by config hash, so sweep and candidate must agree on the model."""
    _open(ctx, fill_model=GAP)

    def freeze():
        freeze_fake(ctx, monkeypatch, params=CENTRE, fill_model=GAP)

    if when == "after the freeze":
        freeze()
    recorded = reserve_trials(ctx.runner, sweeps.prepare_sweep("sma-aapl", **SWEEP)[0])
    for job in recorded["jobs"]:
        ctx.runner.store.update(job["job_id"], state="succeeded", run_id=str(uuid4()))
    if when == "before the freeze":
        freeze()

    facts = _neighbourhood(ctx)
    assert facts is not None and facts.sweep == recorded["analysis_id"]
    assert facts.cell_run_id is not None and facts.chosen == 1.0
    assert len(facts.neighbours) == 4 and facts.missing_neighbours == 0


# --- a real run through the worker ---------------------------------------------------------

LEVELS = SIDES["BUY"]
SERIES = [*QUIET_START, LEVELS["quiet"], LEVELS["next_hits_stop"], (100, 101, 99, 100)]


@pytest.fixture
def next_open_strategy(monkeypatch):
    """The worker loads synthetic bars and runs the bracket probe on them."""
    instrument = _instrument()
    bars = _bars(instrument, SERIES)

    async def load(resolved):
        return SimpleNamespace(bars=bars, instrument=instrument, rate_sources=())

    def create(self, request, given, inst, order_id_tag=None):
        config = ListProbeConfig(
            bar_type=str(bars[0].bar_type),
            shape="bracket",
            side="BUY",
            stop=LEVELS["stop"],
            target=LEVELS["target"],
        )
        return OrderListProbe(config, inst)

    monkeypatch.setattr(worker, "_load", load)
    monkeypatch.setattr(BacktestOrchestrator, "_create_strategy", create)
    return bars


async def _run(ctx, job) -> dict:
    store = ctx.runner.store
    job_id = reserve_trial(ctx.runner, job)["job_id"]
    store.update(job_id, state="running")
    assert await run_job(store.job_dir(job_id)) == 0, store.result(job_id)
    result = store.result(job_id)
    store.update(job_id, state="succeeded", run_id=result["run_id"])
    return result


def _entry_prices(maker, run_id: str) -> list[float]:
    with maker() as session:
        pk = session.scalar(select(BacktestRun.id).where(BacktestRun.run_id == UUID(run_id)))
        return [
            float(t.entry_price)
            for t in session.scalars(select(Trade).where(Trade.backtest_run_id == pk))
        ]


@pytest.mark.parametrize("model", [GAP, "default"])
async def test_a_worker_run_fills_next_open_orders_as_its_study_says(
    ctx, isolated_results, next_open_strategy, model
):
    """gap_aware: at N+1's open. default: at N's close, the venue's existing behaviour."""
    bars = next_open_strategy
    _open(
        ctx,
        fill_model=model,
        in_sample_start=date(2024, 1, 1),
        in_sample_end=date(2024, 6, 30),
        out_of_sample_start=date(2024, 7, 1),
        out_of_sample_end=date(2024, 12, 31),
    )
    ran = await _run(ctx, prepare_in_sample("sma-aapl", **IN_SAMPLE)[0])

    next_open, signal_close = bars[SIGNAL + 1].open, bars[SIGNAL].close
    expected = next_open if model == GAP else signal_close
    assert next_open != signal_close
    assert _entry_prices(isolated_results, ran["run_id"]) == [float(expected)]
    assert runs.get_run(ran["run_id"])["fill_model"] == model

    # Frozen from the stored run, and reproduced from it, on the same model.
    candidates.freeze_candidate(ctx.runner.store, "sma-aapl", ran["run_id"], None)
    (candidate,) = lifecycle.get_study(ctx.runner.store, "sma-aapl")["study"]["candidates"]
    assert candidate["fill_model"] == model
    payload, job = references.prepare_reproduction(ran["run_id"])
    assert payload["spec"]["fill_model"] == model and job is not None
    again = await _run(ctx, job)
    assert again["config_hash"] == ran["config_hash"]
    assert again["reproduction"]["matches"] is True, again["reproduction"]
