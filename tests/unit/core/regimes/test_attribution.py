"""Regime profile of one run against stored calendar rows (tasks.md 2.3; design.md 5).

Pure: a synthetic equity curve, trades and calendar rows. The daily view is the reference
and must reconcile to the run's P&L exactly; labels are aligned by session date with the
lag rule of design.md section 2.
"""

import hashlib
import json
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from src.core.regimes.attribution import (
    CROSS_BUCKETS as CROSS,
)
from src.core.regimes.attribution import (
    GROUND_TRUTH_FAMILIES,
    Calendar,
    TradeRecord,
    average_position_weight,
    benchmark_returns,
    carried_sides,
    daily_frame,
    detector_families,
    equal_risk_weights,
    exposed_days,
    families_of,
    family_labels,
    labels_in_force,
    multi_run,
    position_weights,
    profile,
    run_correlations,
    shared_returns,
)

pytestmark = pytest.mark.unit

INITIAL = 1_000_000.0


def _sessions(n: int, start: str = "2020-01-02") -> list[date]:
    return list(pd.bdate_range(start, periods=n).date)


def _equity(days: list[date], values) -> pd.Series:
    index = pd.DatetimeIndex([pd.Timestamp(d, tz="UTC") for d in days])
    return pd.Series(np.asarray(values, dtype=float), index=index)


def _at(day: date, hour: int = 5) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)


def _detector(sessions: list[date], flip: int, data_end: date | None = None) -> Calendar:
    labels = [{"sma200": "up" if i < flip else "down"} for i in range(len(sessions))]
    return Calendar("detector", sessions, labels, data_end or sessions[-1])


def _closes(sessions: list[date], seed: int = 1) -> pd.Series:
    rng = np.random.default_rng(seed)
    return pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(sessions)))), index=sessions)


# -- daily P&L --------------------------------------------------------------------------


def test_first_day_is_measured_from_initial_capital():
    days = _sessions(3)
    frame = daily_frame(_equity(days, [1_001_000, 999_000, 1_002_000]), INITIAL)
    assert list(frame.index) == days
    assert list(frame["pnl"]) == [1_000.0, -2_000.0, 3_000.0]
    assert frame["ret"].iloc[0] == pytest.approx(0.001)
    assert frame["ret"].iloc[1] == pytest.approx(-2_000 / 1_001_000)


def test_several_points_on_one_utc_day_keep_the_last():
    stamps = pd.DatetimeIndex(
        ["2020-01-02 15:00", "2020-01-02 21:00", "2020-01-03 21:00"], tz="UTC"
    )
    frame = daily_frame(pd.Series([1.0e6 + 5, 1.0e6 + 10, 1.0e6 + 30], index=stamps), INITIAL)
    assert list(frame["pnl"]) == [10.0, 20.0]


# -- label alignment ---------------------------------------------------------------------


def test_lag_zero_and_one_put_the_flip_day_in_different_buckets():
    sessions = _sessions(10)
    calendar = _detector(sessions, flip=5)
    lag0 = labels_in_force(sessions, calendar, "sma200", lag=0)
    lag1 = labels_in_force(sessions, calendar, "sma200", lag=1)
    assert lag0[5] == "down" and lag1[5] == "up"
    assert lag1[0] is None  # no session strictly before the first one
    assert lag1[6] == "down"


def test_weekend_inside_the_range_carries_the_earlier_label():
    sessions = _sessions(10)  # 2020-01-02 (Thu) ...
    calendar = _detector(sessions, flip=2)  # Thu, Fri up; Mon on down
    saturday = date(2020, 1, 4)
    assert labels_in_force([saturday], calendar, "sma200", lag=0) == ["up"]  # Friday's
    assert labels_in_force([saturday], calendar, "sma200", lag=1) == ["up"]  # Friday's
    monday = date(2020, 1, 6)
    assert labels_in_force([monday], calendar, "sma200", lag=1) == ["up"]  # Friday's


def test_days_after_the_versions_data_end_are_unlabelled():
    sessions = _sessions(10)
    calendar = _detector(sessions[:6], flip=10, data_end=sessions[5])
    days = [sessions[5], sessions[5] + timedelta(days=1), sessions[7]]
    assert labels_in_force(days, calendar, "sma200", lag=1) == ["up", None, None]


def test_ground_truth_takes_the_exact_date_and_refuses_a_lag():
    sessions = _sessions(4)
    labels = [
        {"leg_minor": "up", "leg_intermediate": None, "leg_major": "up", "ranging": True,
         "volatility": "low"}
        for _ in sessions
    ]  # fmt: skip
    calendar = Calendar("ground_truth", sessions, labels, sessions[-1])
    saturday = date(2020, 1, 4)
    found = labels_in_force([sessions[0], saturday], calendar, "leg_minor", lag=0)
    assert found == ["up", None]
    assert labels_in_force([sessions[0]], calendar, "leg_intermediate", lag=0) == [None]
    with pytest.raises(ValueError, match="lag"):
        labels_in_force(sessions, calendar, "leg_minor", lag=1)


# -- exposure and benchmark -----------------------------------------------------------------


def test_exposure_counts_positions_carried_in_from_the_previous_close():
    days = _sessions(6)
    trades = [
        TradeRecord(_at(days[1]), _at(days[3]), "BUY", 10.0),  # carried into days 2 and 3
        TradeRecord(_at(days[5], 14), _at(days[5], 19), "SELL", 1.0),  # intraday round trip
        TradeRecord(_at(days[4]), None, "SELL", 0.0),  # opened on day 4's bar, still open
    ]
    sides = carried_sides(days, trades)
    assert list(sides) == [0, 0, 1, 1, 0, -1]
    assert list(exposed_days(days, trades)) == [False, False, True, True, False, True]


