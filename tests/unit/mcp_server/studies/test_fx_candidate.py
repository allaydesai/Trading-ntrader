"""Freezing an FX (MID bars) candidate and rebuilding its runs (FX freeze fix).

An FX trial's snapshot records ``bar_type`` ``1-DAY-MID``; the candidate keeps the bare
timeframe, and every run rebuilt from it (OOS, cost stress, walk-forward, breadth) loads
MID bars again. A LAST trial is unchanged. No DB: the FX catalog lookup is stubbed.
"""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.mcp_server.errors import ToolFailure
from src.mcp_server.studies import candidates, references
from src.mcp_server.studies.split import Split
from src.services.provenance import RunProvenance

pytestmark = pytest.mark.unit

PARAMS = {"fast_period": 5, "slow_period": 20}
FX_PAIRS = {"EURUSD"}


@pytest.fixture(autouse=True)
def fx_catalog(monkeypatch):
    """EURUSD is an FX row (MID bars); anything else is not."""

    def resolve_fx(catalog, symbol, spec):
        return (symbol, spec.replace("-LAST", "-MID")) if symbol in FX_PAIRS else None

    monkeypatch.setattr("src.mcp_server.request.resolve_fx_symbol", resolve_fx)
    monkeypatch.setattr(
        candidates,
        "git_provenance",
        lambda: RunProvenance(git_commit="a" * 40, git_dirty=False),
    )


def _study(symbol: str):
    return SimpleNamespace(
        id=1,
        slug="fx-study",
        current_version=1,
        catalog="firstrate-fx",
        symbols=[symbol],
        timeframe="1-DAY",
        is_start=date(2015, 1, 1),
        is_end=date(2020, 12, 31),
        oos_start=date(2021, 1, 1),
        oos_end=date(2023, 12, 31),
    )


def _run(symbol: str, bar_type: str | None):
    return SimpleNamespace(
        run_id=uuid4(),
        strategy_type="sma_crossover",
        instrument_symbol=symbol,
        config_snapshot={"config": PARAMS, "fill_seed": 42, "bar_type": bar_type},
        data_source="catalog:firstrate-fx",
        initial_capital=100_000,
        git_commit=None,
        execution_status="success",
        config_hash="h" * 64,
        start_date=datetime(2015, 1, 1, tzinfo=timezone.utc),
        end_date=datetime(2020, 12, 31, tzinfo=timezone.utc),
    )


def _oos_bar_type(candidate, study) -> str:
    from src.mcp_server.request import resolve

    split = Split.of(study)
    spec = candidates._candidate_spec(candidate, split.oos_start, split.oos_end)
    return resolve(spec, default_catalog="").request.bar_type


def test_an_fx_mid_candidate_freezes_and_its_oos_run_reads_mid_bars():
    study = _study("EURUSD")
    candidate, _ = candidates._new_candidate(study, _run("EURUSD", "1-DAY-MID"))
    assert candidate.timeframe == "1-DAY"
    assert candidate.candidate_hash
    assert _oos_bar_type(candidate, study) == "1-DAY-MID"


@pytest.mark.parametrize("bar_type", ["1-DAY-LAST", None])
def test_a_last_candidate_is_unchanged(bar_type):
    study = _study("AAPL")
    candidate, _ = candidates._new_candidate(study, _run("AAPL", bar_type))
    assert candidate.timeframe == "1-DAY"
    assert _oos_bar_type(candidate, study) == "1-DAY-LAST"


def test_fx_and_last_hashes_do_not_depend_on_the_snapshot_spelling():
    study = _study("EURUSD")
    mid, _ = candidates._new_candidate(study, _run("EURUSD", "1-DAY-MID"))
    bare, _ = candidates._new_candidate(study, _run("EURUSD", "1-DAY"))
    assert mid.candidate_hash == bare.candidate_hash


def test_an_fx_run_is_reproduced_with_the_bare_timeframe():
    spec = references._reproducible_spec(_run("EURUSD", "1-DAY-MID"))
    assert spec.timeframe == "1-DAY"


def _create(tmp_path, monkeypatch, symbol: str, timeframe: str):
    """``create_study`` up to its data check; the coverage stub has daily bars for any symbol."""
    from src.mcp_server import validation
    from src.mcp_server.settings import McpSettings
    from src.mcp_server.studies import lifecycle
    from src.mcp_server.studies.spec import build_study_spec

    span = {"start": "2000-01-03T00:00:00+00:00", "start_is_exact": True,
            "end": "2026-05-01T00:00:00+00:00", "bars": 6000}  # fmt: skip
    monkeypatch.setattr(
        validation,
        "catalog_availability",
        lambda s, c: {
            "symbol": s,
            "catalog": c,
            "backtestable": True,
            "timeframes": {"1-DAY": span},
        },
    )
    reached = {}

    def stop_before_the_database(spec, settings):
        reached["timeframe"] = spec.timeframe
        raise RuntimeError("data check passed")

    monkeypatch.setattr(lifecycle, "_pass_criteria", stop_before_the_database)
    settings = McpSettings(_env_file=None, jobs_dir=tmp_path / "jobs", vault_path=tmp_path)
    spec = build_study_spec(
        slug="fx-study", title="t", hypothesis="h", strategy="sma_crossover", symbols=[symbol],
        timeframe=timeframe, catalog="firstrate-fx",
        in_sample_start=date(2015, 1, 1), in_sample_end=date(2020, 12, 31),
        out_of_sample_start=date(2021, 1, 1), out_of_sample_end=date(2023, 12, 31),
        param_space={"fast_period": {"values": [5, 10]}}, trial_budget=3,
    )  # fmt: skip
    return lambda: lifecycle.create_study(settings, spec), reached


def test_a_study_asking_for_bars_its_symbol_lacks_is_refused(tmp_path, monkeypatch):
    create, _ = _create(tmp_path, monkeypatch, "AAPL", "1-DAY-MID")
    with pytest.raises(ToolFailure) as caught:
        create()
    assert caught.value.code == "data_check_failed"
    assert [e["code"] for e in caught.value.details["errors"]] == ["price_type_mismatch"]


@pytest.mark.parametrize(
    ("symbol", "timeframe"),
    [("EURUSD", "1-DAY-MID"), ("EURUSD", "1-DAY"), ("AAPL", "1-DAY-LAST"), ("AAPL", "1-DAY")],
)
def test_a_matching_or_bare_timeframe_is_stored_bare(tmp_path, monkeypatch, symbol, timeframe):
    create, reached = _create(tmp_path, monkeypatch, symbol, timeframe)
    with pytest.raises(RuntimeError, match="data check passed"):
        create()
    assert reached["timeframe"] == "1-DAY"
