"""Phase 6 glue: ``run_regime_filter_test`` (design.md section 7, D31-D35; tasks.md 6.3).

Reads one stored run, its trades and one **detector** calendar version as of one build,
runs the core test (``src.core.regimes.filter_test``) and stores the reading append-only in
``regime_reports`` as ``kind = filter_test``. Ground-truth labels are refused before
anything is read, and this module reads detector versions only: it never imports the
ground-truth module nor calls the repository's ground-truth reader, and it is named as
forbidden in ``tests/unit/governance/test_regime_ground_truth_boundary.py``.

A bucket that the first half does not confirm, or that has no day in the second half, is
filed (so every test run is on record) and then refused with ``bucket_not_confirmed`` or
``nothing_to_filter``. A pass is ``candidate``; it is ``rule`` once a stored pass of the
same bucket definition (strategy, family, bucket, mode, lag, catalog, detector definition
and settings) on another instrument, or on a second-half window that does not overlap this
one, is on record. A ``validation_only`` run is labelled so, is never promoted to ``rule``
and never corroborates another.
"""

import json
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import numpy as np

from src.core.regimes import filter_test as ft
from src.core.regimes.attribution import Calendar, daily_frame
from src.core.regimes.bootstrap import MEAN_BLOCK
from src.core.regimes.definition import build_definition, definition_hash, detector_keys
from src.db.models.regime import RegimeCalendarVersion, RegimeReport
from src.db.repositories.regime_repository_sync import (
    SyncRegimeReportRepository,
    SyncRegimeRepository,
)
from src.db.session_sync import get_sync_session
from src.mcp_server.analysis.regime_calendar import calendar_version_for, labels_hash, resolve_build
from src.mcp_server.analysis.sleeves import Sleeve, load_sleeves, load_trades
from src.mcp_server.errors import ToolFailure
from src.mcp_server.jsonable import to_jsonable
from src.services.provenance import REPO_ROOT, git_output

LABEL_SET = "detector"
DETECTOR_LAG = 1
VALIDATION_LABEL = "no qualifying bucket, run for validation only"
#: Every setting and its default; a non-default value is recorded under ``overrides``.
DEFAULTS: dict[str, Any] = {
    "mode": "half", "benchmark_symbol": "SPY", "catalog": "firstrate-etf", "lag_days": None,
    "min_days": 60, "min_trades": 20, "bootstrap_samples": 1000, "seed": 0,
    "calendar_version": None, "as_of_build": None,
}  # fmt: skip
#: Selectors, not settings: choosing the filter or a snapshot to rerun is no override.
_NOT_OVERRIDES = ("mode", "as_of_build")
DEFINITIONS = {
    "split": "the run's labelled days in date order; the first n // 2 are the first half",
    "confirmation": "the bucket's mean daily return over the first half, a stationary-"
    f"bootstrap 90% interval (mean block {MEAN_BLOCK}, the first-half timeline, seeded); "
    "confirmed only when the interval lies entirely below zero with min_days days and "
    "min_trades trades entered in the first half",
    "bucket": "a label bucket is the days labelled so (lag-aligned); counter_trend / "
    "with_trend are the days a position is held from a trade entered against / with the "
    "trend label in force on its entry day (the phase 4 direction test's alignment)",
    "filter": "the second half's bucket days' returns x 0.5 (half) or 0 (off); Sharpe is "
    "mean / sd (ddof 1) x sqrt(252); max drawdown is of the compounded curve from 1, a "
    "negative fraction (higher is shallower)",
    "baseline": "1,000 seeded random versions of the second half, each scaling exactly the "
    "filter's day count in non-overlapping runs of the first half's median spell length "
    "(rounded half up, minimum 1; only the last run shorter), placed uniformly",
    "pass": "the filtered Sharpe and max drawdown both strictly above the 95th percentile "
    "of the random versions'",
    "status": "bucket_not_confirmed, nothing_to_filter, fail, candidate (a pass), or rule (a "
    "pass with another instrument's or a non-overlapping period's pass of the same bucket "
    "definition, catalog and settings on record; validation_only runs never count)",
}