def test_a_same_day_round_trip_never_cancels_a_carried_position():
    """A long carried in and a short opened and closed the same day: still exposed, and the
    drift side is the carried long, not the net of the two."""
    days = _sessions(4)
    trades = [
        TradeRecord(_at(days[0]), _at(days[2], 15), "BUY", 5.0),
        TradeRecord(_at(days[2], 16), _at(days[2], 19), "SELL", 1.0),
        TradeRecord(_at(days[3], 14), _at(days[3], 19), "BUY", 1.0),  # round trip only
    ]
    assert list(carried_sides(days, trades)) == [0, 1, 1, 0]
    assert list(exposed_days(days, trades)) == [False, True, True, True]


def test_benchmark_return_is_the_references_close_to_close_on_the_day():
    sessions = _sessions(4)
    closes = pd.Series([100.0, 110.0, 99.0, 99.0], index=sessions)
    days = [sessions[0], sessions[1], date(2020, 1, 4), sessions[2]]
    out = benchmark_returns(days, closes)
    assert np.isnan(out[0])  # no earlier close
    assert out[1] == pytest.approx(0.10)
    assert np.isnan(out[2])  # Saturday: no session
    assert out[3] == pytest.approx(-0.10)


# -- the profile ---------------------------------------------------------------------------


def _run(n=300, flip=150, seed=3):
    sessions = _sessions(n + 20)
    days = sessions[20:]
    rng = np.random.default_rng(seed)
    returns = np.where(np.arange(n) < flip - 20, 0.002, -0.002) + rng.normal(0, 0.004, n)
    equity = INITIAL * np.cumprod(1 + returns)
    trades = [
        TradeRecord(_at(days[i]), _at(days[i + 3]), "BUY" if i % 2 else "SELL", float(i - 100))
        for i in range(0, n - 5, 6)
    ]
    trades.append(TradeRecord(_at(days[-2]), None, "BUY", 0.0))
    return days, _equity(days, equity), trades, _detector(sessions, flip=flip), _closes(sessions)


def _profile(lag=1, **kwargs):
    days, equity, trades, calendar, closes = _run()
    frame = daily_frame(equity, INITIAL)
    params = {"min_days": 60, "min_trades": 20, "samples": 200, "seed": 0} | kwargs
    return frame, profile(frame, calendar, trades, closes, lag=lag, **params)


def test_bucket_pnl_reconciles_to_the_runs_total():
    frame, result = _profile()
    family = result["families"]["sma200"]
    rows = family["rows"] + [family["unlabelled"]]
    total = frame["equity"].iloc[-1] - INITIAL
    assert sum(r["pnl"] for r in rows) == pytest.approx(total, abs=0.005)
    assert family["reconciliation"]["reconciles"] is True
    assert sum(r["days"] for r in family["rows"]) == family["reconciliation"]["labelled_days"]
    assert family["total"]["days"] == len(frame)


def test_lag_changes_the_tables():
    _, lag0 = _profile(lag=0)
    _, lag1 = _profile(lag=1)
    assert lag0["families"]["sma200"]["rows"] != lag1["families"]["sma200"]["rows"]
    assert (lag0["lag_days"], lag1["lag_days"]) == (0, 1)


def test_row_metrics_and_the_insufficient_flag():
    _, result = _profile()
    up, down = result["families"]["sma200"]["rows"]
    assert (up["bucket"], down["bucket"]) == ("up", "down")
    assert up["days"] == 131 and up["time_share"] == pytest.approx(131 / 300, abs=1e-4)
    assert up["ann_return"] > 0 > down["ann_return"]
    assert up["ci_low"] > 0 and down["ci_high"] < 0
    assert up["trades_entered"] + down["trades_entered"] == 51
    assert up["insufficient"] is False
    _, strict = _profile(min_days=200)
    assert all(r["insufficient"] for r in strict["families"]["sma200"]["rows"])
    _, few = _profile(min_trades=30)
    assert all(r["insufficient"] for r in few["families"]["sma200"]["rows"])


def test_family_outcome_is_reported():
    _, result = _profile()
    family = result["families"]["sma200"]
    assert family["outcome"]["outcome"] == "strong_dependence"
    (diff,) = family["differences"]
    assert (diff["a"], diff["b"]) == ("up", "down")
    assert diff["low"] > 0 and diff["excludes_zero"] is True


def test_benchmark_and_drift_cover_the_buckets_days():
    days, equity, trades, calendar, closes = _run()
    frame = daily_frame(equity, INITIAL)
    result = profile(frame, calendar, trades, closes, lag=1, samples=50, seed=0)
    up = result["families"]["sma200"]["rows"][0]
    labels = labels_in_force(list(frame.index), calendar, "sma200", lag=1)
    bench = benchmark_returns(list(frame.index), closes)
    in_up = np.array([v == "up" for v in labels])
    assert up["benchmark_ann_return"] == pytest.approx(np.nanmean(bench[in_up]) * 252, abs=1e-6)
    sides = carried_sides(list(frame.index), trades)
    exposed = exposed_days(list(frame.index), trades)
    assert up["exposure"] == pytest.approx(np.mean(exposed[in_up]), abs=1e-4)
    expected_drift = np.nanmean(np.where(np.isnan(bench), 0, bench)[in_up] * sides[in_up]) * 252
    assert up["drift_return"] == pytest.approx(expected_drift, abs=1e-6)


