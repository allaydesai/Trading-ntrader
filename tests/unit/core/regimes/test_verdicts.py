"""Fixed verdicts of a regime profile (tasks.md 4.3; design.md 5.8, D21-D26).

Each rule of the source spec's "Reading the results" tables gets a case that fires and one
that does not. Insufficient buckets are never cited, the thresholds are pinned constants,
and every verdict is reported raw and after a Holm correction across the run's deciding
families (family-wise alpha 0.10). Exploratory families (the ``cross``) get no verdict.
"""

from typing import Any

import pytest

from src.core.regimes import verdicts
from src.core.regimes.verdicts import compare, holm, panel, rated_well, reading

pytestmark = pytest.mark.unit


def _row(
    bucket: str,
    low: float | None,
    high: float | None,
    *,
    p: float | None = None,
    insufficient: bool = False,
    pnl_share: float = 0.5,
    time_share: float = 0.5,
    ann: float = 0.0,
    bench: float = 0.0,
) -> dict[str, Any]:
    if p is None and low is not None:
        p = 0.001 if low > 0 or high < 0 else 0.5
    return {
        "bucket": bucket, "ci_low": low, "ci_high": high, "p_value": p,
        "insufficient": insufficient, "pnl_share": pnl_share, "time_share": time_share,
        "ann_return": ann, "benchmark_ann_return": bench, "days": 100, "trades_entered": 30,
    }  # fmt: skip


def _family(
    rows: list[dict], *, total_pnl: float = 100.0, differences=(), alignment=None, test=None
) -> dict[str, Any]:
    family = {"rows": rows, "total": {"pnl": total_pnl}, "differences": list(differences)}
    if alignment is not None:
        family["alignment"] = alignment
    if test is not None:
        family["direction_test"] = test
    return family


def _codes(result: dict, family: str, mode: str = "raw") -> list[str]:
    return [c["code"] for c in result["families"][family][mode]["codes"]]


def _read(families: dict, **kwargs) -> dict:
    params = {"min_trades": 20, "mean_weight": None} | kwargs
    return reading(families, **params)


SPAN = (-0.001, 0.001)
BELOW = (-0.002, -0.0005)
ABOVE = (0.0005, 0.002)


# --- pinned thresholds ------------------------------------------------------------------


def test_thresholds_are_pinned_constants():
    assert verdicts.FAMILY_ALPHA == 0.10
    assert verdicts.CONCENTRATION_PNL_SHARE == 0.70
    assert verdicts.CONCENTRATION_TIME_SHARE == 0.30
    assert verdicts.HOLDS_ACROSS_MIN == 3
    assert verdicts.PANEL_DEFINITIONS == ("sma200", "sma50", "channel100", "swing5")
    assert verdicts.WELL_RATED_AGREEMENT == 0.70
    assert verdicts.WELL_RATED_MAX_MISSED == 0.25


# --- reliable_loss_bucket / no_regime_harm ----------------------------------------------


def test_reliable_loss_bucket_names_a_sufficient_bucket_entirely_below_zero():
    out = _read({"f": _family([_row("up", *SPAN), _row("down", *BELOW)])})
    codes = out["families"]["f"]["raw"]["codes"]
    loss = [c for c in codes if c["code"] == "reliable_loss_bucket"]
    assert [c["bucket"] for c in loss] == ["down"]
    assert loss[0]["ci_high"] == BELOW[1]
    assert "no_regime_harm" not in _codes(out, "f")


def test_no_regime_harm_when_no_sufficient_bucket_is_below_zero():
    out = _read({"f": _family([_row("up", *ABOVE), _row("down", *SPAN)])})
    assert "no_regime_harm" in _codes(out, "f")
    assert "reliable_loss_bucket" not in _codes(out, "f")


def test_an_insufficient_bucket_below_zero_is_never_cited():
    out = _read({"f": _family([_row("up", *SPAN), _row("down", *BELOW, insufficient=True)])})
    assert "reliable_loss_bucket" not in _codes(out, "f")
    # one sufficient bucket is not enough to say regime does no harm (Q12)
    assert "no_regime_harm" not in _codes(out, "f")
    assert out["families"]["f"]["raw"]["outcome"] == "insufficient_evidence"


# --- fragile_concentration ---------------------------------------------------------------