@dataclass(frozen=True)
class _Read:
    """The detector calendar snapshot the test reads."""

    version: RegimeCalendarVersion
    build: int
    calendar: Calendar
    labels_hash: str


def _check_label_set(label_set: str) -> None:
    if label_set == "ground_truth":
        raise ToolFailure(
            "ground_truth_refused",
            "The filter test never reads ground-truth labels: they are hindsight, not "
            "tradeable, and no filter may take them (hard rule).",
            fix="Use label_set='detector' (the default) and a detector bucket.",
        )
    if label_set != LABEL_SET:
        raise ToolFailure(
            "invalid_label_set", f"Unknown label_set '{label_set}'.", fix="Use 'detector'."
        )


def _check_settings(mode: str, lag_days: int | None, given: dict[str, Any]) -> int:
    if mode not in ft.SCALES:
        raise ToolFailure("invalid_mode", f"Unknown mode '{mode}'.", fix="Use 'half' or 'off'.")
    if given["min_days"] < 1 or given["min_trades"] < 0:
        raise ToolFailure(
            "invalid_minimum", "min_days must be ≥ 1 and min_trades ≥ 0.", fix="Use 60 and 20."
        )
    if not 100 <= given["bootstrap_samples"] <= 10_000:
        raise ToolFailure(
            "invalid_samples", "bootstrap_samples must be 100-10,000.", fix="Use 1000."
        )
    if given["seed"] < 0:
        raise ToolFailure("invalid_seed", "seed must be 0 or more.", fix="Use 0 (the default).")
    lag = DETECTOR_LAG if lag_days is None else lag_days
    if not 0 <= lag <= 20:
        raise ToolFailure("invalid_lag", "lag_days must be 0-20.", fix="Use 1 (the default).")
    return lag


def _read_detector(
    repo: SyncRegimeRepository, key: tuple[str, str], number: int | None, as_of: int | None
) -> _Read:
    version = calendar_version_for(repo, (*key, LABEL_SET), number)
    build = resolve_build(version, as_of)
    data_end = repo.build_data_end(version.id, build)
    assert data_end is not None, "every build has a history row"
    rows = [
        r for r in repo.detector_labels(version, as_of_build=build) if r.session_date <= data_end
    ]
    keys = detector_keys(version.definition)
    sessions, labels = [r.session_date for r in rows], [r.labels for r in rows]
    calendar = Calendar(LABEL_SET, sessions, labels, data_end, keys)
    return _Read(version, build, calendar, labels_hash(list(zip(sessions, labels))))


def _flags(sleeve: Sleeve, trades: list, read: _Read, chosen: tuple[str, str], lag: int):
    frame = daily_frame(sleeve.equity, float(sleeve.run.initial_capital))
    days = list(frame.index)
    try:
        flagged = ft.bucket_flags(days, read.calendar, trades, *chosen, lag=lag)
    except ValueError as refused:
        raise ToolFailure(
            "invalid_bucket",
            str(refused),
            fix="Name a detector family of this calendar (e.g. 'sma200/volatility') and one "
            "of its buckets, or 'counter_trend' / 'with_trend' for a trend family.",
        ) from None
    keep = flagged.labelled
    returns = frame["ret"].to_numpy(float)[keep]
    if not np.isfinite(returns).all():  # a zero (or missing) equity point before the day
        raise ToolFailure(
            "undefined_returns",
            f"Run {sleeve.run_id} has {int((~np.isfinite(returns)).sum())} labelled day(s) "
            "with an undefined daily return (a zero equity point before them).",
            fix="Filter-test a run whose stored equity stays positive (reproduce_run).",
        )
    picked = [d for d, k in zip(days, keep) if k]
    return picked, returns, flagged.flags[keep], flagged.entries


