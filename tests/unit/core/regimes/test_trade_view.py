"""Trade view, alignment and cross-run correlation by regime bucket (design.md 5.7, 6).

Descriptive tables only: no verdict rule reads them in phase 2. Closed trades are bucketed by
the label in force on their entry day; open trades are counted apart.
"""

from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from src.core.regimes.attribution import TradeRecord
from src.core.regimes.trade_view import (
    alignment,
    correlation,
    direction_test,
    expectancy_interval,
    trade_reconciliation,
    trade_view,
)
from src.core.robustness.bootstrap import statistic_interval

pytestmark = pytest.mark.unit


def _trade(pnl: float, side: str = "BUY", closed: bool = True) -> TradeRecord:
    at = datetime(2020, 1, 2, 5, tzinfo=timezone.utc)
    return TradeRecord(at, at if closed else None, side, pnl)


def test_closed_trades_by_entry_bucket_reconcile_and_open_ones_are_apart():
    trades = [_trade(10), _trade(-5), _trade(20), _trade(-1), _trade(0, closed=False), _trade(3)]
    buckets = ["up", "up", "down", None, "up", "down"]
    view = trade_view(trades, buckets, ("up", "down"))
    up, down = view["rows"]
    assert (up["bucket"], up["trades"], down["trades"]) == ("up", 2, 2)
    assert view["unlabelled"]["trades"] == 1
    assert view["open_trades"] == 1
    assert view["closed_trades"] == 5 == up["trades"] + down["trades"] + 1
    assert up["win_rate"] == 0.5
    assert (up["avg_win"], up["avg_loss"], up["expectancy"]) == (10.0, -5.0, 2.5)
    assert up["profit_factor"] == 2.0
    assert down["profit_factor"] is None  # nothing lost


def test_alignment_tags_with_and_counter_trend_and_keeps_unclassified_apart():
    trades = [
        _trade(10, "BUY"),  # BUY under up: with
        _trade(-4, "SELL"),  # SELL under up: counter
        _trade(6, "SELL"),  # SELL under down: with
        _trade(-2, "BUY"),  # BUY under down: counter
        _trade(1, "BUY"),  # no label: unclassified
        _trade(0, "BUY", closed=False),  # open: not in any row
    ]
    rows = alignment(trades, ["up", "up", "down", "down", None, "up"])
    by_name = {r["group"]: r for r in rows}
    assert by_name["with_trend"]["trades"] == 2 and by_name["with_trend"]["expectancy"] == 8.0
    assert by_name["counter_trend"]["trades"] == 2
    assert by_name["counter_trend"]["expectancy"] == -3.0
    assert by_name["unclassified"]["trades"] == 1


def _series(values, days):
    return pd.Series(values, index=days, dtype=float)


def test_correlation_overall_and_per_bucket_on_shared_days():
    days = list(pd.bdate_range("2020-01-02", periods=200).date)
    rng = np.random.default_rng(0)
    a = rng.normal(0, 0.01, 200)
    b = np.where(np.arange(200) < 100, a, -a) + rng.normal(0, 0.001, 200)
    buckets = {d: ("up" if i < 100 else "down") for i, d in enumerate(days)}
    out = correlation(
        {"a": _series(a, days), "b": _series(b[:150], days[:150])}, buckets, ("up", "down"), 30
    )
    assert out["shared_days"] == 150
    assert out["overall"]["a"]["b"] == out["overall"]["b"]["a"]
    up, down = out["buckets"]
    assert up["bucket"] == "up" and up["days"] == 100 and up["matrix"]["a"]["b"] > 0.95
    assert down["days"] == 50 and down["matrix"]["a"]["b"] < -0.95
    thin = correlation(
        {"a": _series(a, days), "b": _series(b[:150], days[:150])}, buckets, ("up", "down"), 60
    )
    assert thin["buckets"][1]["matrix"] is None and thin["buckets"][1]["insufficient"] is True


def test_correlation_of_a_flat_run_is_null():
    days = [date(2020, 1, d) for d in range(2, 30)]
    flat = _series(np.zeros(len(days)), days)
    moving = _series(np.linspace(-0.01, 0.01, len(days)), days)
    out = correlation({"flat": flat, "moving": moving}, {d: "up" for d in days}, ("up",), 5)
    assert out["overall"]["flat"]["moving"] is None


# --- phase 4 (tasks.md 4.1): intervals, reconciliation, the direction test ---------------


def _interval_extra(pnls):
    return {"expectancy_ci_low": float(pnls.min()) if len(pnls) else None}


def test_an_extra_adds_keys_to_every_trade_view_row_and_alignment_group():
    trades = [_trade(10), _trade(-5), _trade(20, "SELL"), _trade(-1)]
    view = trade_view(trades, ["up", "up", "down", None], ("up", "down"), extra=_interval_extra)
    assert [r["expectancy_ci_low"] for r in view["rows"]] == [-5.0, 20.0]
    assert view["unlabelled"]["expectancy_ci_low"] == -1.0
    rows = alignment(trades, ["up", "up", "down", None], extra=_interval_extra)
    assert {r["group"]: r["expectancy_ci_low"] for r in rows} == {
        "with_trend": -5.0, "counter_trend": None, "unclassified": -1.0,  # SELL/down: with
    }  # fmt: skip
    # without an extra, the phase 2 rows are unchanged
    assert "expectancy_ci_low" not in trade_view(trades, ["up"] * 4, ("up",))["rows"][0]


