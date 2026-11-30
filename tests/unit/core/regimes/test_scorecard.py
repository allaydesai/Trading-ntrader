"""Detector scorecard: each trend detector graded against each ground-truth scale with the
lag-1 label a strategy could act on (tasks.md 3.3, design.md D11)."""

from datetime import date, timedelta

import pytest

from src.core.regimes.scorecard import (
    agreement,
    flips_per_year,
    lagged,
    scorecard,
    turn_lags,
)

u, d, N = "up", "down", None


def test_lagged_shifts_by_sessions():
    assert lagged([u, d, d, u], 1) == [N, u, d, d]
    assert lagged([u, d, d, u], 0) == [u, d, d, u]
    assert lagged([u, d], 3) == [N, N]


def test_agreement_counts_only_days_where_both_labels_exist():
    result = agreement([u, u, d, N, d], [u, d, d, d, N])
    assert result == {"days": 3, "agreement": pytest.approx(2 / 3)}
    assert agreement([N, N], [u, d]) == {"days": 0, "agreement": None}


def test_turn_lag_is_sessions_from_the_turning_point_to_the_detectors_flip():
    """spec: median sessions between a ground-truth turning point and the detector's flip.
    A leg's turning point is the extreme, the last day of the leg before it."""
    #            0  1  2  3  4  5  6  7  8  9
    truth = [N, u, u, u, u, d, d, d, u, u]
    detector = [N, N, u, u, u, u, d, d, d, d]
    # Leg 1-4 (up): its turning point (day 0) has no detector label, so it is not graded.
    # Leg 5-7 (down), turning point day 4: the detector flips down on day 6, a lag of 2.
    # Leg 8-9 (up), turning point day 7: the detector never flips up inside the leg: missed.
    assert turn_lags(detector, truth) == {
        "turns": 2, "detected": 1, "missed_flips": 1, "held": 0, "median_lag": 2.0,
    }  # fmt: skip


def test_turn_lag_median_over_the_graded_turns():
    truth = [u, u, d, d, d, d, u, u, u, u, d, d, d, d, d]
    detector = [u, u, d, d, d, d, d, d, d, u, u, u, d, d, d]
    # Leg 0-1 starts the series (no turning point). Down 2-5: turn 1, flip 2, lag 1.
    # Up 6-9: turn 5, flip 9, lag 4. Down 10-14: turn 9, flip 12, lag 3.
    assert turn_lags(detector, truth) == {
        "turns": 3, "detected": 3, "missed_flips": 0, "held": 0, "median_lag": 3.0,
    }  # fmt: skip
    assert turn_lags([N, N], [u, u])["median_lag"] is None


def test_a_flip_inside_the_previous_leg_is_an_early_negative_lag():
    truth = [u, u, u, u, d, d, d, d, u, u, u, d, d, d]
    detector = [u, u, d, d, d, d, u, u, u, u, u, u, u, u]
    # Down 4-7, turn 3: the detector flipped down on day 2, one session early (-1).
    # Up 8-10, turn 7: it flipped up on day 6 (-1). Down 11-13, turn 10: never flips: missed.
    assert turn_lags(detector, truth) == {
        "turns": 3, "detected": 2, "missed_flips": 1, "held": 0, "median_lag": -1.0,
    }  # fmt: skip


def test_a_detector_that_held_the_direction_through_the_previous_leg_did_not_flip():
    """No flip at that turn: it is neither a lag of 0 nor a detection (it is ``held``)."""
    truth = [d, d, u, u, u, d, d, d, u, u]
    detector = [u] * 10
    # Up 2-4 and up 8-9: the detector showed up through each previous down leg: held.
    # Down 5-7, turn 4: it never flips down: missed.
    assert turn_lags(detector, truth) == {
        "turns": 3, "detected": 0, "missed_flips": 1, "held": 2, "median_lag": None,
    }  # fmt: skip


def test_the_first_legs_turning_point_is_the_last_unlabelled_day():
    """Ground truth is null until its first confirmed extreme; that extreme is the day
    before the first leg, so the first leg's turn is graded like any other."""
    truth = [N, N, u, u, u, d, d]
    detector = [d, d, d, u, u, u, d]
    # Up 2-4: turning point day 1, the detector flips up on day 3, lag 2.
    # Down 5-6: turning point day 4, flip on day 6, lag 2.
    assert turn_lags(detector, truth) == {
        "turns": 2, "detected": 2, "missed_flips": 0, "held": 0, "median_lag": 2.0,
    }  # fmt: skip
    # Already up on the first turning point: nothing before it to have flipped in: held.
    assert turn_lags([u] * 5, [N, N, u, u, u])["held"] == 1