def test_fragile_concentration_over_70pct_of_profit_in_under_30pct_of_time():
    rows = [_row("up", *SPAN, pnl_share=0.8, time_share=0.2), _row("down", *SPAN)]
    out = _read({"f": _family(rows)})
    fired = [
        c for c in out["families"]["f"]["raw"]["codes"] if c["code"] == "fragile_concentration"
    ]
    assert [(c["bucket"], c["pnl_share"], c["time_share"]) for c in fired] == [("up", 0.8, 0.2)]


@pytest.mark.parametrize(
    "pnl_share, time_share, total, insufficient",
    [
        (0.70, 0.2, 100.0, False),  # not more than 70%
        (0.8, 0.30, 100.0, False),  # not under 30% of the time
        (0.8, 0.2, -100.0, False),  # no profit to concentrate
        (0.8, 0.2, 100.0, True),  # insufficient bucket
    ],
)
def test_fragile_concentration_does_not_fire(pnl_share, time_share, total, insufficient):
    rows = [
        _row("up", *SPAN, pnl_share=pnl_share, time_share=time_share, insufficient=insufficient),
        _row("down", *SPAN),
        _row("flat", *SPAN),
    ]
    out = _read({"f": _family(rows, total_pnl=total)})
    assert "fragile_concentration" not in _codes(out, "f")


# --- differences_are_noise ---------------------------------------------------------------


def test_differences_are_noise_when_every_sufficient_pair_of_intervals_overlaps():
    rows = [
        _row("up", -0.001, 0.002),
        _row("down", -0.002, 0.0001),
        _row("x", *BELOW, insufficient=True),
    ]
    assert "differences_are_noise" in _codes(_read({"f": _family(rows)}), "f")


def test_differences_are_not_noise_when_two_intervals_are_apart():
    rows = [_row("up", *ABOVE), _row("down", *BELOW)]
    out = _read({"f": _family(rows)})
    assert "differences_are_noise" not in _codes(out, "f")
    assert out["families"]["f"]["raw"]["outcome"] == "strong_dependence"


# --- direction_gate_candidate -------------------------------------------------------------


def _group(name, expectancy, low, high, trades=25):
    return {"group": name, "trades": trades, "expectancy": expectancy,
            "expectancy_ci_low": low, "expectancy_ci_high": high}  # fmt: skip


def _gate_family(with_, counter, unclassified=None, p=0.001):
    groups = [with_, counter, unclassified or _group("unclassified", 0.0, -1.0, 1.0, 3)]
    rows = [_row("up", *SPAN), _row("down", *SPAN)]
    test = {"point": with_["expectancy"] - counter["expectancy"], "p_value": p}
    return _family(rows, alignment=groups, test=test)


def test_direction_gate_candidate_when_with_trend_beats_counter_trend_apart():
    family = _gate_family(
        _group("with_trend", 8.0, 5.0, 11.0), _group("counter_trend", -4.0, -8.0, -1.0)
    )
    out = _read({"f": family})
    gate = [
        c for c in out["families"]["f"]["raw"]["codes"] if c["code"] == "direction_gate_candidate"
    ]
    assert len(gate) == 1 and gate[0]["with_trend"]["expectancy"] == 8.0


@pytest.mark.parametrize(
    "with_, counter",
    [
        (_group("with_trend", 8.0, 2.0, 11.0), _group("counter_trend", -4.0, -8.0, 3.0)),  # overlap
        (_group("with_trend", -4.0, -8.0, -1.0), _group("counter_trend", 8.0, 5.0, 11.0)),  # lower
        (_group("with_trend", 8.0, 5.0, 11.0, 19), _group("counter_trend", -4.0, -8.0, -1.0)),
    ],
)
def test_direction_gate_does_not_fire(with_, counter):
    assert "direction_gate_candidate" not in _codes(_read({"f": _gate_family(with_, counter)}), "f")


def test_unclassified_trades_never_enter_the_direction_gate():
    """A huge unclassified group cannot stand in for a missing counter-trend group."""
    family = _gate_family(
        _group("with_trend", 8.0, 5.0, 11.0),
        _group("counter_trend", 0.0, None, None, 0),
        _group("unclassified", -50.0, -60.0, -40.0, 100),
    )
    assert "direction_gate_candidate" not in _codes(_read({"f": family}), "f")