def _gt_calendar(sessions: list[date]) -> Calendar:
    labels = []
    for i in range(len(sessions)):
        labels.append(
            {
                "leg_minor": "up" if i % 20 < 10 else "down",
                "leg_intermediate": "up" if i % 60 < 30 else "down",
                "leg_major": "up" if i < 170 else "down",
                "ranging": i % 3 == 0,
                "volatility": "high" if i % 7 < 3 else "low",
            }
        )
    return Calendar("ground_truth", sessions, labels, sessions[-1])


def test_ground_truth_families_and_the_widest_gap_cross():
    days, equity, trades, _, closes = _run()
    sessions = _sessions(320)
    frame = daily_frame(equity, INITIAL)
    result = profile(frame, _gt_calendar(sessions), trades, closes, lag=0, samples=50, seed=0)
    families = result["families"]
    assert set(families) == {
        "leg_minor", "leg_intermediate", "leg_major", "ranging", "volatility", "cross",
    }  # fmt: skip
    assert [r["bucket"] for r in families["ranging"]["rows"]] == ["ranging", "not_ranging"]
    cross = families["cross"]
    gaps = cross["gaps"]
    assert cross["scale"] == max(gaps, key=lambda s: gaps[s]) == "major"
    assert [r["bucket"] for r in cross["rows"]] == ["up/high", "up/low", "down/high", "down/low"]
    assert [(d["a"], d["b"]) for d in cross["differences"]] == [
        ("up/high", "up/low"), ("down/high", "down/low"),
        ("up/high", "down/high"), ("up/low", "down/low"),
    ]  # fmt: skip
    for family in families.values():
        assert family["reconciliation"]["reconciles"] is True


def test_ground_truth_profile_refuses_a_lag():
    days, equity, trades, _, closes = _run()
    frame = daily_frame(equity, INITIAL)
    with pytest.raises(ValueError, match="lag"):
        profile(frame, _gt_calendar(_sessions(320)), trades, closes, lag=1, samples=10)


def test_same_seed_reproduces_the_profile():
    _, one = _profile(seed=9)
    _, two = _profile(seed=9)
    assert one == two


def test_every_family_has_a_trade_view_and_trend_families_an_alignment():
    days, equity, trades, _, closes = _run()
    frame = daily_frame(equity, INITIAL)
    result = profile(frame, _gt_calendar(_sessions(320)), trades, closes, lag=0, samples=20)
    for name, family in result["families"].items():
        view = family["trades"]
        closed = sum(r["trades"] for r in view["rows"]) + view["unlabelled"]["trades"]
        assert closed == view["closed_trades"] == 50 and view["open_trades"] == 1
        assert ("alignment" in family) == name.startswith("leg_")
    detector = _profile()[1]["families"]["sma200"]
    assert {r["group"] for r in detector["alignment"]} == {
        "with_trend", "counter_trend", "unclassified",
    }  # fmt: skip


