"""Phase 5 glue: ``run_regime_attribution`` given two or more runs (design.md 6).

Every report version keeps the phase 2 correlation (overall and per bucket, on shared days).
``report_version=4`` adds ``multi_run``: the shared window, the equal-risk combination
profiled as one more column, ``uncovered_regime`` and each run's loss buckets with the
combination's row there (``src.core.regimes.attribution.multi_run``). Versions 1-3 are
unchanged, so their stored reports reproduce.
"""

from typing import Any

import pandas as pd

from src.core.regimes.attribution import (
    MULTI_RUN_VERSION,
    WEIGHTS_NOTE,
    Calendar,
    TradeRecord,
    multi_run,
    run_correlations,
)

DEFINITIONS = {
    "combination": f"{WEIGHTS_NOTE} Profiled per deciding family on the shared days like a "
    "run (stationary-bootstrap 90% interval and p-value per bucket); a bucket is insufficient "
    "under min_days shared days or under min_trades trades entered by all runs together on "
    "shared days. "
    "It has no dollar P&L, exposure or drift columns, and no cross (the cross's scale is "
    "picked per run, Q16). null with insufficient: true and a reason when it is undefined: "
    "zero_volatility (naming the runs), undefined_returns (a run with a NaN or infinite daily "
    "return, named) or too_few_shared_days. quiet_runs names runs with "
    "under a tenth of the most volatile run's sd, which the 1/sd weights let dominate",
    "uncovered_regime": "two or more runs each have a reliable_loss_bucket in the same "
    "family and bucket, read raw and Holm separately (each run's own Holm set). "
    "loss_buckets lists every bucket a run loses reliably in, the losing runs per mode and "
    "the combination's row there (reliable_loss: its interval lies entirely below zero)",
}


def multi_run_payload(
    frames: dict[str, pd.DataFrame],
    runs: list[dict[str, Any]],
    trades: dict[str, list[TradeRecord]],
    calendar: Calendar,
    params: dict[str, Any],
) -> dict[str, Any]:
    """The payload keys a report of two or more runs adds: ``correlation`` always, and
    ``multi_run`` from ``report_version=4``."""
    lag, min_days = params["lag_days"], params["min_days"]
    out: dict[str, Any] = {
        "correlation": run_correlations(frames, calendar, lag=lag, min_days=min_days)
    }
    if params.get("report_version") != MULTI_RUN_VERSION:  # absent: the default, version 1
        return out
    out["multi_run"] = multi_run(
        frames, calendar, trades=trades,
        verdicts={str(run["run_id"]): run["verdicts"] for run in runs},
        lag=lag, min_days=min_days, min_trades=params["min_trades"],
        samples=params["bootstrap_samples"], seed=params["seed"],
    )  # fmt: skip
    return out
