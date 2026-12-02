"""The filter test on stored runs and the stored detector calendars (tasks.md 6.4).

Phase 4 found no bucket that qualifies for the filter test (tasks.md 4.5), so the test is run
for validation only, on the nearest candidate: Bollinger Reversal SPY 2001-2025
(``614f5d10``), the ``sma200`` direction gate (raw ``direction_gate_candidate`` in detector
report ``71f4e286``, 2 of 4 definitions, not under Holm): its ``counter_trend`` days. The same
gate is repeated on a second instrument, Bollinger QQQ 2001-2025 (``0fb0d72f``) against
QQQ's own calendar (spec step 6). Both are labelled "no qualifying bucket, run for
validation only"; nothing here claims an edge.

Reads the runs and calendars from the real database; reports go to a throwaway schema that
holds only ``regime_reports`` (first on ``search_path``, so nothing is written to
``public``). Skips where a run or calendar is absent (CI builds neither).
"""

from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from src.config import get_settings
from src.core.regimes.definition import build_definition, definition_hash
from src.core.regimes.filter_test import LIMITS
from src.db.base import Base
from src.db.models.regime import RegimeReport
from src.db.repositories.regime_repository_sync import SyncRegimeRepository
from src.mcp_server.analysis import regime_export, regime_filter
from src.mcp_server.errors import ToolFailure
from tests.integration.mcp_server.conftest import requires_postgres

pytestmark = [pytest.mark.integration, requires_postgres]

SPY_2001 = "614f5d10-d2d8-4f0b-9261-bef9de950686"
QQQ_2001 = "0fb0d72f-0ecf-4e20-bf40-b9877909f0f1"
CASES = [(SPY_2001, "SPY"), (QQQ_2001, "QQQ")]


def _present() -> bool:
    try:
        with create_engine(get_settings().database_url).connect() as conn:
            runs = conn.execute(
                text("SELECT count(*) FROM backtest_runs WHERE run_id = ANY(CAST(:r AS uuid[]))"),
                {"r": [SPY_2001, QQQ_2001]},
            ).scalar()
            calendars = conn.execute(
                text(
                    "SELECT count(DISTINCT reference) FROM regime_calendar_versions WHERE "
                    "reference IN ('SPY', "
                    "'QQQ') AND catalog = 'firstrate-etf' AND label_set = 'detector' "
                    "AND definition_hash = :h"
                ),
                {"h": definition_hash(build_definition("detector"))},
            ).scalar()
    except Exception:
        return False
    return runs == 2 and calendars == 2


requires_stored_runs = pytest.mark.skipif(
    not _present(), reason="needs stored runs 614f5d10, 0fb0d72f and the SPY / QQQ calendars"
)


@pytest.fixture
def reports_schema(request, monkeypatch):
    worker = getattr(request.config, "workerinput", {}).get("workerid", "master")
    schema = f"test_regime_filter_{worker}".replace("-", "_")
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

    monkeypatch.setattr(regime_filter, "get_sync_session", session)
    monkeypatch.setattr(regime_export, "get_sync_session", session)

    def no_ground_truth(*args, **kwargs):
        raise AssertionError("the filter test read ground-truth labels")

    monkeypatch.setattr(SyncRegimeRepository, "ground_truth_labels", no_ground_truth)
    yield session
    engine.dispose()
    with create_engine(url).begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


def _filter(run_id: str, reference: str) -> dict:
    """The gate as filed, or the filed refusal's stored result."""
    try:
        return regime_filter.run_regime_filter_test(
            run_id, "sma200/volatility", "counter_trend", benchmark_symbol=reference,
            validation_only=True,
        )  # fmt: skip
    except ToolFailure as refused:
        assert refused.code == "bucket_not_confirmed", refused.message
        assert refused.details is not None
        return {"refused": refused.code, "report_id": refused.details["report_id"]}


@requires_stored_runs
@pytest.mark.parametrize(("run_id", "reference"), CASES)
def test_the_direction_gate_is_filed_for_validation_only(reports_schema, run_id, reference):
    data = _filter(run_id, reference)
    with reports_schema() as s:
        row = s.query(RegimeReport).filter(RegimeReport.report_id == data["report_id"]).one()
        result, kind, hindsight = row.result, row.kind, row.hindsight
    assert kind == "filter_test" and hindsight is False
    assert result["label_set"] == "detector" and result["reference"] == reference
    assert result["label"] == "no qualifying bucket, run for validation only"
    assert result["validation_only"] is True and result["limits"] == LIMITS
    split = result["split"]
    assert split["first"]["days"] + split["second"]["days"] == split["labelled_days"]
    assert split["first"]["end"] < split["second"]["start"]
    # The 6.4 reading (filed as f8755b74 / a2110937): on both instruments the counter-trend
    # days' first-half interval straddles zero, so the gate is refused and no baseline drawn.
    assert data["refused"] == "bucket_not_confirmed" == result["status"]
    confirmation = result["confirmation"]
    assert (
        confirmation["insufficient"] is False
        and confirmation["reason"] == "interval_not_below_zero"
    )
    assert confirmation["ci_low"] < 0 < confirmation["ci_high"]
    assert result["baseline"] is None and result["second_half"] is None
    assert result["spells"]["run_length"] >= 1


@requires_stored_runs
def test_the_filed_reading_reproduces(reports_schema):
    first, again = _filter(SPY_2001, "SPY"), _filter(SPY_2001, "SPY")
    assert first["report_id"] != again["report_id"]
    with reports_schema() as s:
        rows = {
            str(r.report_id): r.result
            for r in s.query(RegimeReport).filter(RegimeReport.kind == "filter_test")
        }
    assert rows[first["report_id"]] == rows[again["report_id"]]


@requires_stored_runs
def test_ground_truth_is_refused_on_a_real_run(reports_schema):
    with pytest.raises(ToolFailure) as refused:
        regime_filter.run_regime_filter_test(
            SPY_2001, "sma200/volatility", "counter_trend", label_set="ground_truth"
        )
    assert refused.value.code == "ground_truth_refused"
    with reports_schema() as s:
        assert s.query(RegimeReport).count() == 0
