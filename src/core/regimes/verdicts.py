"""Fixed verdicts of a regime profile (phase 4; design.md 5.8, D21-D26).

The source spec's "Reading the results" tables, written before any result existed, as rule
codes. Pure: reads a ``report_version=3`` profile's families, never a label. Each code names
the bucket and the numbers that triggered it. Insufficient buckets (design.md 5.4) are never
cited, and exploratory families (the data-picked ``cross``, Q16) get no verdict.

Per family (``reading``):

- ``reliable_loss_bucket``: a sufficient bucket's interval lies entirely below zero.
- ``no_regime_harm``: two or more sufficient buckets and none of them is a loss bucket.
- ``fragile_concentration``: the run made money and one sufficient bucket holds more than
  ``CONCENTRATION_PNL_SHARE`` of it on less than ``CONCENTRATION_TIME_SHARE`` of the days.
- ``differences_are_noise``: two or more sufficient buckets and every pair of intervals
  overlaps.
- ``direction_gate_candidate`` (trend families): with-trend and counter-trend each hold
  ``min_trades`` closed trades, with-trend expectancy is higher and the two intervals do not
  overlap. Unclassified trades never count.
- ``drift_not_edge``: a sufficient bucket's profit (a positive annualised return) is no more
  than the run's average position weight times the bucket's benchmark return (Q15).

**Multiplicity (D21).** Every verdict is reported ``raw`` (the 90% rules above) and ``holm``:
Holm's step-down correction over one test set per run and label set, at family-wise
``FAMILY_ALPHA`` (0.10, the study's 90% convention). The tests are each sufficient bucket of
each deciding family (mean daily return = 0, its stationary-bootstrap p-value) and each trend
family's direction-gate difference. A test is Holm-significant when its adjusted p-value is
at most alpha **and** its raw rule holds, so Holm is never looser than raw, and Holm only
withholds findings: ``no_regime_harm`` under Holm needs no raw loss bucket either, and a raw
``strong_dependence`` Holm does not confirm is ``insufficient_evidence`` (never "no
dependence", Q12). The rules that test no null hypothesis (concentration, noise, drift) read
the same under both.

Several runs (``uncovered_regimes``, phase 5): ``uncovered_regime`` when at least
``UNCOVERED_MIN_RUNS`` runs each have a ``reliable_loss_bucket`` in the same family and
bucket, read raw and Holm like the codes it reads.

Panel (``panel``): one row per trend definition; a verdict reached under at least
``HOLDS_ACROSS_MIN`` of the four ``holds_across_definitions``, otherwise it is
``definition_dependent``. Ground truth against detectors (``compare``):
``regime_irrelevant``, ``regime_detectable``, ``detected_too_late``, or no conclusion.

The thresholds are constants, never tool parameters: they exist to stop the reading from
shifting after the numbers are in.
"""

from itertools import combinations
from typing import Any

from src.core.regimes.bootstrap import EXPLORATORY_FAMILIES, stop_rule_reading
from src.core.regimes.definition import SCALES, TREND_DETECTORS, VOLATILITY

#: Family-wise error rate of the Holm correction: the 90% interval convention.
FAMILY_ALPHA = 0.10
#: "More than 70% of profit comes from a bucket with under 30% of the time."
CONCENTRATION_PNL_SHARE = 0.70
CONCENTRATION_TIME_SHARE = 0.30
#: "A verdict holds under at least three of the four trend definitions."
HOLDS_ACROSS_MIN = 3
PANEL_DEFINITIONS = TREND_DETECTORS
#: "A detector the scorecard rates well at that scale" (D24, Q18): agreement and the share of
#: graded turns it missed. Agreement alone would rate a detector that never flips.
WELL_RATED_AGREEMENT = 0.70
WELL_RATED_MAX_MISSED = 0.25
MODES = ("raw", "holm")
#: ``uncovered_regime`` (phase 5): this many runs losing reliably in one bucket.
UNCOVERED_MIN_RUNS = 2


