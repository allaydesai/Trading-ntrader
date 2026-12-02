"""``run_regime_attribution`` and its vault export through an in-memory MCP client (2.8).

Moved from the component tier, as 1.11 was: the snapshot and stored-report checks need the
calendar's and the reports' PL/pgSQL triggers. Storage is real Postgres in a throwaway
schema holding the run tables and the regime tables (``search_path`` is that schema alone,
so nothing reaches ``public``). Reference bars are a fixture frame; the calendar is built
from it by ``build_regime_calendar``.
"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pandas as pd
import pytest
from mcp import Client
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from src.config import get_settings
from src.db.base import Base
from src.db.models.backtest import BacktestRun, PerformanceMetrics, RunEquityCurve
from src.db.models.catalog_instrument import CatalogInstrument
from src.db.models.regime import (
    RegimeCalendarBuild,
    RegimeCalendarVersion,
    RegimeLabel,
    RegimeReport,
)
from src.db.models.trade import Trade
from src.db.models.trading_session import TradingSession
from src.mcp_server.analysis import regime_calendar, regime_export, regime_reports
from src.mcp_server.context import ServerContext
from src.mcp_server.errors import ToolFailure
from src.mcp_server.server import build_server
from src.mcp_server.settings import McpSettings
from tests.integration.mcp_server.conftest import requires_postgres
from tests.integration.mcp_server.test_regime_calendar_tools import make_bars

pytestmark = [pytest.mark.integration, requires_postgres]

TABLES = [
    t.__table__
    for t in (
        BacktestRun, PerformanceMetrics, TradingSession, Trade, RunEquityCurve,
        RegimeCalendarVersion, RegimeLabel, RegimeCalendarBuild, RegimeReport,
        CatalogInstrument,
    )
]  # fmt: skip
INITIAL = 1_000_000.0
#: The default detector calendar is version 2: each trend detector x volatility.
SMA = "sma200/volatility"
CROSSED = ["sma200/volatility", "sma50/volatility", "channel100/volatility", "swing5/volatility"]
DETECTOR_V1 = {"sma50": None, "channel100": None, "swing5": None, "volatility": None}


@pytest.fixture
def store(request, monkeypatch):
    worker = getattr(request.config, "workerinput", {}).get("workerid", "master")
    schema = f"test_regime_report_{worker}".replace("-", "_")
    url = get_settings().database_url
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        Base.metadata.create_all(conn, tables=TABLES, checkfirst=False)
        conn.execute(  # SPY as the real catalog records it: an ETF, no multiplier
            CatalogInstrument.__table__.insert(),
            {"ticker": "SPY", "catalog_name": "firstrate-etf", "asset_class": "ETF"},
        )
    maker = sessionmaker(engine, expire_on_commit=False)

    @contextmanager
    def session():
        s = maker()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    for module in (regime_calendar, regime_reports, regime_export):
        monkeypatch.setattr(module, "get_sync_session", session)
    yield session
    engine.dispose()
    with create_engine(url).begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


@pytest.fixture
def bars(monkeypatch):
    holder = {"frame": make_bars(700)}
    monkeypatch.setattr(regime_calendar, "load_reference_bars", lambda c, s: holder["frame"])
    monkeypatch.setattr(regime_reports, "load_reference_bars", lambda c, s: holder["frame"])
    return holder


@pytest.fixture
def server(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Lab" / "results").mkdir(parents=True)
    settings = McpSettings(_env_file=None, jobs_dir=tmp_path / "jobs", vault_path=vault)
    return build_server(ServerContext(settings=settings))


async def _call(server, name, args=None):
    async with Client(server) as client:
        result = await client.call_tool(name, args or {})
    assert not result.is_error, result.content
    return result.structured_content


def _stamp(day: date) -> int:
    return int(datetime.combine(day, time(), tzinfo=timezone.utc).timestamp())


def seed_run(
    store,
    days: list[date],
    *,
    basis: str = "mark_to_market",
    symbol: str = "SPY",
    data_source: str = "catalog:firstrate-etf",
) -> str:
    """A stored SPY run over ``days``: a drifting curve, a few trades, one still open."""
    values = [INITIAL * (1 + 0.0004 * (i % 37) - 0.0002 * (i % 11)) for i in range(len(days))]
    run = BacktestRun(
        run_id=uuid4(), strategy_name="Fixture", strategy_type="fixture",
        instrument_symbol=symbol, start_date=datetime.combine(days[0], time(), timezone.utc),
        end_date=datetime.combine(days[-1], time(), timezone.utc),
        initial_capital=Decimal(str(INITIAL)), data_source=data_source,
        execution_status="success", execution_duration_seconds=Decimal("1"),
        config_snapshot={"metrics_basis": basis, "config": {}},
    )  # fmt: skip
    with store() as session:
        session.add(run)
        session.flush()
        session.add(
            PerformanceMetrics(
                backtest_run_id=run.id, total_return=Decimal("0"),
                final_balance=Decimal(str(round(values[-1], 2))), total_trades=3,
                winning_trades=1, losing_trades=2,
            )
        )  # fmt: skip
        session.add(
            RunEquityCurve(
                backtest_run_id=run.id,
                points=[{"time": _stamp(d), "value": v} for d, v in zip(days, values)],
            )
        )
        for i, (start, end) in enumerate(((5, 9), (40, 52), (120, 130), (len(days) - 3, None))):
            entry = datetime.combine(days[start], time(5), timezone.utc)
            exit_ = None if end is None else datetime.combine(days[end], time(5), timezone.utc)
            session.add(
                Trade(
                    backtest_run_id=run.id, instrument_id="SPY.ARCA", trade_id=f"t{i}",
                    venue_order_id=f"o{i}", order_side="BUY" if i % 2 else "SELL",
                    quantity=Decimal("10"), entry_price=Decimal("100"),
                    exit_price=None if end is None else Decimal("101"),
                    profit_loss=Decimal("0") if end is None else Decimal(str(10 * (i - 1))),
                    entry_timestamp=entry, exit_timestamp=exit_,
                )
            )  # fmt: skip
    return str(run.run_id)


def _run_days(frame: pd.DataFrame, first: int, last: int | None = None) -> list[date]:
    return list(frame.index[first:last])


async def test_a_realised_basis_run_is_refused(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300), basis="realised")
    data = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    assert data["ok"] is False and data["error"]["code"] == "curve_missing"
    assert "reproduce_run" in data["error"]["fix"]


async def test_lag_defaults_per_label_set_and_ground_truth_refuses_any_lag(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    detector = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    assert detector["ok"] is True and detector["lag_days"] == 1
    truth = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "label_set": "ground_truth"}
    )
    assert truth["ok"] is True and truth["lag_days"] == 0
    for lag in (0, 1):
        refused = await _call(
            server,
            "run_regime_attribution",
            {"run_ids": [run_id], "label_set": "ground_truth", "lag_days": lag},
        )
        assert refused["ok"] is False and refused["error"]["code"] == "lag_not_allowed"


async def test_payload_records_versions_hash_params_and_overrides(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    data = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "min_days": 40})
    (calendar,) = data["calendar"]
    assert (calendar["version"], calendar["build_no"], calendar["label_set"]) == (1, 1, "detector")
    assert len(data["labels_hash"]) == 64
    assert data["params"]["min_days"] == 40 and data["params"]["lag_days"] == 1
    assert data["overrides"] == {"min_days": 40} and data["declared_robustness_check"] is True
    (run,) = data["runs"]
    family = run["families"][SMA]
    assert family["reconciliation"]["reconciles"] is True
    with store() as session:
        # The build stored the calendar's scorecard; the profile is the one other report.
        row = session.scalars(select(RegimeReport).where(RegimeReport.kind == "profile")).one()
        assert str(row.report_id) == data["report_id"]
        assert row.calendar_version_ids == [{"version_id": calendar["version_id"], "build_no": 1}]
        assert row.labels_hash == data["labels_hash"] and row.hindsight is False
        assert row.params["overrides"] == {"min_days": 40}


async def test_hindsight_stamp_only_on_ground_truth(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    truth = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "label_set": "ground_truth"}
    )
    assert truth["hindsight"] is True and truth["stamp"] == "hindsight, not tradeable"
    assert set(truth["runs"][0]["families"]) >= {"leg_major", "ranging", "volatility", "cross"}
    detector = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    assert detector["hindsight"] is False and "stamp" not in detector


async def test_ground_truth_snapshot_reproduces_after_values_fill_in(server, store, bars):
    """Stored at build 1; a later build fills the last sessions' values; as of build 1 the
    rerun reads the same rows (hash match) and gives identical buckets."""
    await _call(server, "build_regime_calendar")
    days = _run_days(bars["frame"], 400)
    run_id = seed_run(store, days)
    args = {"run_ids": [run_id], "label_set": "ground_truth"}
    first = await _call(server, "run_regime_attribution", args)
    bars["frame"] = make_bars(760)  # same seed: the first 700 bars are unchanged
    built = await _call(server, "build_regime_calendar")
    assert built["versions"]["ground_truth"]["build_no"] == 2
    again = await _call(server, "run_regime_attribution", {**args, "as_of_build": 1})
    assert again["labels_hash"] == first["labels_hash"]
    assert again["runs"][0]["families"] == first["runs"][0]["families"]
    assert again["overrides"] == {} and again["params"]["as_of_build"] == 1
    latest = await _call(server, "run_regime_attribution", args)
    assert latest["labels_hash"] != first["labels_hash"]
    assert latest["runs"][0]["families"] != first["runs"][0]["families"]


async def test_detector_saturday_past_data_end_stays_unlabelled_on_a_rerun(server, store, bars):
    bars["frame"] = make_bars(700).iloc[:-1]
    frame = bars["frame"]
    friday = next(d for d in reversed(frame.index) if d.weekday() == 4)
    bars["frame"] = frame[frame.index <= friday]
    await _call(server, "build_regime_calendar")
    days = [*_run_days(bars["frame"], 400), friday + timedelta(days=1)]
    run_id = seed_run(store, days)
    first = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    assert first["runs"][0]["families"][SMA]["unlabelled"]["days"] == 1
    bars["frame"] = make_bars(700)[lambda f: f.index <= friday + timedelta(days=3)]
    built = await _call(server, "build_regime_calendar")
    assert built["versions"]["detector"]["build_no"] == 2
    again = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "as_of_build": 1})
    assert again["runs"][0]["families"][SMA]["unlabelled"]["days"] == 1
    assert again["labels_hash"] == first["labels_hash"]
    latest = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    assert latest["runs"][0]["families"][SMA]["unlabelled"]["days"] == 0


async def test_two_runs_report_correlation_overall_and_per_bucket(server, store, bars):
    await _call(server, "build_regime_calendar")
    days = _run_days(bars["frame"], 300)
    one, two = seed_run(store, days), seed_run(store, days[50:])
    data = await _call(server, "run_regime_attribution", {"run_ids": [one, two]})
    corr = data["correlation"][SMA]
    assert corr["shared_days"] == len(days) - 50
    assert corr["overall"][one][two] == pytest.approx(corr["overall"][two][one])
    assert [b["bucket"] for b in corr["buckets"]] == ["up/high", "up/low", "down/high", "down/low"]


async def test_export_writes_both_files_with_the_stamp(server, store, bars, tmp_path):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    truth = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "label_set": "ground_truth"}
    )
    out = await _call(
        server, "export_results", {"slug": "gt-fixture", "regime_report": truth["report_id"]}
    )
    assert out["ok"] is True
    folder = tmp_path / "vault" / "Lab" / "results"
    stored = (folder / "gt-fixture.regime.json").read_text()
    note = (folder / "gt-fixture.regime.md").read_text()
    assert '"hindsight": true' in stored and "hindsight, not tradeable" in stored
    assert note.startswith("> **hindsight, not tradeable**")
    assert truth["labels_hash"] in note
    refused = await _call(
        server,
        "export_results",
        {"slug": "gt-fixture", "regime_report": truth["report_id"], "folder": "Elsewhere"},
    )
    assert refused["ok"] is False and refused["error"]["code"] == "folder_not_allowed"
    again = await _call(
        server, "export_results", {"slug": "gt-fixture", "regime_report": truth["report_id"]}
    )
    assert again["ok"] is False and again["error"]["code"] == "file_exists"


async def test_a_rerun_pinned_to_the_default_version_is_no_override(server, store, bars):
    """The documented rerun (calendar_version + as_of_build of the default definition's
    version) reproduces the report: same hash, families and no override."""
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    first = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    (calendar,) = first["calendar"]
    again = await _call(
        server,
        "run_regime_attribution",
        {"run_ids": [run_id], "calendar_version": calendar["version"], "as_of_build": 1},
    )
    assert again["overrides"] == {} and again["declared_robustness_check"] is False
    assert again["labels_hash"] == first["labels_hash"]
    assert again["runs"] == first["runs"]


async def test_a_pinned_non_default_version_is_a_declared_override(server, store, bars):
    await _call(server, "build_regime_calendar")
    await _call(
        server,
        "build_regime_calendar",
        {"definition_overrides": {"ground_truth": {"ranging_threshold": 0.3}}},
    )
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    args = {"run_ids": [run_id], "label_set": "ground_truth", "calendar_version": 2}
    data = await _call(server, "run_regime_attribution", args)
    assert data["overrides"] == {"calendar_version": 2}
    assert data["declared_robustness_check"] is True


async def test_a_negative_seed_is_refused_with_a_fix(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    data = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "seed": -1})
    assert data["ok"] is False and data["error"]["code"] == "invalid_seed"


async def test_a_changed_benchmark_bar_is_refused_not_silently_reread(server, store, bars):
    """The benchmark closes are checked against the calendar's stored bar hashes, so a
    rerun cannot pick up a corrected historical close while labels_hash still matches."""
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    first = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    assert first["ok"] is True
    changed = bars["frame"].copy()
    changed.iloc[450, changed.columns.get_loc("close")] *= 1.01
    bars["frame"] = changed
    again = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "as_of_build": 1})
    assert again["ok"] is False and again["error"]["code"] == "reference_bars_changed"
    assert "new_revision" in again["error"]["fix"]


#: The phase 2 drift definition, verbatim: a default report must keep it.
SIDE_DRIFT_TEXT = (
    "benchmark daily return x the side held into each day (+1 long, -1 short, 0 flat), "
    "mean x252; position size is not scaled"
)


async def test_the_default_payload_is_the_phase_2_payload(server, store, bars):
    """No drift_scaling key anywhere unless asked for, and an explicit 'side' is the same
    report, so every stored phase 2 report reproduces."""
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    default = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    side = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "drift_scaling": "side"}
    )
    for data in (default, side):
        assert "drift_scaling" not in data and "drift_scaling" not in data["params"]
        assert data["definitions"]["drift_return"] == SIDE_DRIFT_TEXT
        assert data["overrides"] == {}
    assert side["runs"] == default["runs"] and side["params"] == default["params"]
    assert "mean_position_weight" not in default["runs"][0]["families"][SMA]["rows"][0]
    with store() as session:
        rows = session.scalars(select(RegimeReport)).all()
        assert all("drift_scaling" not in r.params for r in rows)


async def test_position_scaled_drift_is_recorded_and_moves_only_the_drift(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    plain = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    data = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "drift_scaling": "position"}
    )
    assert data["ok"] is True and data["drift_scaling"] == "position"
    assert data["params"]["drift_scaling"] == "position"
    assert data["overrides"] == {} and data["declared_robustness_check"] is False
    assert "position" in data["definitions"]["drift_return"]
    assert "mean_position_weight" in data["definitions"]
    rows = data["runs"][0]["families"][SMA]["rows"]
    before = plain["runs"][0]["families"][SMA]["rows"]
    drift = ("drift_return", "excess_vs_drift", "mean_position_weight")
    for row, old in zip(rows, before):
        assert "mean_position_weight" in row
        assert {k: v for k, v in row.items() if k not in drift} == {
            k: v for k, v in old.items() if k not in drift
        }
    with store() as session:
        stored = session.scalars(
            select(RegimeReport).where(RegimeReport.report_id == data["report_id"])
        ).one()
        assert stored.params["drift_scaling"] == "position"


async def test_position_scaled_drift_needs_the_reference_to_be_the_traded_symbol(
    server, store, bars
):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300), symbol="QQQ")
    data = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "drift_scaling": "position"}
    )
    assert data["ok"] is False and data["error"]["code"] == "drift_scaling_unavailable"
    assert "QQQ" in data["error"]["message"] and data["error"]["fix"]
    plain = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    assert plain["ok"] is True


async def test_position_scaled_drift_refuses_fx_and_futures_runs(server, store, bars):
    """Quantity x close is not USD notional for a pair quoted in another currency, and no
    futures multiplier is stored with a trade. A run from a catalog with no instrument row,
    or from no catalog at all (its own instrument cannot be verified), is refused too:
    eligibility is never guessed from a name."""
    await _call(server, "build_regime_calendar")
    with store() as session:
        session.add_all([
            CatalogInstrument(ticker="SPY", catalog_name="fut", asset_class="FUTURES",
                              multiplier=Decimal("50"), currency="USD"),
            CatalogInstrument(ticker="SPY", catalog_name="pairs", asset_class="FX",
                              multiplier=Decimal("1"), currency="JPY"),
        ])  # fmt: skip
    for source in ("catalog:fut", "catalog:pairs", "catalog:unlisted", "ibkr"):
        run_id = seed_run(store, _run_days(bars["frame"], 300), data_source=source)
        data = await _call(
            server, "run_regime_attribution", {"run_ids": [run_id], "drift_scaling": "position"}
        )
        assert data["ok"] is False and data["error"]["code"] == "drift_scaling_unavailable"


async def test_a_futures_reference_is_refused_whatever_its_catalog_is_called(server, store, bars):
    """The calendar's own catalog is judged by its instrument row, not by a '-futures'
    suffix: here 'firstrate-etf' records SPY as a 50x future."""
    await _call(server, "build_regime_calendar")
    with store() as session:
        row = session.scalars(select(CatalogInstrument)).one()
        row.asset_class, row.multiplier = "FUTURES", Decimal("50")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    data = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "drift_scaling": "position"}
    )
    assert data["ok"] is False and data["error"]["code"] == "drift_scaling_unavailable"


async def test_an_unsized_trade_is_a_structured_refusal(server, store, bars, monkeypatch):
    """The trades table refuses a non-positive quantity (CHECK positive_quantity), so an
    unsized record is simulated at the reader; the tool still answers with a code and fix."""
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    read = regime_reports.load_trades
    monkeypatch.setattr(
        regime_reports,
        "load_trades",
        lambda session, sleeve: [replace(t, quantity=0.0) for t in read(session, sleeve)],
    )
    data = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "drift_scaling": "position"}
    )
    assert data["ok"] is False and data["error"]["code"] == "drift_scaling_unavailable"
    assert data["error"]["fix"]
    plain = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    assert plain["ok"] is True


async def test_an_unknown_drift_scaling_is_refused_with_a_fix(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    data = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "drift_scaling": "notional"}
    )
    assert data["ok"] is False and data["error"]["code"] == "invalid_drift_scaling"


async def test_the_vault_note_names_position_scaled_drift_only_when_used(
    server, store, bars, tmp_path
):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    folder = tmp_path / "vault" / "Lab" / "results"
    for slug, extra in (("plain", {}), ("scaled", {"drift_scaling": "position"})):
        data = await _call(server, "run_regime_attribution", {"run_ids": [run_id], **extra})
        await _call(server, "export_results", {"slug": slug, "regime_report": data["report_id"]})
    plain, scaled = ((folder / f"{s}.regime.md").read_text() for s in ("plain", "scaled"))
    assert "Pos. weight" not in plain and "position-scaled" not in plain
    assert "- drift: position-scaled" in scaled and "| Pos. weight |" in scaled


# -- report_version 2: the Q16 stop-rule reading (design.md 13, Q16) ---------------------


async def test_the_default_report_has_no_report_version_or_stop_rule(server, store, bars):
    """Version 1 is the phase 2 payload: no new key, and an explicit 1 is the same report."""
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    args = {"run_ids": [run_id], "label_set": "ground_truth"}
    default = await _call(server, "run_regime_attribution", args)
    one = await _call(server, "run_regime_attribution", {**args, "report_version": 1})
    for data in (default, one):
        assert "report_version" not in data and "report_version" not in data["params"]
        assert "stop_rule" not in data["runs"][0] and "stop_rule" not in data["definitions"]
        assert "exploratory" not in data["runs"][0]["families"]["cross"]
    assert one["runs"] == default["runs"] and one["params"] == default["params"]


async def test_report_version_2_flags_the_cross_and_records_the_verdict(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    args = {"run_ids": [run_id], "label_set": "ground_truth"}
    plain = await _call(server, "run_regime_attribution", args)
    data = await _call(server, "run_regime_attribution", {**args, "report_version": 2})
    assert data["ok"] is True and data["report_version"] == 2
    assert data["params"]["report_version"] == 2
    assert data["overrides"] == {} and data["declared_robustness_check"] is False
    assert "Q16" in data["definitions"]["stop_rule"]
    run = data["runs"][0]
    assert run["families"]["cross"]["exploratory"] is True
    assert run["stop_rule"]["verdict"] in ("dependence", "no_dependence", "insufficient_evidence")
    assert "cross" not in run["stop_rule"]["deciding"]
    old = plain["runs"][0]["families"]
    assert {k: v for k, v in run["families"].items() if k != "cross"} == {
        k: v for k, v in old.items() if k != "cross"
    }
    with store() as session:
        stored = session.scalars(
            select(RegimeReport).where(RegimeReport.report_id == data["report_id"])
        ).one()
        assert stored.params["report_version"] == 2


async def test_an_unknown_report_version_is_refused_with_a_fix(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    data = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "report_version": 5})
    assert data["ok"] is False and data["error"]["code"] == "invalid_report_version"


async def test_the_vault_note_marks_the_cross_exploratory_only_in_version_2(
    server, store, bars, tmp_path
):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    folder = tmp_path / "vault" / "Lab" / "results"
    for slug, extra in (("v1", {}), ("v2", {"report_version": 2})):
        args = {"run_ids": [run_id], "label_set": "ground_truth", **extra}
        data = await _call(server, "run_regime_attribution", args)
        await _call(server, "export_results", {"slug": slug, "regime_report": data["report_id"]})
    v1, v2 = ((folder / f"{s}.regime.md").read_text() for s in ("v1", "v2"))
    assert "exploratory" not in v1 and "Stop rule" not in v1
    assert "Stop rule (Q16): **" in v2 and "insufficient_evidence in: " in v2
    assert "#### cross (scale: " in v2 and "exploratory, not in the stop rule" in v2


async def test_a_detector_report_version_2_carries_no_stop_rule_definition(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    data = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "report_version": 2})
    assert data["ok"] is True and data["report_version"] == 2
    assert "stop_rule" not in data["definitions"] and "stop_rule" not in data["runs"][0]


@pytest.mark.parametrize("bad", [True, 2.0, "2"])
def test_a_non_int_report_version_is_a_structured_refusal(bad):
    """Direct callers get invalid_report_version, never a bare ValueError or a silent v1;
    the check runs before any database read."""
    with pytest.raises(ToolFailure) as refused:
        regime_reports.run_regime_attribution(["any"], report_version=bad)
    assert refused.value.code == "invalid_report_version"


async def test_detector_buckets_are_each_trend_detector_x_volatility(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_ids = [seed_run(store, _run_days(bars["frame"], 300)) for _ in range(2)]
    data = await _call(server, "run_regime_attribution", {"run_ids": run_ids, "min_days": 20})
    for run in data["runs"]:
        assert list(run["families"]) == CROSSED
        for family in run["families"].values():
            assert [r["bucket"] for r in family["rows"]] == [
                "up/high", "up/low", "down/high", "down/low",
            ]  # fmt: skip
            assert family["reconciliation"]["reconciles"] is True
    assert list(data["correlation"]) == CROSSED


async def test_a_detector_v1_report_still_has_the_single_sma200_family(server, store, bars):
    """A stored v1 report reruns as it was, beside the v2 default."""
    v1 = {"definition_overrides": {"detector": DETECTOR_V1}}
    await _call(server, "build_regime_calendar", v1)
    await _call(server, "build_regime_calendar")  # detector v2, the new default
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    pinned = await _call(
        server, "run_regime_attribution", {"run_ids": [run_id], "calendar_version": 1}
    )
    assert list(pinned["runs"][0]["families"]) == ["sma200"]
    assert pinned["calendar"][0]["version"] == 1
    default = await _call(server, "run_regime_attribution", {"run_ids": [run_id]})
    assert list(default["runs"][0]["families"]) == CROSSED
    assert default["calendar"][0]["version"] == 2
    # The v2 cross splits the v1 sma200 buckets by volatility, so the P&L adds back up.
    up = pinned["runs"][0]["families"]["sma200"]["rows"][0]
    crossed = {r["bucket"]: r for r in default["runs"][0]["families"][SMA]["rows"]}
    assert crossed["up/high"]["days"] + crossed["up/low"]["days"] <= up["days"]


async def test_a_scorecard_id_is_refused_by_the_profile_export_and_writes_nothing(
    server, store, bars, tmp_path
):
    built = await _call(server, "build_regime_calendar")
    card = built["scorecard"]["report_id"]
    out = await _call(server, "export_results", {"slug": "card", "regime_report": card})
    assert out["ok"] is False and out["error"]["code"] == "not_a_profile"
    assert "get_regime_scorecard" in out["error"]["fix"]
    folder = tmp_path / "vault" / "Lab" / "results"
    assert not list(folder.glob("card.*"))


# -- report_version 3: phase 4 verdicts (design.md 5.8, D21-D26) ----------------------------


async def _profiles(server, store, bars, **extra):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    args = {"run_ids": [run_id], "report_version": 3, **extra}
    detector = await _call(server, "run_regime_attribution", args)
    return run_id, detector


async def test_version_3_reconciles_trades_and_reports_verdicts(server, store, bars):
    run_id, detector = await _profiles(server, store, bars)
    assert detector["ok"] is True and detector["report_version"] == 3
    assert detector["params"]["report_version"] == 3 and detector["overrides"] == {}
    (run,) = detector["runs"]
    for family in run["families"].values():
        check = family["trades"]["reconciliation"]
        assert check == {
            "closed_sum": 3, "total_trades": 3, "open_trades": 1, "trade_rows": 4,
            "reconciles": True,
        }  # fmt: skip
    assert set(run["verdicts"]["families"]) == set(run["families"])
    assert [r["definition"] for r in run["panel"]["rows"]] == [
        "sma200", "sma50", "channel100", "swing5",
    ]  # fmt: skip
    # the run trades SPY, an ETF: the Q15 comparator is available
    weight = run["verdicts"]["drift_comparator"]["mean_position_weight"]
    assert weight is not None and weight != 0
    assert "verdicts" in detector["definitions"]
    assert detector["hindsight"] is False


async def test_a_trade_count_mismatch_is_reported_not_hidden(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    with store() as session:
        run = session.scalars(select(BacktestRun).where(BacktestRun.run_id == run_id)).one()
        metrics = session.scalars(
            select(PerformanceMetrics).where(PerformanceMetrics.backtest_run_id == run.id)
        ).one()
        metrics.total_trades, metrics.winning_trades = 5, 3  # total = wins + losses
    data = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "report_version": 3})
    (run,) = data["runs"]
    assert all(not f["trades"]["reconciliation"]["reconciles"] for f in run["families"].values())
    assert any("total_trades" in note for note in run["notes"])


async def test_the_comparator_is_unavailable_for_a_run_on_another_symbol(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300), symbol="QQQ")
    data = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "report_version": 3})
    comparator = data["runs"][0]["verdicts"]["drift_comparator"]
    assert comparator["mean_position_weight"] is None
    assert "QQQ" in comparator["unavailable"]


async def test_ground_truth_names_a_detector_report_for_the_comparison(server, store, bars):
    run_id, detector = await _profiles(server, store, bars)
    truth = await _call(
        server,
        "run_regime_attribution",
        {"run_ids": [run_id], "label_set": "ground_truth", "report_version": 3,
         "detector_report": detector["report_id"]},
    )  # fmt: skip
    assert truth["ok"] is True and truth["hindsight"] is True
    assert truth["overrides"] == {} and truth["params"]["detector_report"] == detector["report_id"]
    meta = truth["comparison"]
    assert meta["detector_report"] == detector["report_id"]
    with store() as session:
        card = session.scalars(select(RegimeReport).where(RegimeReport.kind == "scorecard")).one()
    assert meta["scorecard_report"] == str(card.report_id) and meta["stale"] is False
    (run,) = truth["runs"]
    assert set(run["comparison"]) >= {"raw", "holm", "rated_well", "thresholds"}
    assert run["comparison"]["raw"]["conclusion"] in {
        "regime_irrelevant", "regime_detectable", "detected_too_late",
        "insufficient_evidence", "unmatched",
    }  # fmt: skip
    assert set(run["verdicts"]["stop_rule"]) == {"raw", "holm"}
    assert "panel" not in run


@pytest.mark.parametrize(
    "case",
    [
        "not_a_uuid",
        "unknown",
        "ground_truth_report",
        "version_2",
        "other_runs",
        "detector_call",
        "other_min_trades",
        "other_seed",
        "robustness_check",
    ],
)
async def test_a_bad_detector_report_is_refused(server, store, bars, case):
    run_id, detector = await _profiles(server, store, bars)
    report = detector["report_id"]
    args = {"run_ids": [run_id], "label_set": "ground_truth", "report_version": 3}
    if case == "not_a_uuid":
        report = "nope"
    elif case == "unknown":
        report = "00000000-0000-0000-0000-000000000000"
    elif case == "ground_truth_report":
        report = (await _call(server, "run_regime_attribution", args))["report_id"]
    elif case == "version_2":
        v2 = {"run_ids": [run_id], "report_version": 2}
        report = (await _call(server, "run_regime_attribution", v2))["report_id"]
    elif case == "other_runs":
        other = seed_run(store, _run_days(bars["frame"], 320))
        args["run_ids"] = [other]
    elif case == "detector_call":
        args["label_set"] = "detector"
    elif case == "other_min_trades":
        args["min_trades"] = 5
    elif case == "other_seed":
        args["seed"] = 1
    elif case == "robustness_check":  # a lag-0 detector reading is a declared robustness check
        lag0 = {"run_ids": [run_id], "report_version": 3, "lag_days": 0}
        report = (await _call(server, "run_regime_attribution", lag0))["report_id"]
    data = await _call(server, "run_regime_attribution", {**args, "detector_report": report})
    assert data["ok"] is False and data["error"]["code"] == "invalid_detector_report", data
    assert data["error"]["fix"]


async def test_a_run_without_stored_metrics_says_the_count_is_unavailable(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    with store() as session:
        run = session.scalars(select(BacktestRun).where(BacktestRun.run_id == run_id)).one()
        session.delete(
            session.scalars(
                select(PerformanceMetrics).where(PerformanceMetrics.backtest_run_id == run.id)
            ).one()
        )
    data = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "report_version": 3})
    (run,) = data["runs"]
    for family in run["families"].values():
        assert family["trades"]["reconciliation"]["reconciles"] is None
    assert any("total_trades is not stored" in note for note in run["notes"])
    assert not any("does not reconcile" in note for note in run["notes"])


async def test_detector_report_needs_report_version_3(server, store, bars):
    run_id, detector = await _profiles(server, store, bars)
    data = await _call(
        server,
        "run_regime_attribution",
        {"run_ids": [run_id], "label_set": "ground_truth", "report_version": 2,
         "detector_report": detector["report_id"]},
    )  # fmt: skip
    assert data["ok"] is False and data["error"]["code"] == "invalid_detector_report"


async def test_the_vault_note_shows_verdicts_panel_and_leads(server, store, bars, tmp_path):
    run_id, detector = await _profiles(server, store, bars)
    truth = await _call(
        server,
        "run_regime_attribution",
        {"run_ids": [run_id], "label_set": "ground_truth", "report_version": 3,
         "detector_report": detector["report_id"]},
    )  # fmt: skip
    for slug, data in (("gt", truth), ("det", detector)):
        await _call(server, "export_results", {"slug": slug, "regime_report": data["report_id"]})
    folder = tmp_path / "vault" / "Lab" / "results"
    gt, det = ((folder / f"{s}.regime.md").read_text() for s in ("gt", "det"))
    assert "Verdicts (raw / Holm" in gt and "Leads (exploratory, never counted)" in gt
    assert "Ground truth vs detectors" in gt and "Trades reconcile" in gt
    assert "Stop rule, Holm" in gt
    assert "Panel (one row per trend definition)" in det and "Panel" not in gt


async def test_a_detector_report_on_another_reference_can_be_compared(server, store, bars):
    """A non-default reference is recorded as an override but is no robustness check: the
    comparison checks the reference matches instead (QQQ / IWM baselines, tasks.md 4.5)."""
    await _call(server, "build_regime_calendar", {"benchmark_symbol": "QQQ"})
    run_id = seed_run(store, _run_days(bars["frame"], 300), symbol="QQQ")
    args = {"run_ids": [run_id], "report_version": 3, "benchmark_symbol": "QQQ"}
    detector = await _call(server, "run_regime_attribution", args)
    assert detector["overrides"] == {"benchmark_symbol": "QQQ"}
    truth = await _call(
        server,
        "run_regime_attribution",
        {**args, "label_set": "ground_truth", "detector_report": detector["report_id"]},
    )
    assert truth["ok"] is True, truth
    assert "comparison" in truth["runs"][0]


# -- report_version 4: several runs (phase 5, design.md 6) --------------------------------


async def test_version_4_adds_the_combination_and_version_3_does_not(server, store, bars):
    await _call(server, "build_regime_calendar")
    days = _run_days(bars["frame"], 300)
    one, two = seed_run(store, days), seed_run(store, days[50:])
    args = {"run_ids": [one, two], "min_days": 20, "min_trades": 0}
    v3 = await _call(server, "run_regime_attribution", {**args, "report_version": 3})
    v4 = await _call(server, "run_regime_attribution", {**args, "report_version": 4})
    assert v4["ok"] is True and v4["report_version"] == 4
    assert v4["overrides"] == v3["overrides"]  # the version is no override
    assert "multi_run" not in v3 and "combination" not in v3["definitions"]
    assert v4["correlation"] == v3["correlation"]
    assert [r["verdicts"] for r in v4["runs"]] == [r["verdicts"] for r in v3["runs"]]
    block = v4["multi_run"]
    assert block["shared_days"] == len(days) - 50
    assert "full shared window" in v4["definitions"]["combination"]
    assert set(block["combination"]["weights"]) == {one, two}
    assert list(block["combination"]["families"]) == list(v4["runs"][0]["families"])
    assert set(block["verdicts"]) == {"raw", "holm"}


async def test_a_single_run_version_4_report_is_version_3_with_its_marker(server, store, bars):
    await _call(server, "build_regime_calendar")
    run_id = seed_run(store, _run_days(bars["frame"], 300))
    data = await _call(server, "run_regime_attribution", {"run_ids": [run_id], "report_version": 4})
    assert data["ok"] is True and data["report_version"] == 4
    assert "multi_run" not in data and "correlation" not in data
    assert "verdicts" in data["runs"][0] and "combination" not in data["definitions"]


async def test_a_version_4_ground_truth_reads_a_version_4_detector_report(server, store, bars):
    run_id, detector = await _profiles(server, store, bars, report_version=4)
    truth = await _call(
        server,
        "run_regime_attribution",
        {"run_ids": [run_id], "label_set": "ground_truth", "report_version": 4,
         "detector_report": detector["report_id"]},
    )  # fmt: skip
    assert truth["ok"] is True and truth["comparison"]["detector_report"] == detector["report_id"]
    assert "comparison" in truth["runs"][0]