# --- drift_not_edge ----------------------------------------------------------------------


def test_drift_not_edge_when_the_bucket_return_is_no_higher_than_average_weight_x_benchmark():
    rows = [_row("up", *SPAN, ann=0.01, bench=0.2), _row("down", *SPAN, ann=0.05, bench=0.2)]
    out = _read({"f": _family(rows)}, mean_weight=0.1)
    fired = [c for c in out["families"]["f"]["raw"]["codes"] if c["code"] == "drift_not_edge"]
    assert [(c["bucket"], c["comparator"]) for c in fired] == [("up", pytest.approx(0.02))]
    assert out["drift_comparator"]["mean_position_weight"] == 0.1


def test_drift_not_edge_reads_profitable_buckets_only():
    """ "The profit in that bucket is market drift": a losing bucket has no profit to
    discount, even when it loses more than the comparator (a short run in an up leg)."""
    rows = [_row("up", *SPAN, ann=-0.05, bench=0.2), _row("down", *SPAN, ann=-0.01, bench=-0.3)]
    out = _read({"f": _family(rows)}, mean_weight=-0.1)  # comparators -0.02 and +0.03
    assert "drift_not_edge" not in _codes(out, "f")


def test_drift_not_edge_is_unavailable_without_a_position_weight():
    rows = [_row("up", *SPAN, ann=-0.5, bench=0.2), _row("down", *SPAN)]
    out = _read({"f": _family(rows)}, mean_weight=None, weight_note="the run trades QQQ")
    assert "drift_not_edge" not in _codes(out, "f")
    assert out["drift_comparator"] == {
        "mean_position_weight": None,
        "unavailable": "the run trades QQQ",
    }


# --- Holm ---------------------------------------------------------------------------------


def test_holm_steps_down_and_is_monotone():
    out = holm({"a": 0.01, "b": 0.04, "c": 0.03, "d": 0.20}, alpha=0.10)
    assert {k: v["rejected"] for k, v in out.items()} == {
        "a": True,
        "b": True,
        "c": True,
        "d": False,
    }
    assert out["a"]["p_holm"] == pytest.approx(0.04)
    assert out["c"]["p_holm"] == pytest.approx(0.09)
    assert out["b"]["p_holm"] == pytest.approx(0.09)  # monotone: max(0.09, 2 x 0.04)
    assert out["d"]["p_holm"] == pytest.approx(0.20)
    # Bonferroni at 0.10 / 4 would keep only "a": Holm rejects more, in order.


def test_holm_rejects_less_than_raw_across_families():
    """Ten buckets tested: a bucket below zero at p 0.04 stands raw but not after Holm."""
    families = {f"f{i}": _family([_row("up", *SPAN), _row("down", *SPAN)]) for i in range(4)}
    families["f4"] = _family([_row("up", *SPAN), _row("down", -0.002, -0.0001, p=0.04)])
    out = _read(families)
    assert "reliable_loss_bucket" in _codes(out, "f4", "raw")
    assert "reliable_loss_bucket" not in _codes(out, "f4", "holm")
    # Holm not confirming a raw loss is no evidence of no harm: never more reassuring than raw
    assert "no_regime_harm" not in _codes(out, "f4", "holm")
    assert len(out["tests"]) == 10
    test = next(t for t in out["tests"] if t["id"] == "f4:down")
    assert test["raw"] and not test["holm"] and test["p_holm"] == pytest.approx(0.4)


def test_holm_is_never_looser_than_the_raw_interval():
    """A tiny p-value with an interval spanning zero is not significant under Holm."""
    out = _read({"f": _family([_row("up", *SPAN, p=0.0), _row("down", *SPAN)])})
    assert out["families"]["f"]["holm"]["outcome"] == "no_dependence"
    assert "reliable_loss_bucket" not in _codes(out, "f", "holm")


def test_the_direction_gate_is_a_holm_test_too():
    family = _gate_family(
        _group("with_trend", 8.0, 5.0, 11.0), _group("counter_trend", -4.0, -8.0, -1.0), p=0.2
    )
    out = _read({"f": family})
    assert "direction_gate_candidate" in _codes(out, "f", "raw")
    assert "direction_gate_candidate" not in _codes(out, "f", "holm")
    assert {t["kind"] for t in out["tests"]} == {"bucket_mean", "direction_gate"}