def test_flips_per_year_over_labelled_sessions():
    result = flips_per_year([N, u, u, d, d, u])
    assert result == {"flips": 2, "sessions": 5, "flips_per_year": pytest.approx(2 / 5 * 252)}
    assert flips_per_year([N, N])["flips_per_year"] is None


def _days(n: int) -> list[date]:
    return [date(2020, 1, 1) + timedelta(days=i) for i in range(n)]


def _truth(legs: list[str | None], vols: list[str | None]) -> list[dict]:
    return [
        {"leg_minor": leg, "leg_intermediate": leg, "leg_major": None, "ranging": False,
         "volatility": vol}
        for leg, vol in zip(legs, vols)
    ]  # fmt: skip


def test_scorecard_grades_the_lag_1_detector_against_every_scale():
    legs = [u, u, u, d, d, d, d, u, u, u, u, u]
    vols = ["high", "high", "low", "low", "high", "high", "low", "low", "low", "high", "low", N]
    detector = [{"sma200": leg, "volatility": vol} for leg, vol in zip(legs, vols)]
    days = _days(len(legs))
    card = scorecard(days, _truth(legs, vols), days, detector, lag=1)
    sma = card["trend"]["sma200"]
    # The detector equals the truth on the same day, so lag 1 is a session behind.
    minor = sma["scales"]["minor"]
    assert minor["days"] == 11 and minor["agreement"] == pytest.approx(9 / 11)
    # Each turning point is the extreme; the lag-1 detector flips two sessions after it.
    assert minor["median_lag"] == 2.0 and minor["missed_flips"] == 0 and minor["turns"] == 2
    assert sma["scales"]["intermediate"] == minor
    assert sma["scales"]["major"] == {
        "days": 0, "agreement": None, "turns": 0, "detected": 0, "missed_flips": 0,
        "held": 0, "median_lag": None,
    }  # fmt: skip
    assert sma["flips"] == 2 and sma["sessions"] == 11
    lag0 = scorecard(days, _truth(legs, vols), days, detector, lag=0)
    assert lag0["trend"]["sma200"]["scales"]["minor"]["agreement"] == 1.0
    assert card["lag_days"] == 1 and lag0["lag_days"] == 0


def test_volatility_detector_is_scored_on_agreement_only():
    legs = [u] * 6
    vols = ["high", "low", "low", "high", "high", "low"]
    detector = [
        {"sma200": u, "volatility": v} for v in ["low", "high", "low", "low", "high", "high"]
    ]
    days = _days(6)
    card = scorecard(days, _truth(legs, vols), days, detector, lag=1)
    # Lag 1: detector [-, low, high, low, low, high] vs truth [high, low, low, high, high, low].
    assert card["volatility"] == {"days": 5, "agreement": pytest.approx(1 / 5)}
    assert set(card["trend"]) == {"sma200"}


def test_scorecard_has_no_volatility_row_for_a_version_1_panel():
    days = _days(4)
    card = scorecard(days, _truth([u] * 4, ["low"] * 4), days, [{"sma200": u}] * 4, lag=1)
    assert card["volatility"] is None
    assert set(card["trend"]) == {"sma200"}


def test_scorecard_joins_the_two_calendars_by_date():
    """The lag is taken in the detector's own sessions, then the labels meet by date."""
    days = _days(5)
    detector = [{"sma200": v} for v in [u, u, d, d, d]]
    truth = _truth([d, d, d], [N, N, N])
    card = scorecard(days[2:], truth, days, detector, lag=1)
    # Lag-1 detector on days 2-4: [u, d, d] vs truth [d, d, d].
    assert card["trend"]["sma200"]["scales"]["minor"]["agreement"] == pytest.approx(2 / 3)
    assert card["sessions"] == 3


def test_ground_truth_flip_rate_is_reported_beside_the_detectors():
    legs = [u, u, d, d, u, u]
    days = _days(6)
    card = scorecard(days, _truth(legs, [N] * 6), days, [{"sma200": u}] * 6, lag=1)
    assert card["ground_truth_flips_per_year"]["minor"] == pytest.approx(2 / 6 * 252)
    assert card["ground_truth_flips_per_year"]["major"] is None