def test_the_cross_scale_is_chosen_among_scales_whose_buckets_are_sufficient():
    """A scale whose widest gap rests on an insufficient bucket does not pick the cross."""
    days, equity, trades, _, closes = _run()
    sessions = _sessions(320)
    calendar = _gt_calendar(sessions)
    for i, row in enumerate(calendar.labels):  # minor: a 5-day down bucket on the worst days
        row["leg_minor"] = "down" if 165 <= i < 170 else "up"
        row["leg_major"] = "up" if (i // 2) % 2 else "down"  # small gap, both sufficient
    frame = daily_frame(equity, INITIAL)
    result = profile(frame, calendar, trades, closes, lag=0, samples=20, seed=0)
    cross = result["families"]["cross"]
    minor_down = result["families"]["leg_minor"]["rows"][1]
    assert minor_down["insufficient"] is True
    gaps = cross["gaps"]
    assert gaps["minor"] > max(gaps["intermediate"], gaps["major"])
    assert cross["eligible_scales"] == ["intermediate", "major"]
    expected = max(("intermediate", "major"), key=lambda s: gaps[s])
    assert cross["scale"] == expected


# -- position-scaled drift (phase 2b; opt-in, the default output stays as it was) ---------

#: sha256 of the canonical JSON of the default profiles below, pinned from the code before
#: position-scaled drift existed (b6581df). A change here means stored phase 2 reports no
#: longer reproduce.
GOLDEN_SIDE_PROFILES = {
    "detector": "73a81b775e58dbb04be997868fe9eec2d2669d78aca5e5858bd5efd637aafbc1",
    "ground_truth": "35f40dab22e7c6b22fde93facb4a64a6c93874f178e77c5641c1444739c418f7",
}


def _digest(result: dict) -> str:
    text = json.dumps(result, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _default_profiles(**kwargs) -> dict[str, dict]:
    days, equity, trades, calendar, closes = _run()
    frame = daily_frame(equity, INITIAL)
    gt = _gt_calendar(_sessions(320))
    return {
        "detector": profile(frame, calendar, trades, closes, lag=1, samples=200, seed=0, **kwargs),
        "ground_truth": profile(frame, gt, trades, closes, lag=0, samples=200, seed=0, **kwargs),
    }


def test_the_default_profile_is_unchanged_from_phase_2():
    """The old version's output, byte for byte: default and explicit ``side`` scaling."""
    for kwargs in ({}, {"drift_scaling": "side"}):
        digests = {k: _digest(v) for k, v in _default_profiles(**kwargs).items()}
        assert digests == GOLDEN_SIDE_PROFILES


def test_report_version_1_is_the_phase_2_profile():
    """The Q16 option leaves the default output alone: version 1 is the golden profile."""
    digests = {k: _digest(v) for k, v in _default_profiles(report_version=1).items()}
    assert digests == GOLDEN_SIDE_PROFILES


def test_report_version_2_marks_the_cross_exploratory_and_adds_the_stop_rule():
    old, new = _default_profiles(), _default_profiles(report_version=2)
    gt = new["ground_truth"]
    assert gt["report_version"] == 2
    assert gt["families"]["cross"]["exploratory"] is True
    assert {k: v for k, v in gt["families"]["cross"].items() if k != "exploratory"} == (
        old["ground_truth"]["families"]["cross"]
    )
    assert {k: v for k, v in gt["families"].items() if k != "cross"} == {
        k: v for k, v in old["ground_truth"]["families"].items() if k != "cross"
    }
    assert set(gt["stop_rule"]["deciding"]) == {
        "leg_minor", "leg_intermediate", "leg_major", "ranging", "volatility",
    }  # fmt: skip
    assert gt["stop_rule"]["exploratory"]["cross"]["scale"] == gt["families"]["cross"]["scale"]


def test_report_version_2_of_a_detector_profile_changes_no_family():
    old, new = _default_profiles(), _default_profiles(report_version=2)
    detector = new["detector"]
    assert detector["report_version"] == 2 and "stop_rule" not in detector
    assert detector["families"] == old["detector"]["families"]


def test_an_unknown_report_version_is_refused():
    with pytest.raises(ValueError, match="report_version"):
        _default_profiles(report_version=5)


def test_position_weight_is_the_carried_notional_over_the_previous_equity():
    days = _sessions(6)
    closes = pd.Series([50.0, 50.0, 40.0, 40.0, 60.0, 60.0], index=days)
    previous = np.array([10_000.0, 10_000.0, 20_000.0, 8_000.0, 10_000.0, 10_000.0])
    trades = [
        TradeRecord(_at(days[1]), _at(days[3]), "BUY", 0.0, quantity=100.0),  # in on 2, 3
        TradeRecord(_at(days[2]), _at(days[4]), "SELL", 0.0, quantity=50.0),  # in on 3, 4
        TradeRecord(_at(days[5], 14), _at(days[5], 19), "BUY", 0.0, quantity=999.0),  # intraday
    ]
    weights = position_weights(days, trades, closes, previous)
    # day 2: 100 x 50 / 20,000; day 3: (100 - 50) x 40 / 8,000; day 4: -50 x 40 / 10,000
    assert list(weights) == pytest.approx([0.0, 0.0, 0.25, 0.25, -0.2, 0.0])


def test_position_weight_on_a_weekend_uses_the_last_session_close():
    sessions = _sessions(3)  # Thu 2, Fri 3, Mon 6 January 2020
    days = [sessions[0], sessions[1], date(2020, 1, 4), sessions[2]]
    closes = pd.Series([10.0, 20.0, 30.0], index=sessions)
    trades = [TradeRecord(_at(sessions[0]), None, "BUY", 0.0, quantity=10.0)]
    weights = position_weights(days, trades, closes, np.full(4, 1_000.0))
    assert list(weights) == pytest.approx([0.0, 0.1, 0.2, 0.2])


def _scaled_run():
    days, equity, trades, calendar, closes = _run()
    sized = [TradeRecord(t.entry, t.exit, t.side, t.pnl, quantity=10.0 * (i % 4 + 1))
             for i, t in enumerate(trades)]  # fmt: skip
    return daily_frame(equity, INITIAL), sized, calendar, closes


def test_position_scaled_drift_weights_each_days_benchmark_return_by_exposure():
    frame, trades, calendar, closes = _scaled_run()
    side = profile(frame, calendar, trades, closes, lag=1, samples=50, seed=0)
    scaled = profile(
        frame, calendar, trades, closes, lag=1, samples=50, seed=0, drift_scaling="position"
    )
    assert scaled["drift_scaling"] == "position" and "drift_scaling" not in side
    days = list(frame.index)
    previous = frame["equity"].shift(1).fillna(INITIAL).to_numpy()
    weights = position_weights(days, trades, closes, previous)
    bench = np.nan_to_num(benchmark_returns(days, closes))
    labels = np.array(labels_in_force(days, calendar, "sma200", lag=1), dtype=object)
    drift_keys = ("drift_return", "excess_vs_drift", "mean_position_weight")
    for row, plain in zip(scaled["families"]["sma200"]["rows"], side["families"]["sma200"]["rows"]):
        mask = labels == row["bucket"]
        expected = np.mean(bench[mask] * weights[mask]) * 252  # rows round to 6 places
        assert row["drift_return"] == pytest.approx(expected, abs=1e-6)
        assert row["mean_position_weight"] == pytest.approx(np.mean(weights[mask]), abs=1e-6)
        excess = row["ann_return"] - row["drift_return"]
        assert row["excess_vs_drift"] == pytest.approx(excess, abs=1e-6)
        assert row["drift_return"] != plain["drift_return"]
        # nothing but the drift columns moves: buckets, P&L, intervals, outcome
        assert {k: v for k, v in row.items() if k not in drift_keys} == {
            k: v for k, v in plain.items() if k not in drift_keys
        }
    assert scaled["families"]["sma200"]["outcome"] == side["families"]["sma200"]["outcome"]


def test_an_unknown_drift_scaling_is_refused():
    frame, trades, calendar, closes = _scaled_run()
    with pytest.raises(ValueError, match="drift_scaling"):
        profile(frame, calendar, trades, closes, lag=1, samples=10, drift_scaling="notional")


def test_a_non_positive_previous_equity_weighs_nothing_instead_of_overflowing():
    days = _sessions(3)
    closes = pd.Series([10.0, 10.0, 10.0], index=days)
    trades = [TradeRecord(_at(days[0]), None, "BUY", 0.0, quantity=10.0)]
    weights = position_weights(days, trades, closes, np.array([1_000.0, 0.0, -50.0]))
    assert list(weights) == [0.0, 0.0, 0.0]


def test_position_scaled_drift_refuses_a_trade_without_a_quantity():
    frame, trades, calendar, closes = _scaled_run()
    unsized = [*trades[:-1], TradeRecord(trades[-1].entry, None, "BUY", 0.0)]
    with pytest.raises(ValueError, match="quantity"):
        profile(frame, calendar, unsized, closes, lag=1, samples=10, drift_scaling="position")


def test_report_version_must_be_an_int():
    for bad in (True, 2.0):
        with pytest.raises(ValueError, match="report_version"):
            _default_profiles(report_version=bad)


# -- detector version 2: each trend detector x volatility (tasks.md 3.6) -------------------

PANEL = ("sma200", "sma50", "channel100", "swing5", "volatility")
CROSSED = {f"{t}/volatility": CROSS for t in PANEL[:4]}


def _panel(sessions: list[date], seed: int = 4) -> Calendar:
    """A detector v2 calendar: four trend labels and a volatility level per session."""
    rng = np.random.default_rng(seed)
    labels = []
    for i in range(len(sessions)):
        row = {k: ("up" if (i // (7 + 3 * j)) % 2 else "down") for j, k in enumerate(PANEL[:4])}
        row["volatility"] = "high" if rng.random() < 0.5 else "low"
        labels.append(row)
    labels[0] = {k: None for k in PANEL}  # warm-up
    return Calendar("detector", sessions, labels, sessions[-1], keys=PANEL)


def test_detector_families_are_each_trend_detector_crossed_with_volatility():
    assert detector_families(PANEL) == CROSSED
    assert len(detector_families(PANEL)) == 4
    assert all(len(order) == 4 for order in detector_families(PANEL).values())


def test_a_version_1_panel_keeps_the_single_sma200_family():
    assert detector_families(("sma200",)) == {"sma200": ("up", "down")}
    sessions = _sessions(10)
    v1 = _detector(sessions, flip=5)
    assert families_of(v1) == {"sma200": ("up", "down")}  # keys read from the rows


def test_family_labels_join_the_lag_1_trend_and_volatility_labels():
    sessions = _sessions(6)
    labels = [
        {"sma200": None, "sma50": None, "channel100": None, "swing5": None, "volatility": None},
        {"sma200": "up", "sma50": "up", "channel100": "up", "swing5": None, "volatility": "high"},
        {"sma200": "down", "sma50": "up", "channel100": "up", "swing5": "up", "volatility": "low"},
        {"sma200": "down", "sma50": "down", "channel100": "up", "swing5": "up",
         "volatility": None},
        {"sma200": "up", "sma50": "down", "channel100": "up", "swing5": "up", "volatility": "low"},
        {"sma200": "up", "sma50": "down", "channel100": "up", "swing5": "up", "volatility": "high"},
    ]  # fmt: skip
    calendar = Calendar("detector", sessions, labels, sessions[-1], keys=PANEL)
    days = sessions[1:]
    assert family_labels(days, calendar, "sma200/volatility", lag=1) == [
        None, "up/high", "down/low", None, "up/low",
    ]  # fmt: skip
    assert family_labels(days, calendar, "swing5/volatility", lag=1) == [
        None, None, "up/low", None, "up/low",
    ]  # fmt: skip
    assert family_labels(days, calendar, "sma200/volatility", lag=0) == [
        "up/high", "down/low", None, "up/low", "up/high",
    ]  # fmt: skip
    # A single family is the label itself, as in phase 2.
    assert family_labels(days, calendar, "sma50", lag=1) == [None, "up", "up", "down", "down"]


def test_version_2_profile_has_the_four_crossed_families_and_each_reconciles():
    days, equity, trades, _, closes = _run()
    frame = daily_frame(equity, INITIAL)
    calendar = _panel(_sessions(320))
    result = profile(frame, calendar, trades, closes, lag=1, samples=50, seed=0)
    assert list(result["families"]) == list(CROSSED)
    for name, family in result["families"].items():
        assert [r["bucket"] for r in family["rows"]] == list(CROSS)
        assert family["reconciliation"]["reconciles"] is True
        assert (
            family["reconciliation"]["bucket_days_sum"] == family["reconciliation"]["labelled_days"]
        )
        assert len(family["differences"]) == 4
        # With/counter-trend reads the trend half of the bucket.
        assert {r["group"] for r in family["alignment"]} == {
            "with_trend", "counter_trend", "unclassified",
        }  # fmt: skip
        view = family["trades"]
        closed = sum(r["trades"] for r in view["rows"]) + view["unlabelled"]["trades"]
        assert closed == view["closed_trades"]
    # The crossed buckets are exactly the lag-1 labels joined.
    sma = result["families"]["sma200/volatility"]
    joined = family_labels(list(frame.index), calendar, "sma200/volatility", lag=1)
    assert [r["days"] for r in sma["rows"]] == [joined.count(b) for b in CROSS]


def test_alignment_of_a_crossed_family_uses_the_trend_direction():
    days, equity, trades, _, closes = _run()
    frame = daily_frame(equity, INITIAL)
    calendar = _panel(_sessions(320))
    result = profile(frame, calendar, trades, closes, lag=1, samples=20, seed=0)
    entries = [t.entry.date() for t in trades]
    trend = [b.split("/")[0] if b else None
             for b in family_labels(entries, calendar, "sma50/volatility", lag=1)]  # fmt: skip
    closed = [(t, d) for t, d in zip(trades, trend) if t.exit is not None]
    with_trend = sum(1 for t, d in closed if d and (t.side == "BUY") == (d == "up"))
    rows = {r["group"]: r for r in result["families"]["sma50/volatility"]["alignment"]}
    assert rows["with_trend"]["trades"] == with_trend


# --- phase 4 (tasks.md 4.1): report_version 3, trade view and verdicts --------------------

#: Keys version 3 adds; everything else is the version 2 payload.
_V3_ROW_KEYS = {"p_value"}
_V3_TRADE_KEYS = {"expectancy_ci_low", "expectancy_ci_high", "insufficient"}


def _strip_v3(family: dict) -> dict:
    out = {k: v for k, v in family.items() if k != "direction_test"}
    out["rows"] = [{k: v for k, v in r.items() if k not in _V3_ROW_KEYS} for r in family["rows"]]
    view = family["trades"]
    out["trades"] = {
        **{k: v for k, v in view.items() if k != "reconciliation"},
        "rows": [{k: v for k, v in r.items() if k not in _V3_TRADE_KEYS} for r in view["rows"]],
        "unlabelled": {k: v for k, v in view["unlabelled"].items() if k not in _V3_TRADE_KEYS},
    }
    if "alignment" in family:
        out["alignment"] = [
            {k: v for k, v in r.items() if k not in _V3_TRADE_KEYS} for r in family["alignment"]
        ]
    return out


def _v3(**kwargs) -> dict[str, dict]:
    return _default_profiles(report_version=3, total_trades=50, **kwargs)


def test_report_version_3_moves_no_version_2_number():
    old, new = _default_profiles(report_version=2), _v3()
    for label_set in ("detector", "ground_truth"):
        assert new[label_set]["report_version"] == 3
        assert {n: _strip_v3(f) for n, f in new[label_set]["families"].items()} == (
            old[label_set]["families"]
        )
    assert new["ground_truth"]["stop_rule"] == old["ground_truth"]["stop_rule"]


def test_closed_trades_reconcile_to_total_trades_and_open_ones_are_apart():
    days, _, trades, _, _ = _run()
    assert sum(t.exit is not None for t in trades) == 50 and len(trades) == 51
    for result in _v3().values():
        for name, family in result["families"].items():
            check = family["trades"]["reconciliation"]
            assert check == {
                "closed_sum": 50, "total_trades": 50, "open_trades": 1, "trade_rows": 51,
                "reconciles": True,
            }, name  # fmt: skip


def test_a_trade_entered_in_the_warm_up_goes_in_the_unlabelled_row():
    days, equity, trades, calendar, closes = _run()
    frame = daily_frame(equity, INITIAL)
    early = TradeRecord(_at(calendar.sessions[0]), _at(days[2]), "BUY", 7.0)
    result = profile(
        frame, calendar, [early, *trades], closes, lag=1, samples=100, report_version=3,
        total_trades=51,
    )  # fmt: skip
    view = result["families"]["sma200"]["trades"]
    assert view["unlabelled"]["trades"] == 1 and view["unlabelled"]["expectancy"] == 7.0
    assert view["reconciliation"]["reconciles"] is True
    unclassified = next(r for r in result["families"]["sma200"]["alignment"]
                        if r["group"] == "unclassified")  # fmt: skip
    assert unclassified["trades"] == 1


def test_version_3_rows_carry_p_values_and_expectancy_intervals():
    gt = _v3()["ground_truth"]
    family = gt["families"]["leg_minor"]
    for row in family["rows"]:
        assert 0.0 <= row["p_value"] <= 1.0
    for row in [*family["trades"]["rows"], *family["alignment"]]:
        assert {"expectancy_ci_low", "expectancy_ci_high", "insufficient"} <= set(row)
    assert "direction_test" in family and "direction_test" not in gt["families"]["ranging"]


def test_version_3_ground_truth_has_verdicts_raw_and_holm_and_no_panel():
    gt = _v3()["ground_truth"]
    verdict = gt["verdicts"]
    assert set(verdict["families"]) == {
        "leg_minor", "leg_intermediate", "leg_major", "ranging", "volatility",
    }  # fmt: skip
    assert verdict["excluded"] == ["cross"] and verdict["alpha"] == 0.10
    assert set(verdict["stop_rule"]) == {"raw", "holm"}
    assert verdict["stop_rule"]["raw"]["verdict"] == gt["stop_rule"]["verdict"]
    assert all(t["family"] != "cross" for t in verdict["tests"])
    assert "panel" not in gt


def test_version_3_detector_v2_profile_has_the_panel():
    days, equity, trades, _, closes = _run()
    frame = daily_frame(equity, INITIAL)
    result = profile(
        frame, _panel(_sessions(320)), trades, closes, lag=1, samples=100, report_version=3,
        total_trades=50,
    )  # fmt: skip
    rows = result["panel"]["rows"]
    assert [r["definition"] for r in rows] == ["sma200", "sma50", "channel100", "swing5"]
    assert all(r["available"] for r in rows)
    assert rows[0]["family"] == "sma200/volatility"
    assert set(result["panel"]["across"]) == {"raw", "holm"}
    assert "stop_rule" not in result["verdicts"]


def test_the_drift_comparator_is_the_average_position_weight():
    days, equity, trades, calendar, closes = _run()
    frame = daily_frame(equity, INITIAL)
    sized = [TradeRecord(t.entry, t.exit, t.side, t.pnl, 100.0) for t in trades]
    weight = average_position_weight(frame, sized, closes)
    previous = (frame["equity"] - frame["pnl"]).to_numpy(float)
    assert weight == pytest.approx(position_weights(days, sized, closes, previous).mean())
    result = profile(
        frame, calendar, sized, closes, lag=1, samples=100, report_version=3, total_trades=50,
        drift_comparator={"mean_position_weight": weight},
    )  # fmt: skip
    assert result["verdicts"]["drift_comparator"]["mean_position_weight"] == pytest.approx(weight)
    without = profile(
        frame, calendar, sized, closes, lag=1, samples=100, report_version=3, total_trades=50,
    )  # fmt: skip
    assert without["verdicts"]["drift_comparator"]["mean_position_weight"] is None
    assert without["verdicts"]["drift_comparator"]["unavailable"]


def test_phase_4_arguments_are_refused_below_version_3():
    with pytest.raises(ValueError, match="report_version 3"):
        _default_profiles(report_version=2, total_trades=50)


# -- several runs (phase 5, tasks.md 5.1; design.md 6) -----------------------------------


def _frames(days: list[date], returns: dict[str, np.ndarray]) -> dict[str, pd.DataFrame]:
    """One daily frame per run from its daily returns; a run may cover only some days."""
    return {
        name: daily_frame(_equity(days[: len(r)], INITIAL * np.cumprod(1 + r)), INITIAL)
        for name, r in returns.items()
    }


def _two_runs(n=300, seed=7):
    sessions = _sessions(n + 20)
    days = sessions[20:]
    rng = np.random.default_rng(seed)
    a = rng.normal(0.0005, 0.01, n)
    b = rng.normal(0.0002, 0.02, n)
    return sessions, days, {"a": a, "b": b}


def _multi(frames, calendar, *, verdicts=None, trades=None, lag=1, **kwargs):
    kwargs = {"samples": 100, "min_days": 30, "min_trades": 0} | kwargs
    return multi_run(
        frames, calendar, trades=trades or {n: [] for n in frames},
        verdicts=verdicts or {n: {"families": {}} for n in frames}, lag=lag, **kwargs,
    )  # fmt: skip


def test_runs_are_inner_joined_on_the_days_they_share():
    sessions, days, returns = _two_runs()
    returns["b"] = returns["b"][:200]
    frames = _frames(days, returns)
    joined = shared_returns(frames)
    assert list(joined.columns) == ["a", "b"] and list(joined.index) == days[:200]
    out = _multi(frames, _detector(sessions, flip=150))
    assert out["shared_days"] == 200
    assert (out["start"], out["end"]) == (days[0], days[199])
    family = out["combination"]["families"]["sma200"]
    assert family["total"]["days"] == 200
    assert sum(r["days"] for r in family["rows"]) + family["unlabelled"]["days"] == 200


def test_correlation_is_reported_overall_and_per_bucket_null_under_min_days():
    sessions, days, returns = _two_runs()
    frames = _frames(days, returns)
    calendar = _detector(sessions, flip=290)  # the down bucket holds 9 lag-1 days
    correlation = run_correlations(frames, calendar, lag=1, min_days=30)["sma200"]
    a, b = frames["a"]["ret"], frames["b"]["ret"]
    assert correlation["overall"]["a"]["b"] == pytest.approx(
        float(np.corrcoef(a, b)[0, 1]), abs=1e-4
    )
    up, down = correlation["buckets"]
    assert up["insufficient"] is False and up["matrix"]["a"]["b"] is not None
    assert down["days"] < 30 and down["insufficient"] is True and down["matrix"] is None


def test_weights_are_inverse_volatility_over_the_shared_window():
    sessions, days, returns = _two_runs()
    frames = _frames(days, returns)
    joined = shared_returns(frames)
    spread = joined.std(ddof=1)
    expected = (1 / spread) / (1 / spread).sum()
    assert equal_risk_weights(joined) == {
        "weights": pytest.approx(expected.to_dict()), "zero_volatility_runs": [],
        "undefined_return_runs": [],
    }  # fmt: skip
    out = _multi(frames, _detector(sessions, flip=150))
    assert out["combination"]["weights"] == pytest.approx(expected.to_dict())
    assert out["insufficient"] is False and "full shared window" in out["weights_note"]
    assert "hindsight" in out["weights_note"]


def test_a_zero_volatility_run_makes_the_combination_null_and_names_the_run():
    sessions, days, returns = _two_runs()
    returns["flat"] = np.zeros(len(days))
    frames = _frames(days, returns)
    assert equal_risk_weights(shared_returns(frames)) == {
        "weights": None, "zero_volatility_runs": ["flat"], "undefined_return_runs": [],
    }  # fmt: skip
    out = _multi(frames, _detector(sessions, flip=150))
    assert out["combination"] is None
    assert out["insufficient"] is True and out["reason"] == "zero_volatility"
    assert out["zero_volatility_runs"] == ["flat"]
    calendar = _detector(sessions, flip=150)
    overall = run_correlations(frames, calendar, lag=1, min_days=30)["sma200"]["overall"]
    assert overall["a"]["flat"] is None and overall["flat"]["b"] is None
    assert overall["a"]["b"] is not None


def test_the_combination_is_profiled_as_one_more_column():
    sessions, days, returns = _two_runs()
    frames = _frames(days, returns)
    calendar = _detector(sessions, flip=150)
    out = _multi(frames, calendar)
    combo = out["combination"]
    weights = combo["weights"]
    mixed = sum(weights[n] * frames[n]["ret"].to_numpy() for n in frames)
    assert combo["families"]["sma200"]["total"]["mean_daily_return"] == pytest.approx(
        float(mixed.mean()), abs=1e-8
    )
    labels = family_labels(days, calendar, "sma200", lag=1)
    up = combo["families"]["sma200"]["rows"][0]
    inside = np.array([b == "up" for b in labels])
    assert up["bucket"] == "up" and up["days"] == int(inside.sum())
    assert up["mean_daily_return"] == pytest.approx(float(mixed[inside].mean()), abs=1e-8)
    assert up["ci_low"] <= up["mean_daily_return"] <= up["ci_high"]
    assert {"outcome", "differences", "unlabelled"} <= set(combo["families"]["sma200"])
    assert combo["metrics"]["days"] == len(days)
    assert set(combo["contribution"]["return"]) == {"a", "b"}


def test_combination_buckets_count_every_runs_trades_against_min_trades():
    sessions, days, returns = _two_runs()
    frames = _frames(days, returns)
    calendar = _detector(sessions, flip=150)
    trades = {
        "a": [TradeRecord(_at(days[i]), _at(days[i + 1]), "BUY", 1.0) for i in range(0, 60, 6)],
        "b": [TradeRecord(_at(days[i]), _at(days[i + 1]), "BUY", 1.0) for i in range(0, 60, 6)],
    }
    out = _multi(frames, calendar, trades=trades, min_trades=15)
    up, down = out["combination"]["families"]["sma200"]["rows"]
    assert up["trades_entered"] == 20 and up["insufficient"] is False
    assert down["trades_entered"] == 0 and down["insufficient"] is True


def test_the_ground_truth_combination_leaves_out_the_exploratory_cross():
    sessions, days, returns = _two_runs()
    out = _multi(_frames(days, returns), _gt_calendar(sessions), lag=0)
    assert set(out["combination"]["families"]) == set(GROUND_TRUTH_FAMILIES)


def _loss(bucket):
    return {"code": "reliable_loss_bucket", "bucket": bucket, "ci_low": -2e-3, "ci_high": -1e-4}


def _verdict(raw: list[str], holm: list[str], family: str = "sma200") -> dict:
    codes = {mode: [_loss(b) for b in found] for mode, found in (("raw", raw), ("holm", holm))}
    return {"families": {family: {m: {"outcome": "x", "codes": c} for m, c in codes.items()}}}


def test_two_runs_losing_reliably_in_one_bucket_is_an_uncovered_regime():
    sessions, days, returns = _two_runs()
    frames = _frames(days, returns)
    verdicts = {"a": _verdict(["down"], ["down"]), "b": _verdict(["down"], [])}
    out = _multi(frames, _detector(sessions, flip=150), verdicts=verdicts)
    (raw,) = out["verdicts"]["raw"]
    assert raw == {"code": "uncovered_regime", "family": "sma200", "bucket": "down",
                   "runs": ["a", "b"]}  # fmt: skip
    assert out["verdicts"]["holm"] == []  # only one run's loss survives Holm
    (loss,) = out["loss_buckets"]
    assert (loss["family"], loss["bucket"]) == ("sma200", "down")
    assert loss["runs"] == {"raw": ["a", "b"], "holm": ["a"]}
    combo = out["combination"]["families"]["sma200"]["rows"][1]
    assert loss["combination"] == {
        k: combo[k] for k in ("mean_daily_return", "ci_low", "ci_high", "insufficient")
    } | {"reliable_loss": (not combo["insufficient"]) and combo["ci_high"] < 0}


def test_one_run_losing_or_two_losing_in_different_buckets_is_no_uncovered_regime():
    sessions, days, returns = _two_runs()
    frames = _frames(days, returns)
    calendar = _detector(sessions, flip=150)
    alone = _multi(frames, calendar, verdicts={"a": _verdict(["down"], []), "b": _verdict([], [])})
    apart = _multi(
        frames, calendar, verdicts={"a": _verdict(["down"], []), "b": _verdict(["up"], [])}
    )
    for out in (alone, apart):
        assert out["verdicts"] == {"raw": [], "holm": []}
    assert [loss["bucket"] for loss in apart["loss_buckets"]] == ["up", "down"]


def test_report_version_4_is_version_3_per_run():
    v3, v4 = _v3(), _default_profiles(report_version=4, total_trades=50)
    for label_set in ("detector", "ground_truth"):
        assert v4[label_set]["report_version"] == 4
        assert {k: v for k, v in v4[label_set].items() if k != "report_version"} == {
            k: v for k, v in v3[label_set].items() if k != "report_version"
        }


def test_a_near_flat_run_is_named_quiet_beside_the_combination():
    sessions, days, returns = _two_runs()
    returns["b"] = np.random.default_rng(1).normal(0, 1e-6, len(days))
    out = _multi(_frames(days, returns), _detector(sessions, flip=150))
    assert out["combination"] is not None and out["quiet_runs"] == ["b"]
    assert out["combination"]["weights"]["b"] > 0.99
    plain = _multi(_frames(days, _two_runs()[2]), _detector(sessions, flip=150))
    assert plain["quiet_runs"] == []


def test_combination_trades_count_only_entries_on_shared_days():
    sessions, days, returns = _two_runs()
    frames = _frames(days, returns)
    frames["b"] = frames["b"].drop(index=days[10:40])  # a gap inside the shared range
    trades = {"a": [TradeRecord(_at(days[i]), _at(days[i + 1]), "BUY", 1.0) for i in range(10, 40)],
              "b": []}  # fmt: skip
    out = _multi(frames, _detector(sessions, flip=150), trades=trades)
    up = out["combination"]["families"]["sma200"]["rows"][0]
    assert out["shared_days"] == len(days) - 30 and up["trades_entered"] == 0


def test_a_run_with_an_undefined_return_gets_no_weight_and_no_combination():
    sessions, days, returns = _two_runs()
    frames = _frames(days, returns)
    frames["b"].loc[days[5], "ret"] = np.inf  # a day after a zero equity
    assert equal_risk_weights(shared_returns(frames)) == {
        "weights": None, "zero_volatility_runs": [], "undefined_return_runs": ["b"],
    }  # fmt: skip
    out = _multi(frames, _detector(sessions, flip=150))
    assert out["combination"] is None and out["insufficient"] is True
    assert out["reason"] == "undefined_returns" and out["undefined_return_runs"] == ["b"]
