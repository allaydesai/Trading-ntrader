"""Profile a stored SPY run against the stored SPY calendar (tasks.md 2.11, exit check).

Reads run ``c4c9c098`` (Bollinger Reversal, SPY daily, 2015-2025) and the stored SPY
calendar from the real database; reports are written to a throwaway schema that holds
only ``regime_reports`` (first on ``search_path``, so nothing is written to ``public``).
Skips where that run or calendar is absent (CI builds neither).
"""

from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from src.config import get_settings
from src.core.regimes.definition import build_definition, definition_hash
from src.db.base import Base
from src.db.models.regime import RegimeReport
from src.mcp_server.analysis import regime_export, regime_reports
from tests.integration.mcp_server.conftest import requires_postgres

pytestmark = [pytest.mark.integration, requires_postgres]

RUN = "c4c9c098-1062-47cc-a1f5-6d969264a31e"
LAST_EQUITY = 9_354_378.78
INITIAL = 10_000_000.00


def _present() -> bool:
    try:
        with create_engine(get_settings().database_url).connect() as conn:
            run = conn.execute(
                text("SELECT 1 FROM backtest_runs WHERE run_id = CAST(:r AS uuid)"), {"r": RUN}
            ).first()
            calendar = conn.execute(  # the default definition's detector version
                text(
                    "SELECT 1 FROM regime_calendar_versions WHERE reference = 'SPY' "
                    "AND catalog = 'firstrate-etf' AND label_set = 'detector' "
                    "AND definition_hash = :h"
                ),
                {"h": definition_hash(build_definition("detector"))},
            ).first()
    except Exception:
        return False
    return run is not None and calendar is not None


requires_stored_spy = pytest.mark.skipif(
    not _present(), reason=f"needs stored run {RUN[:8]} and the SPY calendar"
)


@pytest.fixture
def reports_schema(request, monkeypatch):
    worker = getattr(request.config, "workerinput", {}).get("workerid", "master")
    schema = f"test_regime_real_{worker}".replace("-", "_")
    url = get_settings().database_url
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema},public"})
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        Base.metadata.create_all(conn, tables=[RegimeReport.__table__], checkfirst=False)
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

    monkeypatch.setattr(regime_reports, "get_sync_session", session)
    monkeypatch.setattr(regime_export, "get_sync_session", session)
    yield session
    engine.dispose()
    with create_engine(url).begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


@requires_stored_spy
@pytest.mark.parametrize("label_set", ["detector", "ground_truth"])
def test_bucket_pnl_reconciles_to_the_cent(reports_schema, label_set):
    data = regime_reports.run_regime_attribution([RUN], label_set=label_set, bootstrap_samples=200)
    (run,) = data["runs"]
    assert run["notes"] and "open" in run["notes"][0]
    for name, family in run["families"].items():
        rows = family["rows"] + [family["unlabelled"]]
        assert round(sum(r["pnl"] for r in rows), 2) == pytest.approx(
            LAST_EQUITY - INITIAL, abs=0.011
        ), name
        assert family["reconciliation"]["reconciles"] is True
        view = family["trades"]
        assert sum(r["trades"] for r in view["rows"]) + view["unlabelled"]["trades"] == 117
        assert view["open_trades"] == 1


@requires_stored_spy
@pytest.mark.parametrize("label_set", ["detector", "ground_truth"])
def test_version_3_trade_counts_reconcile_to_total_trades(reports_schema, label_set):
    """Spec scenario (tasks.md 4.1, 4.5): 117 bucketed closed trades and 1 open."""
    data = regime_reports.run_regime_attribution(
        [RUN], label_set=label_set, bootstrap_samples=200, report_version=3
    )
    (run,) = data["runs"]
    assert run["total_trades"] == 117
    for name, family in run["families"].items():
        assert family["trades"]["reconciliation"] == {
            "closed_sum": 117, "total_trades": 117, "open_trades": 1, "trade_rows": 118,
            "reconciles": True,
        }, name  # fmt: skip
    assert run["verdicts"]["drift_comparator"]["mean_position_weight"] is not None
    assert ("panel" in run) == (label_set == "detector")


@requires_stored_spy
def test_lag_zero_and_lag_one_differ_on_the_stored_run(reports_schema):
    lag0 = regime_reports.run_regime_attribution([RUN], lag_days=0, bootstrap_samples=200)
    lag1 = regime_reports.run_regime_attribution([RUN], bootstrap_samples=200)
    assert (lag0["lag_days"], lag1["lag_days"]) == (0, 1)
    name = next(iter(lag1["runs"][0]["families"]))  # sma200 x volatility from detector v2
    rows0 = lag0["runs"][0]["families"][name]["rows"]
    rows1 = lag1["runs"][0]["families"][name]["rows"]
    assert rows0 != rows1  # the day counts can match: each flip moves one day each way
    assert [r["pnl"] for r in rows0] != [r["pnl"] for r in rows1]


