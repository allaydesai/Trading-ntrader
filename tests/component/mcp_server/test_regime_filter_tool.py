"""run_regime_filter_test through an in-memory MCP client, on test doubles (tasks.md 6.3).

The session, repositories, run loader and trade loader are fakes, so no database is needed.
Ground-truth labels are refused before anything is read (hard rule); the glue reads detector
versions only (the fake repository fails the test if its ground-truth reader is called);
the result is stored as ``kind = filter_test`` with design.md section 7's limits text; a
pass is ``candidate`` until another instrument or period's pass is on record (``rule``).
"""

from contextlib import nullcontext
from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import numpy as np
import pandas as pd
import pytest
from mcp import Client

from src.core.regimes.attribution import Calendar, TradeRecord, family_labels
from src.core.regimes.definition import build_definition, definition_hash
from src.core.regimes.filter_test import LIMITS
from src.mcp_server.analysis import regime_filter
from src.mcp_server.analysis.regime_filter import VALIDATION_LABEL, render_filter_markdown
from src.mcp_server.context import ServerContext
from src.mcp_server.server import build_server
from src.mcp_server.settings import McpSettings

pytestmark = pytest.mark.component

#: The settings every call here passes, recorded as overrides (cheaper than the defaults).
SETTINGS = {"min_days": 20, "min_trades": 5, "bootstrap_samples": 200}
RUN = "11111111-2222-3333-4444-555555555555"
INITIAL = 100_000.0
SESSIONS = list(pd.bdate_range("2018-01-02", periods=640).date)
LABELS = [
    {"sma200": "down" if i % 10 < 4 else "up", "volatility": "high" if i % 20 < 10 else "low"}
    for i in range(len(SESSIONS))
]
DETECTOR = definition_hash(build_definition("detector"))
VERSION = SimpleNamespace(
    id=12, version=2, build_no=1, label_set="detector", reference="SPY", catalog="firstrate-etf",
    input_revision=1, definition_hash=DETECTOR, frozen_stats=None,
    definition={"sma200": {"window": 200}, "volatility": {"window": 20}},
)  # fmt: skip


def _at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 21, tzinfo=timezone.utc)


def _run(symbol: str = "SPY", bucket_return: float = -0.004):
    """A run whose lag-1 ``down/high`` days lose ``bucket_return`` a day."""
    days = SESSIONS[20:620]
    calendar = Calendar("detector", SESSIONS, LABELS, SESSIONS[-1], ("sma200", "volatility"))
    buckets = family_labels(days, calendar, "sma200/volatility", lag=1)
    rng = np.random.default_rng(5)
    returns = np.where(np.array(buckets) == "down/high", bucket_return, 0.0008)
    returns = returns + rng.normal(0, 0.002, len(days))
    index = pd.DatetimeIndex([pd.Timestamp(d, tz="UTC") for d in days])
    equity = pd.Series(INITIAL * np.cumprod(1 + returns), index=index)
    run = SimpleNamespace(
        run_id=RUN, strategy_name="bollinger_reversal", instrument_symbol=symbol,
        start_date=days[0], end_date=days[-1], initial_capital=INITIAL,
    )  # fmt: skip
    trades = [
        TradeRecord(_at(days[i]), _at(days[i + 1]), "BUY" if i % 2 else "SELL", 1.0, 10.0)
        for i in range(0, len(days) - 2, 3)
    ]
    return SimpleNamespace(run_id=RUN, run=run, equity=equity), trades


