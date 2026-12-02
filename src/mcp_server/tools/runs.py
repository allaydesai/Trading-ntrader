"""Run tools: get_run, compare_runs, export_results (S3.3, S8.1)."""

from typing import Any

from mcp.server import MCPServer

from src.mcp_server import export, runs
from src.mcp_server.analysis.regime_export import export_regime_report
from src.mcp_server.context import ServerContext
from src.mcp_server.errors import ToolFailure
from src.mcp_server.paper.record import export_session
from src.mcp_server.studies import record
from src.mcp_server.tools import call

TOOL_NAMES = ("get_run", "compare_runs", "export_results")


async def _export_regime(
    ctx: ServerContext, report_id: str, alone: bool, slug: str, folder: str, overwrite: bool
) -> dict[str, Any]:
    """``export_results(regime_report=...)``: a stored regime report, exported on its own."""
    if not alone:
        return ToolFailure(
            "invalid_request",
            "Export a regime report on its own, not with study, session or run_ids.",
            fix="Make one export_results call per regime report.",
        ).to_dict()
    return await call(
        export_regime_report, ctx.settings, report_id, slug=slug, folder=folder,
        overwrite=overwrite,
    )  # fmt: skip


def register(server: MCPServer, ctx: ServerContext) -> None:
    """Add the run tools to ``server``."""

    @server.tool()
    async def get_run(run_id: str) -> dict[str, Any]:
        """A persisted run: window, provenance (commit, dirty, config hash), params, metrics.

        Metrics carry units: fraction (0.25 = 25 %), ratio, currency, count, percent. asset_class is
        "equity", "futures", "fx" or "crypto"; a futures run adds futures: its headline
        return_on_margin_pct (P&L / peak initial margin, percent), return_on_underlying_pct, peak
        margin and contract terms. Its dollar P&L is ratio-adjusted. An FX run keeps total_return
        (USD equity) as the headline and adds fx: pips, units/lots, USD notional, peak_leverage,
        commission_usd vs spread_usd, pair terms and a note that financing is not modelled. A crypto
        run ("crypto": spot, unlevered, long-only on KRAKEN) keeps total_return as the headline
        (risk metrics annualise on 365 days) and adds crypto: venue, fee_tier,
        commission_maker_usd/commission_taker_usd vs spread_usd, coin quantities at full precision,
        peak exposure and orders_below_minimum.
        """
        return await call(runs.get_run, run_id)

    @server.tool()
    async def compare_runs(run_ids: list[str]) -> dict[str, Any]:
        """Compare 2-20 runs side by side: differing params, best run per metric.

        Include a buy_and_hold run on the same window so no result is read in isolation.
        A metric that any of the runs lacks has no best.
        """
        return await call(runs.compare_runs, run_ids, maximum=ctx.settings.max_compare)

    @server.tool()
    async def export_results(
        slug: str,
        run_ids: list[str] | None = None,
        study: str | None = None,
        folder: str = "Lab/results",
        overwrite: bool = False,
        session: str | None = None,
        regime_report: str | None = None,
    ) -> dict[str, Any]:
        """Write runs to the vault as <slug>.json and <slug>.trades.csv (runner format).

        With study, also writes <slug>.study.json (study, ledger, candidates,
        decisions and scorecard); run_ids then default to the study's completed
        runs. With session (a paper session's name or id, alone), writes
        <slug>.<date>.session.json (get_session's report and every trade) and
        <slug>.<date>.session.trades.csv, one reading per day, and its compare-to
        run as <slug>.json once. Only folders in NTRADER_MCP_EXPORT_FOLDERS are
        writable; an existing slug (or a second reading the same day) needs
        overwrite=true. With regime_report (a run_regime_attribution or
        run_regime_filter_test report_id, alone), writes the stored report as
        <slug>.regime.json and <slug>.regime.md, stamped "hindsight, not tradeable" when it
        read ground truth.
        """
        if regime_report is not None:
            alone = study is None and not run_ids and session is None
            return await _export_regime(ctx, regime_report, alone, slug, folder, overwrite)
        if session is not None:
            if study is not None or run_ids:
                return ToolFailure(
                    "invalid_request",
                    "Export a session on its own, not with study or run_ids.",
                    fix="Make one export_results call per session.",
                ).to_dict()
            return await call(
                export_session,
                ctx.settings,
                session,
                slug=slug,
                folder=folder,
                overwrite=overwrite,
            )
        if study is not None:
            assert ctx.runner is not None, "build_server always creates the runner"
            return await call(
                record.export_study,
                ctx.settings,
                ctx.runner.store,
                study,
                run_ids=run_ids,
                slug=slug,
                folder=folder,
                overwrite=overwrite,
            )
        return await call(
            export.export_results, ctx.settings, run_ids or [], slug, folder, overwrite
        )