def test_exploratory_families_get_no_verdict_and_no_test():
    cross = _family([_row("up/high", *BELOW), _row("up/low", *ABOVE)])
    cross |= {"scale": "minor", "outcome": {"outcome": "strong_dependence"}}
    out = _read({"f": _family([_row("up", *SPAN), _row("down", *SPAN)]), "cross": cross})
    assert "cross" not in out["families"] and out["excluded"] == ["cross"]
    assert all(t["family"] != "cross" for t in out["tests"])
    lead = next(lead for lead in out["leads"] if lead["family"] == "cross")
    assert lead["exploratory"] is True and lead["outcome"] == "strong_dependence"


def test_a_difference_that_excludes_zero_is_a_lead_never_a_verdict():
    diff = {"a": "high", "b": "low", "point": 0.00025, "low": 0.00006, "high": 0.00045,
            "excludes_zero": True}  # fmt: skip
    out = _read(
        {"volatility": _family([_row("high", *SPAN), _row("low", *SPAN)], differences=[diff])}
    )
    assert _codes(out, "volatility") == ["no_regime_harm", "differences_are_noise"]
    (lead,) = out["leads"]
    assert lead["family"] == "volatility" and lead["exploratory"] is True
    assert (lead["pair"], lead["low"]) == ("high − low", 0.00006)


def test_ground_truth_reading_carries_the_stop_rule_raw_and_holm():
    families = {
        "leg_minor": _family([_row("up", *ABOVE, p=0.06), _row("down", *BELOW, p=0.06)]),
        "ranging": _family([_row("ranging", *SPAN), _row("not_ranging", *SPAN)]),
    }
    out = _read(families, stop_rule=True)
    assert out["stop_rule"]["raw"]["verdict"] == "dependence"
    # a raw dependence Holm cannot confirm is unresolved, never "no dependence" (Q12)
    assert out["families"]["leg_minor"]["holm"]["outcome"] == "insufficient_evidence"
    assert out["stop_rule"]["holm"]["verdict"] == "insufficient_evidence"


def test_holm_never_turns_a_raw_dependence_into_regime_irrelevant():
    unconfirmed = _read(
        {"leg_major": _family([_row("up", *ABOVE, p=0.06), _row("down", *BELOW, p=0.06)]),
         "ranging": _family([_row("ranging", *SPAN), _row("not_ranging", *SPAN)])},
        stop_rule=True,
    )  # fmt: skip
    out = compare(unconfirmed, _det(), _card())
    assert out["raw"]["conclusion"] == "detected_too_late"
    assert out["holm"]["conclusion"] == "insufficient_evidence"


# --- panel --------------------------------------------------------------------------------


def _detector_reading(losing: list[str]) -> dict:
    families = {}
    for name in ("sma200", "sma50", "channel100", "swing5"):
        down = BELOW if name in losing else SPAN
        families[f"{name}/volatility"] = _family(
            [_row("up/high", *SPAN), _row("up/low", *SPAN), _row("down/high", *down),
             _row("down/low", *SPAN)]
        )  # fmt: skip
    return _read(families)


def test_a_verdict_under_three_of_four_definitions_holds_across_definitions():
    table = panel(_detector_reading(["sma200", "sma50", "swing5"]))
    assert [r["definition"] for r in table["rows"]] == ["sma200", "sma50", "channel100", "swing5"]
    across = {a["verdict"]: a for a in table["across"]["raw"]}
    loss = across["reliable_loss_bucket:down/high"]
    assert loss["code"] == "holds_across_definitions" and loss["count"] == 3
    assert across["no_regime_harm"]["code"] == "definition_dependent"


def test_a_verdict_under_two_definitions_is_definition_dependent():
    table = panel(_detector_reading(["sma200", "channel100"]))
    across = {a["verdict"]: a for a in table["across"]["raw"]}
    assert across["reliable_loss_bucket:down/high"]["code"] == "definition_dependent"
    assert across["reliable_loss_bucket:down/high"]["definitions"] == ["sma200", "channel100"]