def holm(p_values: dict[str, float], alpha: float = FAMILY_ALPHA) -> dict[str, dict[str, Any]]:
    """Holm's step-down adjusted p-values (monotone) and which hypotheses are rejected."""
    order = sorted(p_values, key=lambda key: (p_values[key], key))
    out: dict[str, dict[str, Any]] = {}
    running = 0.0
    for i, key in enumerate(order):
        running = min(1.0, max(running, (len(order) - i) * p_values[key]))
        out[key] = {"p_value": p_values[key], "p_holm": running, "rejected": running <= alpha}
    return out


def _sufficient(family: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in family["rows"] if not r["insufficient"] and r["ci_low"] is not None]


def _side(row: dict[str, Any]) -> str | None:
    if row["ci_high"] < 0:
        return "below"
    return "above" if row["ci_low"] > 0 else None


def _groups(family: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {g["group"]: g for g in family.get("alignment", [])}


def _gate_holds(family: dict[str, Any], min_trades: int) -> bool:
    """The spec's raw direction-gate rule: higher with-trend expectancy, intervals apart."""
    groups = _groups(family)
    with_, counter = groups.get("with_trend"), groups.get("counter_trend")
    if not with_ or not counter or min(with_["trades"], counter["trades"]) < min_trades:
        return False
    low, high = with_.get("expectancy_ci_low"), counter.get("expectancy_ci_high")
    ahead, behind = with_["expectancy"], counter["expectancy"]
    if low is None or high is None or ahead is None or behind is None:
        return False
    return bool(ahead > behind and low > high)


def _tests(families: dict[str, Any], deciding: list[str], min_trades: int) -> dict[str, dict]:
    """Every hypothesis of the run's deciding families, raw and Holm-adjusted."""
    tests: dict[str, dict[str, Any]] = {}
    for name in deciding:
        family = families[name]
        for row in _sufficient(family):
            if row.get("p_value") is not None:
                side = _side(row)
                tests[f"{name}:{row['bucket']}"] = {
                    "family": name, "kind": "bucket_mean", "bucket": row["bucket"],
                    "p_value": row["p_value"], "side": side, "raw": side is not None,
                }  # fmt: skip
        gate = family.get("direction_test") or {}
        groups = _groups(family)
        counts = [groups.get(g, {}).get("trades", 0) for g in ("with_trend", "counter_trend")]
        if gate.get("p_value") is not None and min(counts) >= min_trades:
            tests[f"{name}:direction_gate"] = {
                "family": name, "kind": "direction_gate", "p_value": gate["p_value"],
                "raw": _gate_holds(family, min_trades),
            }  # fmt: skip
    adjusted = holm({key: t["p_value"] for key, t in tests.items()})
    for key, test in tests.items():
        test |= {"p_holm": adjusted[key]["p_holm"]}
        test["holm"] = test["raw"] and adjusted[key]["rejected"]
    return tests


def _bucket_code(code: str, row: dict[str, Any], **extra: Any) -> dict[str, Any]:
    numbers = {k: row.get(k) for k in ("ci_low", "ci_high", "p_value", "days", "trades_entered")}
    return {"code": code, "bucket": row["bucket"], **numbers, **extra}


def _concentration(family: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict]:
    if not family["total"]["pnl"] > 0:
        return []
    return [
        _bucket_code(
            "fragile_concentration", r, pnl_share=r["pnl_share"], time_share=r["time_share"]
        )  # fmt: skip
        for r in rows
        if r["pnl_share"] is not None
        and r["time_share"] is not None
        and r["pnl_share"] > CONCENTRATION_PNL_SHARE
        and r["time_share"] < CONCENTRATION_TIME_SHARE
    ]


def _noise(rows: list[dict[str, Any]]) -> list[dict]:
    apart = [
        (a["bucket"], b["bucket"])
        for a, b in combinations(rows, 2)
        if a["ci_high"] < b["ci_low"] or b["ci_high"] < a["ci_low"]
    ]
    if len(rows) < 2 or apart:
        return []
    return [{"code": "differences_are_noise", "buckets": [r["bucket"] for r in rows]}]


def _drift(rows: list[dict[str, Any]], weight: float | None) -> list[dict]:
    out = []
    for row in rows if weight is not None else []:
        # "the profit in that bucket is market drift": a losing bucket has none to discount
        if row["ann_return"] is None or row["benchmark_ann_return"] is None:
            continue
        if not row["ann_return"] > 0:
            continue
        comparator = weight * row["benchmark_ann_return"]
        if row["ann_return"] <= comparator:
            out.append(_bucket_code("drift_not_edge", row, ann_return=row["ann_return"],
                                    comparator=round(comparator, 6)))  # fmt: skip
    return out


def _gate_code(family: dict[str, Any], test: dict[str, Any]) -> dict[str, Any]:
    groups = _groups(family)
    keys = ("trades", "expectancy", "expectancy_ci_low", "expectancy_ci_high")
    side = {g: {k: groups[g].get(k) for k in keys} for g in ("with_trend", "counter_trend")}
    gate = family["direction_test"]
    difference = {k: gate.get(k) for k in ("point", "low", "high")}
    return {"code": "direction_gate_candidate", **side, "difference": difference,
            "p_value": test["p_value"], "p_holm": test["p_holm"]}  # fmt: skip


def _sides(name: str, tests: dict[str, dict], mode: str) -> dict[str, str]:
    """Each bucket's significant side (``below`` / ``above``) under ``mode``."""
    return {
        t["bucket"]: t["side"]
        for t in tests.values()
        if t["family"] == name and t["kind"] == "bucket_mean" and t[mode]
    }


def _family_reading(
    name: str, family: dict[str, Any], tests: dict[str, dict], mode: str, weight: float | None
) -> dict[str, Any]:
    """One family's codes and outcome under ``mode``. Holm only withholds findings: a claim
    of absence (``no_regime_harm``, ``no_dependence``) needs the raw reading to agree, and a
    raw dependence Holm cannot confirm is ``insufficient_evidence`` (Q12), never "none"."""
    rows = _sufficient(family)
    significant, raw = _sides(name, tests, mode), _sides(name, tests, "raw")
    below = [r for r in rows if significant.get(r["bucket"]) == "below"]
    above = [r for r in rows if significant.get(r["bucket"]) == "above"]
    raw_below = any(raw.get(r["bucket"]) == "below" for r in rows)
    raw_strong = raw_below and any(raw.get(r["bucket"]) == "above" for r in rows)
    codes = [_bucket_code("reliable_loss_bucket", r) for r in below]
    if len(rows) >= 2 and not below and not raw_below:
        codes.append({"code": "no_regime_harm", "buckets": [r["bucket"] for r in rows]})
    codes += _concentration(family, rows) + _noise(rows)
    gate = tests.get(f"{name}:direction_gate")
    if gate and gate[mode]:
        codes.append(_gate_code(family, gate))
    codes += _drift(rows, weight)
    if len(rows) < 2:
        outcome = "insufficient_evidence"
    elif below and above:
        outcome = "strong_dependence"
    else:
        outcome = "insufficient_evidence" if raw_strong else "no_dependence"
    return {"outcome": outcome, "codes": codes}


def _leads(families: dict[str, Any], deciding: list[str]) -> list[dict[str, Any]]:
    """Results no fixed rule reads (D22): listed, labelled exploratory, never counted."""
    leads = [
        {
            "family": name,
            "pair": f"{d['a']} − {d['b']}",
            "point": d["point"],
            "low": d["low"],
            "high": d["high"],
            "exploratory": True,
            "note": "paired difference interval excludes zero; no fixed rule reads it, so it is "
            "a lead, never a verdict",
        }  # fmt: skip
        for name in deciding
        for d in families[name].get("differences", [])
        if d.get("excludes_zero")
    ]
    leads += [
        {"family": name, "scale": family.get("scale"), "outcome": family["outcome"]["outcome"],
         "exploratory": True, "note": "scale picked from the data (Q16): a lead, no verdict"}
        for name, family in families.items()
        if name in EXPLORATORY_FAMILIES
    ]  # fmt: skip
    return leads


def reading(
    families: dict[str, Any],
    *,
    min_trades: int,
    mean_weight: float | None,
    weight_note: str | None = None,
    stop_rule: bool = False,
) -> dict[str, Any]:
    """Every deciding family's verdicts, raw and Holm, the test set, and the leads."""
    deciding = [name for name in families if name not in EXPLORATORY_FAMILIES]
    tests = _tests(families, deciding, min_trades)
    readings = {
        name: {
            "difference": (families[name].get("differences") or [None])[0],
            **{
                mode: _family_reading(name, families[name], tests, mode, mean_weight)
                for mode in MODES
            },
        }  # fmt: skip
        for name in deciding
    }
    comparator: dict[str, Any] = {"mean_position_weight": mean_weight}
    if mean_weight is None:
        comparator["unavailable"] = weight_note or "no position weight was given"
    out: dict[str, Any] = {
        "alpha": FAMILY_ALPHA,
        "correction": "holm",
        "tests": [{"id": key, **test} for key, test in sorted(tests.items())],
        "families": readings,
        "excluded": [name for name in families if name in EXPLORATORY_FAMILIES],
        "leads": _leads(families, deciding),
        "drift_comparator": comparator,
    }
    if stop_rule:
        out["stop_rule"] = {mode: _stop_rule(families, readings, deciding, mode) for mode in MODES}
    return out


def _stop_rule(
    families: dict[str, Any], readings: dict[str, Any], deciding: list[str], mode: str
) -> dict[str, Any]:
    view = {n: {"outcome": {"outcome": readings[n][mode]["outcome"]}} for n in deciding}
    view |= {n: f for n, f in families.items() if n in EXPLORATORY_FAMILIES}
    return stop_rule_reading(view, deciding)


def verdict_key(code: dict[str, Any]) -> str:
    """A verdict as the panel compares it: its code, with its bucket when it names one."""
    return f"{code['code']}:{code['bucket']}" if "bucket" in code else code["code"]


def _verdict_keys(family_reading: dict[str, Any]) -> list[str]:
    keys = [f"outcome:{family_reading['outcome']}"]
    keys += [verdict_key(code) for code in family_reading["codes"]]
    return list(dict.fromkeys(keys))


def panel(verdicts: dict[str, Any]) -> dict[str, Any]:
    """One row per trend definition with the verdicts reached under it, and which verdicts
    hold across definitions (a definition the calendar lacks reaches none)."""
    rows = []
    for definition in PANEL_DEFINITIONS:
        name = next((n for n in verdicts["families"] if n.partition("/")[0] == definition), None)
        found = verdicts["families"].get(name) if name else None
        row: dict[str, Any] = {"definition": definition, "family": name, "available": bool(found)}
        for mode in MODES:
            row[mode] = (
                {"outcome": found[mode]["outcome"], "verdicts": _verdict_keys(found[mode])}
                if found
                else None
            )
        rows.append(row)
    return {
        "rows": rows,
        "across": {mode: _across(rows, mode) for mode in MODES},
        "min_definitions": HOLDS_ACROSS_MIN,
        "definitions": len(PANEL_DEFINITIONS),
    }


def _across(rows: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    reached: dict[str, list[str]] = {}
    for row in rows:
        for key in row[mode]["verdicts"] if row[mode] else []:
            reached.setdefault(key, []).append(row["definition"])
    return [
        {
            "verdict": key,
            "definitions": names,
            "count": len(names),
            "code": "holds_across_definitions"
            if len(names) >= HOLDS_ACROSS_MIN
            else "definition_dependent",
        }  # fmt: skip
        for key, names in sorted(reached.items())
    ]


def _well(grade: dict[str, Any] | None) -> bool:
    if not grade or grade.get("agreement") is None or not grade.get("turns"):
        return False
    missed = grade["missed_flips"] / grade["turns"]
    return grade["agreement"] >= WELL_RATED_AGREEMENT and missed <= WELL_RATED_MAX_MISSED


def rated_well(card: dict[str, Any]) -> dict[str, list[str]]:
    """Per ground-truth family, the trend detectors whose families can show it (D24)."""
    trend = card.get("trend") or {}
    present = [d for d in TREND_DETECTORS if d in trend]
    out = {
        f"leg_{scale}": [d for d in present if _well(trend[d]["scales"].get(scale))]
        for scale in SCALES
    }
    volatility = (card.get("volatility") or {}).get("agreement")
    out[VOLATILITY] = present if (volatility or 0) >= WELL_RATED_AGREEMENT else []
    out["ranging"] = []  # no ranging detector exists
    return out


def compare(
    ground_truth: dict[str, Any], detector: dict[str, Any], card: dict[str, Any]
) -> dict[str, Any]:
    """The spec's ground truth vs detector table for one run, raw and Holm."""
    rated = rated_well(card)
    out: dict[str, Any] = {
        "rated_well": rated,
        "thresholds": {"agreement": WELL_RATED_AGREEMENT, "max_missed": WELL_RATED_MAX_MISSED},
    }
    return out | {mode: _conclusion(ground_truth, detector, rated, mode) for mode in MODES}


def _conclusion(
    truth: dict[str, Any], detector: dict[str, Any], rated: dict[str, list[str]], mode: str
) -> dict[str, Any]:
    stop = truth["stop_rule"][mode]["verdict"]
    dependent = [
        n for n, r in truth["families"].items() if r[mode]["outcome"] == "strong_dependence"
    ]
    outcomes = {n: r[mode]["outcome"] for n, r in detector["families"].items()}
    strong = [n for n, o in outcomes.items() if o == "strong_dependence"]
    matches = [
        {"ground_truth": f, "detector": n}
        for f in dependent
        for n in strong
        if n.partition("/")[0] in rated.get(f, [])
    ]
    if stop == "no_dependence":
        conclusion = "regime_irrelevant"
    elif stop != "dependence":
        conclusion = "insufficient_evidence"
    elif matches:
        conclusion = "regime_detectable"
    elif strong:
        conclusion = "unmatched"
    elif outcomes and all(o == "no_dependence" for o in outcomes.values()):
        conclusion = "detected_too_late"
    else:
        conclusion = "insufficient_evidence"
    return {
        "conclusion": conclusion,
        "ground_truth_verdict": stop,
        "dependent_families": dependent,
        "detector_outcomes": outcomes,
        "matches": matches,
        "strongest_scale": _strongest(truth, dependent),
    }


def _strongest(truth: dict[str, Any], dependent: list[str]) -> str | None:
    """The dependent wave scale with the widest |up − down| mean daily difference."""
    gaps = {
        name.removeprefix("leg_"): abs(truth["families"][name]["difference"]["point"])
        for name in dependent
        if name.startswith("leg_")
        and (truth["families"][name].get("difference") or {}).get("point") is not None
    }
    return max(gaps, key=lambda scale: gaps[scale]) if gaps else None


def uncovered_regimes(verdicts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The spec's "two strategies lose in the same bucket" over each run's version 3
    verdicts: every (family, bucket) some run loses reliably in, with the losing runs per
    mode, and ``uncovered_regime`` per mode where at least ``UNCOVERED_MIN_RUNS`` do."""
    losses: dict[tuple[str, str], dict[str, list[str]]] = {}
    for run_id, verdict in verdicts.items():
        for family, found in (verdict.get("families") or {}).items():
            for mode in MODES:
                for code in found[mode]["codes"]:
                    if code["code"] == "reliable_loss_bucket":
                        key = (family, code["bucket"])
                        losses.setdefault(key, {m: [] for m in MODES})[mode].append(run_id)
    codes = {
        mode: [
            {"code": "uncovered_regime", "family": family, "bucket": bucket, "runs": runs[mode]}
            for (family, bucket), runs in losses.items()
            if len(runs[mode]) >= UNCOVERED_MIN_RUNS
        ]
        for mode in MODES
    }
    found = [{"family": f, "bucket": b, "runs": runs} for (f, b), runs in losses.items()]
    return {"verdicts": codes, "losses": found}