class FakeRepo:
    def __init__(self, session):
        pass

    def latest_revision(self, reference, catalog, label_set, hash_, **_):
        assert label_set == "detector"  # never a ground-truth version
        return VERSION if (reference, catalog) == ("SPY", "firstrate-etf") else None

    def find_version(self, reference, catalog, label_set, number):
        assert label_set == "detector"
        return VERSION if number == 2 else None

    def build_data_end(self, version_id, build_no):
        return SESSIONS[-1]

    def detector_labels(self, version, **window):
        return [
            SimpleNamespace(session_date=d, labels=row, bar_hash="h")
            for d, row in zip(SESSIONS, LABELS)
        ]

    def ground_truth_labels(self, *args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("the filter test read ground-truth labels")


def _reports(prior=()):
    class FakeReports:
        stored: list = []

        def __init__(self, session):
            pass

        def add_report(self, row):
            FakeReports.stored.append(row)
            return row

        def filter_tests(self):
            return list(prior)

    return FakeReports


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(regime_filter, "get_sync_session", lambda: nullcontext(object()))
    monkeypatch.setattr(regime_filter, "SyncRegimeRepository", FakeRepo)
    monkeypatch.setattr(regime_filter, "git_output", lambda *a: "abc123")
    return build_server(ServerContext(settings=McpSettings(_env_file=None, jobs_dir=tmp_path)))


def _wire(monkeypatch, *, symbol="SPY", bucket_return=-0.004, prior=()):
    sleeve, trades = _run(symbol, bucket_return)
    monkeypatch.setattr(regime_filter, "load_sleeves", lambda *a, **k: [sleeve])
    monkeypatch.setattr(regime_filter, "load_trades", lambda session, s: trades)
    reports = _reports(prior)
    monkeypatch.setattr(regime_filter, "SyncRegimeReportRepository", reports)
    return reports


async def _call(server, **args):
    args = {"run_id": RUN, "family": "sma200/volatility", "bucket": "down/high",
            **SETTINGS, **args}  # fmt: skip
    async with Client(server) as client:
        result = await client.call_tool("run_regime_filter_test", args)
    assert not result.is_error, result.content
    return result.structured_content


async def test_ground_truth_is_refused_before_anything_is_read(server, monkeypatch):
    def no_session():
        raise AssertionError("read the database")

    monkeypatch.setattr(regime_filter, "get_sync_session", no_session)
    data = await _call(server, label_set="ground_truth")
    assert data["ok"] is False
    assert data["error"]["code"] == "ground_truth_refused"
    assert "detector" in data["error"]["fix"]


async def test_the_result_is_stored_as_a_filter_test_with_the_limits(server, monkeypatch):
    reports = _wire(monkeypatch)
    data = await _call(server, mode="off")
    assert data["ok"] is True, data
    [row] = reports.stored
    assert row.kind == "filter_test" and row.label_set == "detector" and row.hindsight is False
    assert row.run_ids == [RUN]
    assert row.calendar_version_ids == [{"version_id": 12, "build_no": 1}]
    assert row.result["limits"] == LIMITS == data["limits"]
    assert data["report_id"] == str(row.report_id)
    assert data["hindsight"] is False and "stamp" not in data
    assert data["kind"] == "filter_test" and data["label_set"] == "detector"
    assert data["bucket"] == {"family": "sma200/volatility", "bucket": "down/high"}
    assert data["confirmation"]["confirmed"] is True
    assert data["baseline"]["removals"] == 1000
    assert data["passed"] is True and data["status"] == "candidate"
    assert data["validation_only"] is False and "label" not in data


async def test_an_unconfirmed_bucket_is_refused_but_filed(server, monkeypatch):
    reports = _wire(monkeypatch, bucket_return=+0.003)
    data = await _call(server)
    assert data["ok"] is False
    assert data["error"]["code"] == "bucket_not_confirmed"
    [row] = reports.stored
    assert row.result["status"] == "bucket_not_confirmed" and row.result["baseline"] is None
    assert data["error"]["details"]["report_id"] == str(row.report_id)


async def test_validation_only_is_labelled_and_never_corroborates(server, monkeypatch):
    prior = [_prior(symbol="QQQ")]
    reports = _wire(monkeypatch, prior=prior)
    data = await _call(server, mode="off", validation_only=True)
    assert data["validation_only"] is True and data["label"] == VALIDATION_LABEL
    assert data["status"] == "candidate"  # a validation run is never promoted to rule
    assert reports.stored[0].result["label"] == VALIDATION_LABEL


def _prior(*, symbol: str, validation_only: bool = False, status: str = "candidate", **kw):
    result = {
        "kind": "filter_test", "status": status, "validation_only": validation_only,
        "bucket": {"family": "sma200/volatility", "bucket": "down/high"}, "mode": "off",
        "lag_days": 1, "calendar": [{"definition_hash": DETECTOR}],
        "catalog": "firstrate-etf", "overrides": dict(SETTINGS),
        "run": {"run_id": "99999999-0000-0000-0000-000000000000",
                "strategy": "bollinger_reversal", "symbol": symbol},
        "split": {"second": {"start": kw.get("start", "2019-03-01"),
                             "end": kw.get("end", "2020-05-01")}},
    }  # fmt: skip
    return SimpleNamespace(report_id=UUID("00000000-0000-0000-0000-0000000000aa"), result=result)


async def test_a_pass_on_another_instrument_makes_it_a_rule(server, monkeypatch):
    _wire(monkeypatch, prior=[_prior(symbol="QQQ")])
    data = await _call(server, mode="off")
    assert data["status"] == "rule"
    assert data["corroborated_by"] == ["00000000-0000-0000-0000-0000000000aa"]


@pytest.mark.parametrize(
    "prior",
    [
        _prior(symbol="SPY"),  # same instrument, overlapping period
        _prior(symbol="QQQ", validation_only=True),
        _prior(symbol="QQQ", status="fail"),
        _prior(symbol="QQQ", status="bucket_not_confirmed"),
    ],
)
async def test_these_prior_results_do_not_corroborate(server, monkeypatch, prior):
    _wire(monkeypatch, prior=[prior])
    data = await _call(server, mode="off")
    assert data["status"] == "candidate" and data["corroborated_by"] == []


async def test_a_pass_on_another_period_of_the_same_instrument_corroborates(server, monkeypatch):
    _wire(monkeypatch, prior=[_prior(symbol="SPY", start="2005-01-03", end="2010-12-31")])
    data = await _call(server, mode="off")
    assert data["status"] == "rule"


@pytest.mark.parametrize(
    "change",
    [
        {"overrides": {**SETTINGS, "min_trades": 0}},  # a reading with relaxed settings
        {"catalog": "other-catalog"},
    ],
)
async def test_a_pass_under_other_settings_does_not_corroborate(server, monkeypatch, change):
    prior = _prior(symbol="QQQ")
    prior.result |= change
    _wire(monkeypatch, prior=[prior])
    data = await _call(server, mode="off")
    assert data["status"] == "candidate" and data["corroborated_by"] == []


async def test_a_failed_reading_lists_no_corroboration(server, monkeypatch):
    reports = _wire(monkeypatch, bucket_return=+0.003, prior=[_prior(symbol="QQQ")])
    await _call(server, mode="off")
    assert reports.stored[0].result["corroborated_by"] == []


async def test_an_empty_second_half_is_filed_then_refused(server, monkeypatch):
    reports = _wire(monkeypatch)
    original = regime_filter.ft.filter_test

    def first_half_only(days, returns, flags, entries, **kw):
        flags = flags.copy()
        flags[len(days) // 2 :] = False  # the bucket never occurs in the second half
        return original(days, returns, flags, entries, **kw)

    monkeypatch.setattr(regime_filter.ft, "filter_test", first_half_only)
    data = await _call(server)
    assert data["ok"] is False and data["error"]["code"] == "nothing_to_filter"
    [row] = reports.stored
    assert row.result["status"] == "nothing_to_filter"
    assert data["error"]["details"]["report_id"] == str(row.report_id)


async def test_a_run_with_too_few_labelled_days_names_the_calendar(server, monkeypatch):
    sleeve, trades = _run()
    sleeve.equity = sleeve.equity.iloc[:1]
    monkeypatch.setattr(regime_filter, "load_sleeves", lambda *a, **k: [sleeve])
    monkeypatch.setattr(regime_filter, "load_trades", lambda session, s: trades)
    monkeypatch.setattr(regime_filter, "SyncRegimeReportRepository", _reports())
    data = await _call(server)
    assert data["error"]["code"] == "no_labelled_days" and "calendar" in data["error"]["fix"]


async def test_a_zero_equity_point_is_refused_not_tested(server, monkeypatch):
    """A zero equity point makes the next day's return undefined (NaN or inf)."""
    sleeve, trades = _run()
    sleeve.equity = sleeve.equity.copy()
    sleeve.equity.iloc[400] = 0.0
    monkeypatch.setattr(regime_filter, "load_sleeves", lambda *a, **k: [sleeve])
    monkeypatch.setattr(regime_filter, "load_trades", lambda session, s: trades)
    reports = _reports()
    monkeypatch.setattr(regime_filter, "SyncRegimeReportRepository", reports)
    data = await _call(server)
    assert data["ok"] is False and data["error"]["code"] == "undefined_returns"
    assert reports.stored == []


async def test_a_different_mode_does_not_corroborate(server, monkeypatch):
    _wire(monkeypatch, prior=[_prior(symbol="QQQ")])
    data = await _call(server, mode="half")
    assert data["corroborated_by"] == []


@pytest.mark.parametrize(
    ("args", "code"),
    [
        ({"family": "leg_major"}, "invalid_bucket"),
        ({"bucket": "sideways"}, "invalid_bucket"),
        ({"mode": "quarter"}, "invalid_mode"),
        ({"label_set": "hunch"}, "invalid_label_set"),
        ({"lag_days": 30}, "invalid_lag"),
        ({"bootstrap_samples": 5}, "invalid_samples"),
    ],
)
async def test_bad_arguments_are_refused_with_a_fix(server, monkeypatch, args, code):
    _wire(monkeypatch)
    data = await _call(server, **args)
    assert data["ok"] is False and data["error"]["code"] == code and data["error"]["fix"]


async def test_the_vault_note_states_the_limits_and_the_label(server, monkeypatch):
    reports = _wire(monkeypatch)
    await _call(server, mode="off", validation_only=True)
    stored = {"report_id": str(reports.stored[0].report_id), **reports.stored[0].result}
    note = render_filter_markdown(stored)
    assert note.startswith(f"> **{VALIDATION_LABEL}**")
    assert LIMITS in note
    assert "95th percentile" in note and "candidate" in note
    assert "reference: SPY (firstrate-etf)" in note and "labels_hash" in note
    assert "overrides: " in note
