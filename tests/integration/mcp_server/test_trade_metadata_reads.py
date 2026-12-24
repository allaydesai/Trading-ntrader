"""Trade metadata through ``get_trades`` and the run export, against a throwaway schema.

Rows are written straight to the schema (as the saving paths write them) so the reads can be
checked on their own: a mixed run, a run stored before the column existed, floats and Decimals
that must read back exactly, and the study trial ledger that reads must never touch.
"""

import csv
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from src.db.models.backtest import BacktestRun
from src.db.models.research import ResearchStudy, ResearchTrial
from src.db.models.trade import Trade
from src.db.repositories.research_repository import SyncResearchRepository
from src.mcp_server.analysis.run_reads import get_trades
from src.mcp_server.export import BACKTEST_TRADE_COLUMNS, export_results
from src.mcp_server.settings import McpSettings
from src.mcp_server.studies import ledger
from tests.integration.mcp_server.conftest import requires_postgres

pytestmark = [pytest.mark.integration, requires_postgres]

ANNOTATION = {"setup": "breakout", "signal_score": "2.5", "small": 1e-05, "level": 123456.789}


def _run(session, **fields) -> BacktestRun:
    run = BacktestRun(
        run_id=uuid4(),
        strategy_name="S",
        strategy_type="sma_crossover",
        instrument_symbol="AAPL",
        start_date=datetime(2024, 1, 1, tzinfo=timezone.utc),
        end_date=datetime(2024, 2, 1, tzinfo=timezone.utc),
        initial_capital=Decimal("100000"),
        data_source="catalog",
        execution_status="success",
        execution_duration_seconds=Decimal("1"),
        config_snapshot={},
        **fields,
    )
    session.add(run)
    session.flush()
    return run


def _trade(run, n: int, metadata=None, **extra) -> Trade:
    return Trade(
        backtest_run_id=run.id,
        instrument_id="AAPL",
        trade_id=f"P-{n}",
        venue_order_id=f"O-{n}",
        order_side="BUY",
        quantity=Decimal("10"),
        entry_price=Decimal("100"),
        exit_price=Decimal("101"),
        profit_loss=Decimal("10"),
        entry_timestamp=datetime(2024, 1, n, tzinfo=timezone.utc),
        exit_timestamp=datetime(2024, 1, n + 1, tzinfo=timezone.utc),
        trade_metadata=metadata,
        **extra,
    )


@pytest.fixture
def mixed_run(isolated_results):
    """One annotated trade, one unannotated (SQL NULL) and one annotated ``{}``."""
    with isolated_results.begin() as session:
        run = _run(session)
        session.add_all([_trade(run, 1, ANNOTATION), _trade(run, 2), _trade(run, 3, {})])
        return str(run.run_id)


@pytest.fixture
def old_run(isolated_results):
    """A run stored before the column existed: its trades never had a value set."""
    with isolated_results.begin() as session:
        run = _run(session)
        session.add_all([_trade(run, 1), _trade(run, 2)])
        # Prove the premise: SQL NULL, as an ADD COLUMN leaves existing rows.
        session.flush()
        nulls = session.execute(
            text("SELECT count(*) FROM trades WHERE trade_metadata IS NULL")
        ).scalar_one()
        assert nulls == 2
        return str(run.run_id)