def test_a_missing_definition_counts_as_not_reaching_the_verdict():
    """A version 1 calendar has sma200 alone: nothing can hold across definitions."""
    out = _read({"sma200": _family([_row("up", *SPAN), _row("down", *BELOW)])})
    table = panel(out)
    assert [r["available"] for r in table["rows"]] == [True, False, False, False]
    assert {a["code"] for a in table["across"]["raw"]} == {"definition_dependent"}


# --- ground truth vs detectors ------------------------------------------------------------


def _card(agreement=0.8, missed=0, turns=16, vol=0.68):
    grade = {"agreement": agreement, "turns": turns, "missed_flips": missed, "held": 0}
    weak = {"agreement": 0.55, "turns": 200, "missed_flips": 80, "held": 0}
    trend = {
        d: {
            "scales": {
                "minor": weak,
                "intermediate": weak,
                "major": grade if d == "sma200" else weak,
            }
        }
        for d in ("sma200", "sma50", "channel100", "swing5")
    }
    return {"trend": trend, "volatility": {"agreement": vol}}


def _gt(dependent: bool, insufficient: bool = False) -> dict:
    major = (
        (_row("up", *ABOVE), _row("down", *BELOW))
        if dependent
        else (_row("up", *SPAN), _row("down", *SPAN))
    )
    diff = {
        "a": "up",
        "b": "down",
        "point": 0.0003,
        "low": 0.0001,
        "high": 0.0005,
        "excludes_zero": True,
    }
    families = {"leg_major": _family(list(major), differences=[diff])}
    if insufficient:
        families["ranging"] = _family(
            [_row("ranging", *SPAN, insufficient=True), _row("not_ranging", *SPAN)]
        )
    return _read(families, stop_rule=True)


def _det(strong: tuple[str, ...] = (), insufficient: tuple[str, ...] = ()) -> dict:
    families = {}
    for name in ("sma200", "sma50", "channel100", "swing5"):
        rows = [_row("up/high", *(ABOVE if name in strong else SPAN)),
                _row("up/low", *SPAN), _row("down/high", *(BELOW if name in strong else SPAN)),
                _row("down/low", *SPAN, insufficient=name in insufficient)]  # fmt: skip
        if name in insufficient:
            rows = [{**r, "insufficient": True} for r in rows[1:]] + rows[:1]
        families[f"{name}/volatility"] = _family(rows)
    return _read(families)


def test_rated_well_needs_agreement_and_few_missed_flips():
    rated = rated_well(_card())
    assert rated["leg_major"] == ["sma200"] and rated["leg_minor"] == []
    assert rated["volatility"] == [] and rated["ranging"] == []
    assert rated_well(_card(missed=5, turns=16))["leg_major"] == []  # 31% missed
    assert rated_well(_card(vol=0.72))["volatility"] == ["sma200", "sma50", "channel100", "swing5"]


def test_regime_irrelevant_when_ground_truth_shows_no_dependence():
    out = compare(_gt(dependent=False), _det(strong=("sma200",)), _card())
    assert out["raw"]["conclusion"] == "regime_irrelevant"


def test_regime_detectable_under_a_well_rated_detector_with_dependence():
    out = compare(_gt(dependent=True), _det(strong=("sma200",)), _card())
    assert out["raw"]["conclusion"] == "regime_detectable"
    assert out["raw"]["matches"] == [{"ground_truth": "leg_major", "detector": "sma200/volatility"}]
    assert out["raw"]["strongest_scale"] == "major"


def test_dependence_under_a_poorly_rated_detector_is_not_detectable():
    out = compare(_gt(dependent=True), _det(strong=("swing5",)), _card())
    assert out["raw"]["conclusion"] == "unmatched"


def test_detected_too_late_when_every_detector_shows_no_dependence():
    out = compare(_gt(dependent=True), _det(), _card())
    assert out["raw"]["conclusion"] == "detected_too_late"


def test_not_too_late_when_a_detector_family_lacks_evidence():
    out = compare(_gt(dependent=True), _det(insufficient=("sma50",)), _card())
    assert out["raw"]["conclusion"] == "insufficient_evidence"


def test_ground_truth_without_evidence_concludes_nothing():
    out = compare(_gt(dependent=False, insufficient=True), _det(strong=("sma200",)), _card())
    assert out["raw"]["conclusion"] == "insufficient_evidence"
