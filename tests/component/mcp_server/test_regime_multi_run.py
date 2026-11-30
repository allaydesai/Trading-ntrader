"""Several runs in one regime report: the payload shape (tasks.md 5.3; design.md 6).

The glue between the per-run profiles and the stored payload, fed in-memory frames, trades
and a detector calendar: correlation for every version, and for ``report_version=4`` the
equal-risk combination profiled as a column, ``uncovered_regime`` and the full-window
weights note. No database: the stored row is the integration tier's.
"""

import json
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from src.core.regimes.attribution import Calendar, TradeRecord, daily_frame, profile
from src.mcp_server.analysis.regime_export import render_markdown
from src.mcp_server.analysis.regime_multi_run import DEFINITIONS, multi_run_payload
from src.mcp_server.jsonable import to_jsonable

pytestmark = pytest.mark.component

INITIAL = 100_000.0
CROSS = ["up/high", "up/low", "down/high", "down/low"]


def _at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 21, tzinfo=timezone.utc)


def _setup(n: int = 400, flat: bool = False):
    sessions = list(pd.bdate_range("2020-01-02", periods=n + 20).date)
    days = sessions[20:]
    labels = [
        {"sma200": "up" if i < n // 2 else "down", "volatility": "high" if i % 4 < 2 else "low"}
        for i in range(len(sessions))
    ]
    calendar = Calendar("detector", sessions, labels, sessions[-1], ("sma200", "volatility"))
    rng = np.random.default_rng(11)
    returns = {
        "run-a": rng.normal(0.0004, 0.01, n),
        "run-b": np.zeros(n) if flat else rng.normal(0.0001, 0.02, n),
    }
    index = pd.DatetimeIndex([pd.Timestamp(d, tz="UTC") for d in days])
    frames = {
        k: daily_frame(pd.Series(INITIAL * np.cumprod(1 + r), index=index), INITIAL)
        for k, r in returns.items()
    }
    trades = {
        k: [
            TradeRecord(_at(days[i]), _at(days[i + 2]), "BUY", float(i % 7 - 3))
            for i in range(0, n - 3, 5)
        ]
        for k in frames
    }
    closes = pd.Series(100 * np.cumprod(1 + rng.normal(0, 0.01, len(sessions))), index=sessions)
    return frames, trades, calendar, closes


def _runs(frames, trades, calendar, closes):
    out = []
    for run_id, frame in frames.items():
        result = profile(
            frame, calendar, trades[run_id], closes, lag=1, samples=100, report_version=4,
            total_trades=len(trades[run_id]), min_days=30, min_trades=5,
        )  # fmt: skip
        out.append({"run_id": run_id, "families": result["families"], **result})
    return out


def _params(version: int) -> dict:
    return {
        "lag_days": 1, "min_days": 30, "min_trades": 5, "bootstrap_samples": 100, "seed": 0,
        "report_version": version,
    }  # fmt: skip


def test_version_4_payload_has_correlation_per_bucket_and_the_combination_column():
    frames, trades, calendar, closes = _setup()
    out = multi_run_payload(frames, _runs(frames, trades, calendar, closes), trades,
                            calendar, _params(4))  # fmt: skip
    correlation = out["correlation"]["sma200/volatility"]
    assert set(correlation) == {"shared_days", "overall", "buckets"}
    assert set(correlation["overall"]) == {"run-a", "run-b"}
    assert [b["bucket"] for b in correlation["buckets"]] == CROSS
    assert all(b["matrix"] is not None for b in correlation["buckets"])

    block = out["multi_run"]
    assert set(block) == {
        "shared_days", "start", "end", "weights_note", "insufficient", "combination",
        "verdicts", "loss_buckets", "quiet_runs", "quiet_note",
    }  # fmt: skip
    assert block["quiet_runs"] == []
    assert block["insufficient"] is False and block["shared_days"] == 400
    combination = block["combination"]
    assert set(combination) == {"weights", "metrics", "contribution", "families"}
    assert sum(combination["weights"].values()) == pytest.approx(1.0)
    assert combination["weights"]["run-a"] > combination["weights"]["run-b"]  # less volatile
    family = combination["families"]["sma200/volatility"]
    assert [r["bucket"] for r in family["rows"]] == CROSS
    for row in family["rows"]:
        assert {"days", "mean_daily_return", "ci_low", "ci_high", "p_value", "insufficient",
                "trades_entered", "sharpe"} <= set(row)  # fmt: skip
        assert "pnl" not in row and "drift_return" not in row
    assert set(block["verdicts"]) == {"raw", "holm"}
    json.dumps(to_jsonable(out), allow_nan=False)  # storable as the report's JSON


def test_the_definitions_state_that_the_weights_use_the_full_window():
    text = DEFINITIONS["combination"]
    assert "full shared window" in text and "hindsight" in text
    assert "uncovered_regime" in DEFINITIONS


def test_a_zero_volatility_run_leaves_a_null_combination_naming_it():
    frames, trades, calendar, closes = _setup(flat=True)
    out = multi_run_payload(frames, _runs(frames, trades, calendar, closes), trades,
                            calendar, _params(4))  # fmt: skip
    block = out["multi_run"]
    assert block["combination"] is None and block["insufficient"] is True
    assert block["reason"] == "zero_volatility" and block["zero_volatility_runs"] == ["run-b"]
    assert out["correlation"]["sma200/volatility"]["overall"]["run-a"]["run-b"] is None


@pytest.mark.parametrize("version", [1, 2, 3])
def test_earlier_versions_get_the_correlation_only(version):
    frames, trades, calendar, closes = _setup()
    out = multi_run_payload(frames, [], trades, calendar, _params(version))
    assert set(out) == {"correlation"}


def test_the_vault_note_renders_the_several_runs_section():
    frames, trades, calendar, closes = _setup()
    runs = _runs(frames, trades, calendar, closes)
    report = {
        "report_id": "r", "hindsight": False, "label_set": "detector", "lag_days": 1,
        "reference": "SPY", "catalog": "c", "calendar": [], "labels_hash": "h",
        "overrides": {}, "runs": [],
        **to_jsonable(multi_run_payload(frames, runs, trades, calendar, _params(4))),
    }  # fmt: skip
    note = render_markdown(report)
    assert "## Several runs (phase 5)" in note and "full shared window" in note
    assert "#### Correlation: sma200/volatility" in note and "run-a × run-b" in note
    assert "#### Combination: sma200/volatility" in note and "Combination weights:" in note
    assert "- uncovered_regime, raw:" in note and "- uncovered_regime, holm:" in note
    # PR #94 decision: the combination's reliable_loss gets no Holm correction, and says so
    assert "its reliable_loss is raw, uncorrected" in note
    flat = _setup(flat=True)
    report |= to_jsonable(multi_run_payload(flat[0], runs, flat[1], flat[2], _params(4)))
    assert "Combination: **null** (zero_volatility; runs: run-b)" in render_markdown(report)