def _settings(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Lab" / "results").mkdir(parents=True)
    return McpSettings(_env_file=None, vault_path=vault), vault / "Lab" / "results"


def test_get_trades_returns_the_object_null_and_empty_object(mixed_run):
    page = get_trades(mixed_run, 0, 100, max_limit=500)

    assert [t["trade_metadata"] for t in page["trades"]] == [ANNOTATION, None, {}]
    assert page["trades"][0]["trade_metadata"]["small"] == 1e-05
    assert page["trades"][0]["trade_metadata"]["level"] == 123456.789
    assert set(page["trades"][0]) == set(BACKTEST_TRADE_COLUMNS)


def test_get_trades_on_an_older_run_carries_null_and_every_other_field(old_run):
    page = get_trades(old_run, 0, 100, max_limit=500)

    assert len(page["trades"]) == 2
    for trade in page["trades"]:
        assert trade["trade_metadata"] is None
        assert tuple(trade) == BACKTEST_TRADE_COLUMNS  # every pre-existing key, then the new one
    assert page["trades"][0]["profit_loss"] == 10.0
    assert page["trades"][0]["instrument_id"] == "AAPL"
    assert page["trades"][0]["quantity"] == 10.0


def test_export_csv_cells_parse_in_a_mixed_run(mixed_run, tmp_path):
    settings, folder = _settings(tmp_path)

    out = export_results(settings, [mixed_run], "meta-export", "Lab/results", False)

    assert out["trades"] == 3
    rows = list(csv.DictReader((folder / "meta-export.trades.csv").open()))
    cells = [r["trade_metadata"] for r in rows]
    assert cells[0] == json.dumps(ANNOTATION, sort_keys=True, separators=(",", ":"))
    assert cells[1:] == ["null", "{}"]
    parsed = [json.loads(c) for c in cells]
    assert parsed == [ANNOTATION, None, {}]
    assert parsed[0]["small"] == 1e-05 and parsed[0]["level"] == 123456.789
    assert json.loads((folder / "meta-export.json").read_text())["runs"][0]["run_id"] == mixed_run


def test_export_of_an_older_run_has_null_cells_in_every_row(old_run, tmp_path):
    settings, folder = _settings(tmp_path)

    export_results(settings, [old_run], "old-export", "Lab/results", False)

    rows = list(csv.DictReader((folder / "old-export.trades.csv").open()))
    assert [r["trade_metadata"] for r in rows] == ["null", "null"]


def test_export_over_the_metadata_cap_is_refused_before_anything_is_written(
    mixed_run, tmp_path, monkeypatch
):
    from src.mcp_server import export
    from src.mcp_server.errors import ToolFailure

    settings, folder = _settings(tmp_path)
    monkeypatch.setattr(export, "MAX_EXPORT_METADATA_BYTES", 10)

    with pytest.raises(ToolFailure) as caught:
        export_results(settings, [mixed_run], "too-big", "Lab/results", False)

    assert caught.value.code == "export_too_large"
    assert list(folder.iterdir()) == []


def test_reading_and_exporting_leave_the_study_trial_ledger_unchanged(isolated_results, tmp_path):
    with isolated_results.begin() as session:
        run = _run(session)
        session.add_all([_trade(run, 1, ANNOTATION), _trade(run, 2)])
        repo = SyncResearchRepository(session)
        study = repo.add_study(
            ResearchStudy(
                slug="meta-study",
                title="Metadata study",
                hypothesis="Filters are read from stored trades",
                strategy_type="sma_crossover",
                symbols=["AAPL"],
                timeframe="1-DAY",
                catalog="e2e-test",
                starting_balance=Decimal("100000"),
                param_space={"fast_period": {"values": [5, 10]}},
                is_start=date(2018, 1, 1),
                is_end=date(2019, 12, 31),
                oos_start=date(2020, 1, 1),
                oos_end=date(2020, 12, 31),
                pass_criteria=["G0"],
                trial_budget=5,
                tags=[],
            )
        )
        trial = repo.add_trial(
            ResearchTrial(
                study_pk=study.id,
                version=1,
                role="in_sample",
                job_id="job-1",
                counted=True,
                strategy_type="sma_crossover",
                symbol="AAPL",
                params={},
                config_hash="h" * 64,
                start=date(2018, 1, 1),
                end=date(2019, 12, 31),
            )
        )
        repo.settle_trial(trial, state="completed", run_id=run.run_id)
        run_id = str(run.run_id)

    def _ledger():
        with isolated_results.begin() as session:
            repo = SyncResearchRepository(session)
            study = repo.find_study("meta-study")
            return ledger.budget(study, repo.trials(study))

    before = _ledger()
    assert before == {"used": 1, "budget": 5, "remaining": 4}

    get_trades(run_id, 0, 100, max_limit=500)
    settings, _folder = _settings(tmp_path)
    export_results(settings, [run_id], "study-export", "Lab/results", False)

    assert _ledger() == before


def test_loading_a_run_with_its_trades_does_not_read_their_metadata(isolated_results, mixed_run):
    """``BacktestRun.trades`` is eager: the field is deferred so those reads stay light."""
    from uuid import UUID

    from sqlalchemy import inspect

    from src.db.repositories.backtest_repository_sync import SyncBacktestRepository

    with isolated_results() as session:
        (run,) = SyncBacktestRepository(session).find_by_run_ids([UUID(mixed_run)])
        assert len(run.trades) == 3
        for trade in run.trades:
            assert "trade_metadata" in inspect(trade).unloaded


def test_the_export_budget_counts_bytes_not_characters(isolated_results, tmp_path, monkeypatch):
    from src.mcp_server import export
    from src.mcp_server.errors import ToolFailure

    note = "é" * 3000  # 3000 characters, 6000 bytes
    with isolated_results.begin() as session:
        run = _run(session)
        session.add(_trade(run, 1, {"note": note}))
        run_id = str(run.run_id)
    settings, _folder = _settings(tmp_path)

    monkeypatch.setattr(export, "MAX_EXPORT_METADATA_BYTES", 5000)  # between chars and bytes
    with pytest.raises(ToolFailure) as caught:
        export_results(settings, [run_id], "bytes", "Lab/results", False)
    assert caught.value.code == "export_too_large"

    monkeypatch.setattr(export, "MAX_EXPORT_METADATA_BYTES", 8000)
    export_results(settings, [run_id], "bytes", "Lab/results", False)
    cell = list(
        csv.DictReader(
            (tmp_path / "vault" / "Lab" / "results" / "bytes.trades.csv").open(encoding="utf-8")
        )
    )[0]["trade_metadata"]
    assert json.loads(cell) == {"note": note}


def test_the_export_does_not_read_trades_before_checking_the_budget(
    isolated_results, mixed_run, tmp_path, monkeypatch
):
    from sqlalchemy import event

    from src.mcp_server import export
    from src.mcp_server.errors import ToolFailure

    statements = []
    engine = isolated_results.kw["bind"]
    event.listen(engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
    monkeypatch.setattr(export, "MAX_EXPORT_METADATA_BYTES", 10)
    settings, _folder = _settings(tmp_path)

    with pytest.raises(ToolFailure):
        export_results(settings, [mixed_run], "early", "Lab/results", False)

    selects_of_trades = [
        s for s in statements if "FROM trades" in s and "octet_length" not in s.lower()
    ]
    assert selects_of_trades == [], "trade rows were read before the budget was checked"


def test_check_runs_metadata_refuses_an_oversized_run_and_ignores_unknown_ones(
    mixed_run, monkeypatch
):
    from uuid import uuid4

    from src.mcp_server import export
    from src.mcp_server.errors import ToolFailure

    export.check_runs_metadata([mixed_run])  # well under the cap
    export.check_runs_metadata([str(uuid4())])  # a run that does not exist adds nothing

    monkeypatch.setattr(export, "MAX_EXPORT_METADATA_BYTES", 10)
    with pytest.raises(ToolFailure) as caught:
        export.check_runs_metadata([mixed_run])
    assert caught.value.code == "export_too_large"
