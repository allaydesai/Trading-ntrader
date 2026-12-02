"""Phase 4 glue for ``run_regime_attribution(report_version=3)`` (design.md 5.8, D25-D26).

- **Drift comparator (Q15).** The run's mean position weight, when 5.6b's eligibility holds
  (the run trades the reference, unlevered and USD-quoted, every trade sized); otherwise the
  reason, so ``drift_not_edge`` reads ``unavailable`` instead of silently not firing.
- **Ground truth vs detectors (D26).** A ground-truth version 3 call may name a stored
  detector version 3 profile of the same runs and reference (``detector_report``). The
  conclusion reads that report's verdicts and the stored scorecard of the version pair. The
  detector report itself never reads hindsight; the ground-truth report that compares is
  stamped as every ground-truth report is.

Reads stored reports and scorecards only, never a label row.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from src.core.regimes.verdicts import compare
from src.db.models.regime import RegimeReport
from src.db.repositories.regime_repository_sync import SyncRegimeReportRepository
from src.mcp_server.analysis.regime_calendar import SCORECARD_VERSION
from src.mcp_server.errors import ToolFailure

#: Report versions that carry the phase 4 verdicts (4 adds the phase 5 multi-run block).
VERDICT_VERSIONS = (3, 4)
_FIX = (
    "Pass the report_id of run_regime_attribution(label_set='detector', report_version=3 "
    "or 4) for the same run_ids, benchmark_symbol and catalog, with label_set='ground_truth' "
    "and report_version=3 or 4."
)
DEFINITION = (
    "report_version 3 (design.md 5.8): fixed verdicts per deciding family, raw (90% "
    "intervals) and Holm-corrected (step-down over every sufficient bucket's mean and every "
    "trend family's direction-gate difference of the run under this label set, family-wise "
    "alpha 0.10; Holm-significant needs the raw rule too). reliable_loss_bucket: a "
    "sufficient bucket's interval below zero; no_regime_harm: >= 2 sufficient buckets, none "
    "below; fragile_concentration: total P&L > 0 and one sufficient bucket > 70% of it on "
    "< 30% of labelled days; differences_are_noise: >= 2 sufficient buckets, every pair of "
    "intervals overlapping; direction_gate_candidate: with- and counter-trend each >= "
    "min_trades closed trades, with-trend expectancy higher, 90% expectancy intervals apart; "
    "drift_not_edge: a sufficient bucket's annualised return > 0 and <= the run's mean "
    "position weight x its benchmark return (Q15). Exploratory results (the cross, paired "
    "differences) are leads, never verdicts. Detector reports add the panel: a verdict under "
    ">= 3 of the 4 trend definitions holds_across_definitions, else definition_dependent"
)


def _refuse(message: str) -> ToolFailure:
    return ToolFailure("invalid_detector_report", message, fix=_FIX)


def check_detector_report(
    detector_report: str | None, label_set: str, report_version: int
) -> UUID | None:
    """Parse the option and refuse it outside a ground-truth version 3 call."""
    if detector_report is None:
        return None
    if label_set != "ground_truth" or report_version not in VERDICT_VERSIONS:
        raise _refuse("detector_report compares a ground-truth version 3 or 4 profile only.")
    try:
        return UUID(detector_report)
    except ValueError:
        raise _refuse(f"'{detector_report}' is not a report id.") from None


#: Settings both profiles must share for their verdicts to be compared: the sufficiency
#: rule and the resamples the intervals and p-values come from.
_SHARED = ("min_days", "min_trades", "bootstrap_samples", "seed")
_WHERE = ("benchmark_symbol", "catalog")


def load_comparison(
    session: Session, key: UUID, given: dict[str, Any], run_ids: list[str], truth: Any
) -> dict[str, Any]:
    """The stored detector profile and the scorecard of its version pair with ``truth``
    (the ground-truth version read), refused unless they match this call: same runs,
    reference, catalog and ``_SHARED`` settings, and no declared robustness check."""
    reference, catalog = given["benchmark_symbol"], given["catalog"]
    reports = SyncRegimeReportRepository(session)
    row = reports.find_report(key)
    if row is None:
        raise _refuse(f"No regime report {key}.")
    result, stored = row.result or {}, row.params or {}
    differing = [k for k in _SHARED if stored.get(k) != given[k]]
    # the reference and catalog are matched below, so naming them is no robustness check
    declared = {k: v for k, v in (result.get("overrides") or {}).items() if k not in _WHERE}
    problems = [
        p for p, bad in (
            ("is not a profile", row.kind != "profile"),
            ("is not a detector profile", row.label_set != "detector"),
            ("is not report_version 3 or 4",
             result.get("report_version") not in VERDICT_VERSIONS),
            ("profiles other runs", sorted(map(str, row.run_ids)) != sorted(run_ids)),
            ("reads another reference or catalog",
             (result.get("reference"), result.get("catalog")) != (reference, catalog)),
            (f"was made with other {', '.join(differing)}", bool(differing)),
            (f"is a declared robustness check (its overrides: {declared})", bool(declared)),
        ) if bad
    ]  # fmt: skip
    if problems:
        raise _refuse(f"Report {key} {'; '.join(problems)}.")
    detector_id = int(row.calendar_version_ids[0]["version_id"])
    card = reports.latest_scorecard([truth.version.id, detector_id], SCORECARD_VERSION)
    if card is None:
        raise ToolFailure(
            "no_scorecard",
            f"No scorecard grades the detector version of report {key} against ground truth "
            f"v{truth.version.version}.",
            fix=f"Run build_regime_calendar(benchmark_symbol='{reference}', catalog='{catalog}')"
            " with these versions' definitions.",
        )
    return {"report": row, "card": card}


def _stale(card: RegimeReport, graded: dict[int, int]) -> bool:
    at = {int(e["version_id"]): int(e["build_no"]) for e in card.calendar_version_ids}
    return any(at.get(version) != build for version, build in graded.items())


def attach_comparison(
    runs: list[dict[str, Any]], found: dict[str, Any], truth_build: tuple[int, int]
) -> dict[str, Any]:
    """Each run's ground truth vs detector conclusion; the top-level record of what was read.
    ``truth_build`` is the ground-truth version id and build this report read."""
    row, card = found["report"], found["card"]
    by_run = {str(r["run_id"]): r for r in row.result["runs"]}
    for run in runs:
        run["comparison"] = compare(
            run["verdicts"], by_run[str(run["run_id"])]["verdicts"], card.result
        )
    detector = row.calendar_version_ids[0]
    graded = {truth_build[0]: truth_build[1]}
    graded[int(detector["version_id"])] = int(detector["build_no"])
    return {
        "detector_report": str(row.report_id),
        "detector_calendar": row.calendar_version_ids,
        "scorecard_report": str(card.report_id),
        "scorecard_graded": card.calendar_version_ids,
        # the card graded other builds than the two profiles read: reported, not refused
        "stale": _stale(card, graded),
    }
