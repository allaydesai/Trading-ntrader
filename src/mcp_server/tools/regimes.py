"""Regime tools: build the stored calendar, read its labels (phase 1), profile runs (phase 2),
test a detector-bucket filter against random removal (phase 6).

Labels are computed only by ``build_regime_calendar`` and only ever read by date
afterwards. Ground-truth output is hindsight: it carries ``hindsight: true`` and
``stamp: "hindsight, not tradeable"``, and no strategy, config, sweep or filter takes it.
"""

from datetime import date
from typing import Any

from mcp.server import MCPServer

from src.mcp_server.analysis import regime_calendar, regime_filter, regime_reports
from src.mcp_server.context import ServerContext
from src.mcp_server.tools import call

TOOL_NAMES = (
    "build_regime_calendar",
    "get_regime_labels",
    "get_regime_scorecard",
    "run_regime_attribution",
    "run_regime_filter_test",
)


def register(server: MCPServer, ctx: ServerContext) -> None:
    """Add the regime calendar tools to ``server``."""

    @server.tool()
    async def build_regime_calendar(
        benchmark_symbol: str = "SPY",
        catalog: str = "firstrate-etf",
        definition_overrides: dict[str, dict[str, Any]] | None = None,
        new_revision: bool = False,
        revision_reason: str | None = None,
        revision_note: str | None = None,
    ) -> dict[str, Any]:
        """Create or extend the reference's stored regime calendar from its daily bars.

        Two versions, one per label set: ground_truth (hindsight wave legs at 3/6/12 x
        ATR20, centred ranging and volatility) and detector (past data only, a shared
        272-session warm-up: sma200, sma50, channel100, swing5 and volatility; detector
        version 1 was sma200 alone, reached with {"detector": {"sma50": null,
        "channel100": null, "swing5": null, "volatility": null}}). Whenever a version
        changes (or the pair has no scorecard yet) the build grades the detectors against
        the ground truth and stores it (get_regime_scorecard). Same definition again:
        verifies the stored bars' hashes,
        appends new sessions, fills ground-truth values that became final; nothing stored
        changes. definition_overrides (keyed 'ground_truth' / 'detector', e.g.
        {"detector": {"sma200": {"window": 150}}}) is a new version, a declared robustness
        check. Changed past bars refuse with reference_bars_changed; new_revision=true with
        revision_reason ('reference_bars_changed' or 'median_recut') relabels them as a new
        input revision. Returns each version's number, build, data range and rows added.
        """
        return await call(
            regime_calendar.build_regime_calendar,
            benchmark_symbol,
            catalog,
            definition_overrides,
            new_revision,
            revision_reason,
            revision_note,
        )

    @server.tool()
    async def get_regime_labels(
        benchmark_symbol: str = "SPY",
        catalog: str = "firstrate-etf",
        label_set: str = "detector",
        start: date | None = None,
        end: date | None = None,
        version: int | None = None,
        as_of_build: int | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Stored regime labels by session date, oldest first, optionally as of an earlier
        build; next_start pages on. Without `version` it reads the newest revision of the
        DEFAULT definition, not the highest version number: pass `version` to read an
        override (a declared robustness check). label_set
        'ground_truth' is hindsight: the payload carries hindsight: true and the stamp
        "hindsight, not tradeable"; never use it to trade or filter.
        """
        return await call(
            regime_calendar.get_regime_labels,
            benchmark_symbol,
            catalog,
            label_set,
            start,
            end,
            version,
            as_of_build,
            limit,
        )

    @server.tool()
    async def get_regime_scorecard(
        benchmark_symbol: str = "SPY",
        catalog: str = "firstrate-etf",
        ground_truth_version: int | None = None,
        detector_version: int | None = None,
    ) -> dict[str, Any]:
        """The stored detector scorecard of one calendar version pair (default: each label
        set's default-definition version), as build_regime_calendar computed it; computes
        nothing. Each trend detector (sma200, sma50, channel100, swing5) is graded with its
        lag-1 label against each ground-truth wave scale (minor, intermediate, major):
        agreement on days where both labels exist, median lag in sessions at ground-truth
        turns, missed flips, and flips per year; volatility is graded on agreement only.
        The payload names the versions and builds it read (calendar) and their
        labels_hash. It reads ground truth: hindsight: true and stamp "hindsight, not
        tradeable". Refuses no_scorecard (with a fix) when no build graded that pair.
        """
        return await call(
            regime_calendar.get_regime_scorecard,
            benchmark_symbol,
            catalog,
            ground_truth_version,
            detector_version,
        )

    @server.tool()
    async def run_regime_attribution(
        run_ids: list[str],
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
        drift_scaling: str = "side",
        report_version: int = 1,
        detector_report: str | None = None,
    ) -> dict[str, Any]:
        """Profile 1-10 stored runs by regime against the stored calendar; stores the report.

        Daily view per label family (ground_truth: leg_minor/intermediate/major up vs down,
        ranging, volatility, and the widest-gap scale x volatility as 'cross'; detector:
        sma200): days, time share, P&L and share, annualised return and volatility, Sharpe,
        worst day, a 90% stationary-bootstrap interval on the mean daily return (mean block
        10 days, seeded), exposure, the reference's return and the drift it explains, trades
        entered and an insufficient flag (< min_days days or < min_trades trades). Each
        family has an outcome: strong_dependence, no_dependence or insufficient_evidence.
        Plus a trade view (closed trades by entry-day label), with/counter-trend alignment
        and, for 2+ runs, correlation overall and per bucket. Every family's rows sum to
        the run's P&L. lag_days: detector default 1; ground_truth takes none (refused).
        Runs must have a mark-to-market curve (curve_missing otherwise). Ground-truth
        output is hindsight: hindsight: true and stamp "hindsight, not tradeable". The
        report records calendar version, build_no and labels_hash; pass calendar_version
        and as_of_build to rerun it as of that snapshot. export_results(regime_report=...)
        files it in the vault. drift_scaling='position' weights the drift by the position
        actually carried in (quantity x previous close / previous equity; adds
        mean_position_weight) instead of +1/-1/0 by side; it needs the run to trade the
        reference itself, unlevered and USD-quoted, so not futures or FX
        (drift_scaling_unavailable otherwise). report_version=2 (design.md Q16) marks
        'cross' exploratory and adds each ground-truth run's stop_rule verdict over the
        single families only; the default 1 is the phase 2 payload. report_version=3
        (phase 4) adds per-run verdicts (reliable_loss_bucket, no_regime_harm,
        fragile_concentration, differences_are_noise, direction_gate_candidate,
        drift_not_edge), each raw and Holm-corrected across the run's families (alpha
        0.10), bucket p-values, trade-view expectancy intervals, a trade reconciliation
        against total_trades, exploratory leads and, for detector reports, the panel (one
        row per trend definition; holds_across_definitions at >= 3 of 4). detector_report
        (ground_truth, report_version=3 or 4): a stored detector version 3 or 4 report of
        the same runs; adds the ground truth vs detector conclusion (regime_irrelevant,
        regime_detectable, detected_too_late) from the stored scorecard. report_version=4
        (phase 5) is version 3 per run plus, for 2+ runs, multi_run: an equal-risk
        combination (weights 1/sd over the full shared window, hindsight; null with
        reason zero_volatility naming the run) profiled per family like a run, and
        uncovered_regime where two runs lose reliably in the same bucket.
        """
        return await call(
            regime_reports.run_regime_attribution,
            run_ids, label_set, benchmark_symbol, catalog, lag_days, min_days, min_trades,
            bootstrap_samples, seed, calendar_version, as_of_build, drift_scaling,
            report_version, detector_report,
        )  # fmt: skip

    @server.tool()
    async def run_regime_filter_test(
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
        """Does gating one detector bucket beat removing random days? Stores the reading.

        Detector labels only: label_set='ground_truth' is refused (ground_truth_refused).
        family is a detector family (e.g. 'sma200/volatility'); bucket one of its buckets
        ('down/high') or, for a trend family, 'counter_trend' / 'with_trend' (the days a
        position is held from a trade entered against / with the trend at entry). The
        run's labelled days are split in half by date; the bucket must be confirmed in the
        first half (90% stationary-bootstrap interval entirely below zero, >= min_days days
        and min_trades trades), else bucket_not_confirmed (filed, no baseline). The second
        half's bucket days are scaled x0.5 (mode 'half') or x0 ('off'); its Sharpe and max
        drawdown are compared with 1,000 seeded random versions scaling exactly as many
        days in non-overlapping runs of the first half's median spell length (rounded half
        up). Passes only when both beat the 95th percentile. status: fail, candidate (a
        pass), or rule (a pass of the same bucket definition on another instrument or a
        non-overlapping period is on record). validation_only=true labels it "no qualifying
        bucket, run for validation only"; it is never promoted and never corroborates.
        Stored as kind filter_test with the limits: scaling stored returns ignores
        commission, intraday path and entry interaction; a pass still needs an engine run
        with the gate built in (counted trials). export_results(regime_report=...) files it.
        """
        return await call(
            regime_filter.run_regime_filter_test,
            run_id, family, bucket, mode, label_set, benchmark_symbol, catalog, lag_days,
            min_days, min_trades, bootstrap_samples, seed, calendar_version, as_of_build,
            validation_only,
        )  # fmt: skip