@requires_stored_spy
def test_the_stored_report_round_trips(reports_schema):
    data = regime_reports.run_regime_attribution([RUN], label_set="ground_truth",
                                                 bootstrap_samples=200)  # fmt: skip
    stored = regime_export._stored(data["report_id"])
    for key in ("hindsight", "stamp", "labels_hash", "calendar", "params", "runs"):
        assert stored[key] == data[key], key
    assert stored["calendar_version_ids"] == [
        {
            "version_id": data["calendar"][0]["version_id"],
            "build_no": data["calendar"][0]["build_no"],
        }
    ]


#: Buy-and-hold SPY 2001-2025 (tasks.md 3.7), run through the MCP worker at ``34798e4``.
BUY_AND_HOLD = "b1937b7c-2a6f-48d3-85b9-1995975dc976"
CROSSED = ("sma200/volatility", "sma50/volatility", "channel100/volatility", "swing5/volatility")


def _buy_and_hold_present() -> bool:
    try:
        with create_engine(get_settings().database_url).connect() as conn:
            return (
                conn.execute(
                    text("SELECT 1 FROM backtest_runs WHERE run_id = CAST(:r AS uuid)"),
                    {"r": BUY_AND_HOLD},
                ).first()
                is not None
            )
    except Exception:
        return False


@requires_stored_spy
@pytest.mark.skipif(not _buy_and_hold_present(), reason="needs the buy-and-hold SPY run")
def test_known_case_buy_and_hold_spy_is_more_volatile_in_every_high_bucket(reports_schema):
    """Spec "known case" (tasks.md 3.7): under every detector, the lag-1 High bucket is more
    volatile than the Low bucket of the same trend direction. Misaligned dates would blur
    the volatility split; an unshifted check would pass trivially."""
    data = regime_reports.run_regime_attribution([BUY_AND_HOLD], bootstrap_samples=200)
    assert data["lag_days"] == 1
    (run,) = data["runs"]
    assert tuple(run["families"]) == CROSSED
    for name, family in run["families"].items():
        vol = {r["bucket"]: r["ann_volatility"] for r in family["rows"]}
        assert vol["up/high"] > vol["up/low"], (name, vol)
        assert vol["down/high"] > vol["down/low"], (name, vol)
        assert family["reconciliation"]["reconciles"] is True


#: SMA crossover short-only SPY 2015-2025, the trend baseline beside ``RUN`` (tasks.md 5.4).
TREND = "8a12e455-0641-40e4-b11c-7df30a3aa59d"


def _trend_present() -> bool:
    try:
        with create_engine(get_settings().database_url).connect() as conn:
            found = conn.execute(
                text("SELECT 1 FROM backtest_runs WHERE run_id = CAST(:r AS uuid)"), {"r": TREND}
            ).first()
    except Exception:
        return False
    return found is not None


@requires_stored_spy
@pytest.mark.skipif(not _trend_present(), reason=f"needs stored run {TREND[:8]}")
def test_both_baselines_profiled_together(reports_schema):
    """Spec scenario "two baselines" (tasks.md 5.4): a full-period correlation matrix, one
    matrix per bucket and a profile column for the equal-risk combination."""
    data = regime_reports.run_regime_attribution(
        [TREND, RUN], bootstrap_samples=200, report_version=4
    )
    assert data["report_version"] == 4 and len(data["runs"]) == 2
    block = data["multi_run"]
    assert block["insufficient"] is False and block["shared_days"] > 2_000
    weights = block["combination"]["weights"]
    assert set(weights) == {TREND, RUN} and sum(weights.values()) == pytest.approx(1.0)
    for name, family in block["combination"]["families"].items():
        correlation = data["correlation"][name]
        assert correlation["overall"][TREND][RUN] is not None
        assert [b["bucket"] for b in correlation["buckets"]] == [
            r["bucket"] for r in family["rows"]
        ]
        sufficient = [b for b in correlation["buckets"] if not b["insufficient"]]
        assert sufficient and all(b["matrix"][TREND][RUN] is not None for b in sufficient)
        assert family["total"]["days"] == block["shared_days"]
    assert "full shared window" in data["definitions"]["combination"]