def test_expectancy_interval_is_the_seeded_iid_bootstrap_at_90pct():
    pnls = np.random.default_rng(1).normal(5.0, 10.0, 80)
    one = expectancy_interval(pnls, samples=500, seed=0, min_trades=20)
    assert one == expectancy_interval(pnls, samples=500, seed=0, min_trades=20)
    assert one["expectancy_ci_low"] < pnls.mean() < one["expectancy_ci_high"]
    assert one["insufficient"] is False
    wide = statistic_interval(pnls, np.mean, iterations=500, seed=0, confidence=0.95)
    assert wide["low"] < one["expectancy_ci_low"]  # 95% is wider than 90%
    thin = expectancy_interval(pnls[:5], samples=500, seed=0, min_trades=20)
    assert thin["insufficient"] is True
    assert expectancy_interval(np.array([]), samples=500, seed=0, min_trades=20) == {
        "expectancy_ci_low": None, "expectancy_ci_high": None, "insufficient": True,
    }  # fmt: skip


def test_trade_reconciliation_sums_closed_rows_with_unlabelled_to_total_trades():
    trades = [_trade(10), _trade(-5), _trade(20), _trade(-1), _trade(0, closed=False)]
    view = trade_view(trades, ["up", "down", "down", None, "up"], ("up", "down"))
    ok = trade_reconciliation(view, total_trades=4, trade_rows=5)
    assert ok == {
        "closed_sum": 4, "total_trades": 4, "open_trades": 1, "trade_rows": 5, "reconciles": True,
    }  # fmt: skip
    assert trade_reconciliation(view, total_trades=5, trade_rows=5)["reconciles"] is False
    assert trade_reconciliation(view, total_trades=4, trade_rows=6)["reconciles"] is False


def test_direction_test_compares_with_and_counter_trend_expectancy_only():
    rng = np.random.default_rng(2)
    trades = [_trade(float(v), "BUY") for v in rng.normal(8, 4, 30)]
    trades += [_trade(float(v), "BUY") for v in rng.normal(-4, 4, 30)]
    trades += [_trade(-500.0, "BUY") for _ in range(5)]  # unclassified: never read
    trades.append(_trade(0.0, "BUY", closed=False))
    directions = ["up"] * 30 + ["down"] * 30 + [None] * 5 + ["up"]
    out = direction_test(trades, directions, samples=500, seed=0)
    assert (out["with_trend"], out["counter_trend"]) == (30, 30)
    assert out["point"] == pytest.approx(
        np.mean([t.pnl for t in trades[:30]]) - np.mean([t.pnl for t in trades[30:60]]), abs=0.005
    )
    assert out["low"] > 0 and out["p_value"] < 0.01
    assert out == direction_test(trades, directions, samples=500, seed=0)
    none = direction_test(trades[:30], directions[:30], samples=500, seed=0)
    assert none["p_value"] is None and none["counter_trend"] == 0


def test_without_a_stored_trade_count_the_reconciliation_is_unknown():
    view = trade_view([_trade(1.0), _trade(2.0, closed=False)], ["up", "up"], ("up",))
    check = trade_reconciliation(view, total_trades=None, trade_rows=2)
    assert check["reconciles"] is None and check["closed_sum"] == 1


def test_the_expectancy_interval_is_batched_and_unchanged_by_it(monkeypatch):
    """Resamples are drawn in batches (bounded memory); the interval is the unbatched one."""
    from scipy import stats

    from src.core.robustness import bootstrap as robust

    seen = []
    real = stats.bootstrap

    def spy(*args, **kwargs):
        seen.append(kwargs.get("batch"))
        return real(*args, **kwargs)

    pnls = np.random.default_rng(3).normal(5.0, 10.0, 60)
    unbatched = robust._interval(pnls, np.mean, iterations=400, seed=0, confidence=0.9)
    monkeypatch.setattr(robust.stats, "bootstrap", spy)
    batched = statistic_interval(pnls, np.mean, iterations=400, seed=0, confidence=0.9)
    assert seen and seen[0] == robust.INTERVAL_BATCH
    assert batched == unbatched


def test_a_run_with_an_undefined_return_correlates_with_nothing():
    """As the phase 2 matrix did: a NaN return is not dropped pairwise (D30)."""
    days = [date(2020, 1, d) for d in range(2, 30)]
    rng = np.random.default_rng(3)
    broken = rng.normal(0, 0.01, len(days))
    broken[5] = np.nan
    infinite = broken.copy()
    infinite[5] = np.inf
    for values in (broken, infinite):
        assert correlation(
            {"broken": _series(values, days), "m": _series(np.linspace(-1, 1, len(days)), days)},
            {d: "up" for d in days}, ("up",), 5,
        )["overall"]["broken"]["m"] is None  # fmt: skip
    out = correlation(
        {"broken": _series(broken, days), "moving": _series(rng.normal(0, 0.01, len(days)), days)},
        {d: "up" for d in days}, ("up",), 5,
    )  # fmt: skip
    assert out["overall"]["broken"]["moving"] is None and out["overall"]["moving"]["moving"] == 1.0