def _test(inputs: tuple, given: dict[str, Any]) -> dict[str, Any]:
    days, returns, flags, entries = inputs
    try:
        return ft.filter_test(
            days, returns, flags, entries, mode=given["mode"], min_days=given["min_days"],
            min_trades=given["min_trades"], bootstrap_samples=given["bootstrap_samples"],
            seed=given["seed"],
        )  # fmt: skip
    except ValueError as refused:  # split_by_date: fewer than two labelled days
        raise ToolFailure(
            "no_labelled_days",
            f"The run has too few days labelled by this calendar ({refused}).",
            fix="Use a calendar version (or build) that covers the run's dates: "
            "build_regime_calendar extends it, calendar_version pins another.",
        ) from None


def _settings(result: dict[str, Any]) -> dict[str, Any]:
    """The overrides a reading was made under, the reference aside: the instrument's own
    calendar is how a second instrument is read (design.md D34, Q21)."""
    return {k: v for k, v in (result.get("overrides") or {}).items() if k != "benchmark_symbol"}


def _overlaps(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return str(a["start"]) <= str(b["end"]) and str(b["start"]) <= str(a["end"])


def _corroborating(prior: list[RegimeReport], result: dict[str, Any]) -> list[str]:
    """Stored passes of the same bucket definition on another instrument or period."""
    same = ("bucket", "mode", "lag_days", "catalog")
    settings = _settings(result)
    found = []
    for row in prior:
        other = row.result
        if (
            other.get("status") not in ("candidate", "rule")
            or other.get("validation_only")
            or any(other.get(k) != result[k] for k in same)
            or _settings(other) != settings
            or other["calendar"][0]["definition_hash"] != result["calendar"][0]["definition_hash"]
            or other["run"]["strategy"] != result["run"]["strategy"]
        ):
            continue
        elsewhere = other["run"]["symbol"].upper() != result["run"]["symbol"].upper()
        if elsewhere or not _overlaps(other["split"]["second"], result["split"]["second"]):
            found.append(str(row.report_id))
    return found


def _params(given: dict[str, Any], read: _Read, lag: int) -> tuple[dict, dict]:
    overrides = {k: v for k, v in given.items() if k in DEFAULTS and v != DEFAULTS[k]}
    overrides = {k: v for k, v in overrides.items() if k not in _NOT_OVERRIDES}
    if read.version.definition_hash == definition_hash(build_definition(LABEL_SET)):
        overrides.pop("calendar_version", None)
    if given["lag_days"] == DETECTOR_LAG:
        overrides.pop("lag_days", None)
    return {**given, "lag_days": lag}, overrides


def _payload(sleeve: Sleeve, read: _Read, given: dict, lag: int, test: dict) -> dict[str, Any]:
    run = sleeve.run
    params, overrides = _params(given, read, lag)
    version = read.version
    stamp = {
        "version_id": version.id, "version": version.version, "build_no": read.build,
        "label_set": version.label_set, "input_revision": version.input_revision,
        "definition_hash": version.definition_hash, "data_end": read.calendar.data_end,
    }  # fmt: skip
    payload: dict[str, Any] = {
        "hindsight": False,
        "kind": "filter_test",
        "label_set": LABEL_SET,
        "lag_days": lag,
        "reference": version.reference,
        "catalog": version.catalog,
        "calendar": [stamp],
        "labels_hash": read.labels_hash,
        "params": params,
        "overrides": overrides,
        "declared_robustness_check": bool(overrides),
        "run": {
            "run_id": sleeve.run_id,
            "strategy": run.strategy_name,
            "symbol": run.instrument_symbol,
            "start": run.start_date,
            "end": run.end_date,
        },  # fmt: skip
        "bucket": {"family": given["family"], "bucket": given["bucket"]},
        "validation_only": given["validation_only"],
        **({"label": VALIDATION_LABEL} if given["validation_only"] else {}),
        **test,
        "limits": ft.LIMITS,
        "definitions": DEFINITIONS,
    }
    return to_jsonable(payload)


def run_regime_filter_test(
    run_id: str,
    family: str,
    bucket: str,
    mode: str = "half",
    label_set: str = "detector",
    benchmark_symbol: str = "SPY",
    catalog: str = "firstrate-etf",
    lag_days: int | None = None,
    min_days: int = 60,
    min_trades: int = 20,
    bootstrap_samples: int = 1000,
    seed: int = 0,
    calendar_version: int | None = None,
    as_of_build: int | None = None,
    validation_only: bool = False,
) -> dict[str, Any]:
    """Test a detector-bucket filter on one stored run against random removal; store it."""
    _check_label_set(label_set)  # before any read: ground truth never reaches a filter
    reference = benchmark_symbol.strip().upper()
    given = {
        "run_id": run_id, "family": family, "bucket": bucket, "mode": mode,
        "benchmark_symbol": reference, "catalog": catalog, "lag_days": lag_days,
        "min_days": min_days, "min_trades": min_trades, "bootstrap_samples": bootstrap_samples,
        "seed": seed, "calendar_version": calendar_version, "as_of_build": as_of_build,
        "validation_only": bool(validation_only),
    }  # fmt: skip
    lag = _check_settings(mode, lag_days, given)
    with get_sync_session() as session:
        [sleeve] = load_sleeves(session, [run_id], minimum=1, maximum=1)
        trades = load_trades(session, sleeve)
        read = _read_detector(
            SyncRegimeRepository(session), (reference, catalog), calendar_version, as_of_build
        )
        prior = SyncRegimeReportRepository(session).filter_tests()
    test = _test(_flags(sleeve, trades, read, (family, bucket), lag), given)
    payload = _payload(sleeve, read, given, lag, test)
    passed = payload["passed"] and not given["validation_only"]
    found = _corroborating(prior, payload) if passed else []
    payload["corroborated_by"] = found
    if found:
        payload["status"] = ft.status(True, corroborated=True)
    stored = _store(payload, read, sleeve.run_id)
    if payload["status"] == "nothing_to_filter":
        raise ToolFailure(
            "nothing_to_filter",
            f"{family} {bucket} has no day in the second half of the labelled days, so there "
            "is nothing to scale; no baseline was drawn.",
            fix="Pick a bucket the run is in during the second half. The refusal is filed "
            "(details.report_id).",
            details={"report_id": stored["report_id"]},
        )
    if payload["status"] == "bucket_not_confirmed":
        confirmation = payload["confirmation"]
        raise ToolFailure(
            "bucket_not_confirmed",
            f"{family} {bucket} is not confirmed in the first half of the labelled days "
            f"({confirmation['reason']}: 90% interval [{confirmation['ci_low']}, "
            f"{confirmation['ci_high']}], {confirmation['flagged_days']} days, "
            f"{confirmation['trades_entered']} trades); no baseline was drawn.",
            fix="Only a bucket whose first-half interval lies entirely below zero can be "
            "filter-tested. The refusal is filed (details.report_id).",
            details={"report_id": stored["report_id"], "confirmation": confirmation},
        )
    return stored


def _store(payload: dict[str, Any], read: _Read, run_id: str) -> dict[str, Any]:
    report_id = uuid4()
    row = RegimeReport(
        report_id=report_id,
        kind="filter_test",
        run_ids=[run_id],
        calendar_version_ids=[{"version_id": read.version.id, "build_no": read.build}],
        labels_hash=read.labels_hash,
        label_set=LABEL_SET,
        hindsight=False,
        params={**payload["params"], "overrides": payload["overrides"]},
        result=payload,
        git_commit=git_output(REPO_ROOT, "rev-parse", "HEAD"),
    )
    with get_sync_session() as session:
        SyncRegimeReportRepository(session).add_report(row)
    return {"report_id": str(report_id), **payload}


def _number(value: Any) -> str:
    if value is None:
        return "–"
    return f"{value:,.4g}" if isinstance(value, float) else str(value)


def render_filter_markdown(report: dict[str, Any]) -> str:
    """A stored filter test as a vault note."""
    lines = [f"> **{report['label']}**", ""] if report.get("label") else []
    chosen, run = report["bucket"], report["run"]
    confirmation = report["confirmation"]
    lines += [
        f"# Regime filter test {report['report_id']}",
        "",
        f"- run: {run['strategy']} {run['symbol']} `{run['run_id']}` ({run['start']} → "
        f"{run['end']})",
        f"- bucket: `{chosen['family']}` **{chosen['bucket']}**, mode {report['mode']} "
        f"(x{report['scale']}), detector labels, lag_days {report['lag_days']}",
        *[
            f"- calendar version {c['version']} (id {c['version_id']}), build {c['build_no']}, "
            f"data_end {c['data_end']}, definition `{c['definition_hash'][:12]}`"
            for c in report["calendar"]
        ],
        f"- reference: {report['reference']} ({report['catalog']}), labels_hash "
        f"`{report['labels_hash']}`",
        f"- overrides: {json.dumps(report['overrides']) if report['overrides'] else 'none'}"
        + (" (declared robustness check)" if report.get("declared_robustness_check") else ""),
        f"- status: **{report['status']}**",
        "",
        f"First half {report['split']['first']['start']} → {report['split']['first']['end']}: "
        f"mean daily return {_number(confirmation['mean_daily_return'])}, 90% interval "
        f"[{_number(confirmation['ci_low'])}, {_number(confirmation['ci_high'])}], "
        f"{confirmation['flagged_days']} days, {confirmation['trades_entered']} trades: "
        f"{'confirmed' if confirmation['confirmed'] else 'not confirmed'}"
        f"{'' if confirmation['confirmed'] else ' (' + str(confirmation['reason']) + ')'}.",
        "",
    ]
    lines += _baseline_lines(report)
    lines += [f"Limits: {report['limits']}", ""]
    return "\n".join(lines) + "\n"


def _baseline_lines(report: dict[str, Any]) -> list[str]:
    second, baseline = report["second_half"], report["baseline"]
    if baseline is None:
        why = {"nothing_to_filter": "no bucket day in the second half"}.get(
            report["status"], "the bucket was not confirmed"
        )
        return [f"No baseline was drawn ({why}).", ""]
    split = report["split"]["second"]
    cells = [
        ("Unfiltered", second["unfiltered"]["sharpe"], second["unfiltered"]["max_drawdown"]),
        ("Filtered", second["filtered"]["sharpe"], second["filtered"]["max_drawdown"]),
        (f"Random, {baseline['percentile']}th percentile", baseline["sharpe_p95"],
         baseline["max_drawdown_p95"]),
    ]  # fmt: skip
    runs = ", ".join(str(n) for n in second["runs"])
    lines = [
        f"Second half {split['start']} → {split['end']}: {second['flagged_days']} flagged days; "
        f"each of {baseline['removals']} random versions (seed {baseline['seed']}) scales as "
        f"many in runs of {runs} (median first-half spell, "
        f"{report['spells']['run_length']} days).",
        "",
        "| Second half | Sharpe | Max drawdown |",
        "|---|---|---|",
        *[f"| {name} | {_number(s)} | {_number(d)} |" for name, s, d in cells],
        "",
        f"Beats the 95th percentile: Sharpe {report['beats']['sharpe']}, max drawdown "
        f"{report['beats']['max_drawdown']}; passed {report['passed']}. "
        f"Corroborated by: {', '.join(report.get('corroborated_by') or []) or 'none'}.",
        "",
    ]
    return lines
