"""Build the research MCP server and its pinned tool set."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial

from mcp.server import MCPServer

from src.mcp_server.context import ServerContext
from src.mcp_server.jobs import service
from src.mcp_server.jobs.runner import JobRunner
from src.mcp_server.jobs.store import JobStore
from src.mcp_server.tools import (
    analysis,
    catalogue,
    info,
    jobs,
    paper,
    portfolio,
    regimes,
    research,
    robustness,
    runs,
    studies,
)

#: Every tool this server registers. Pinned by test against the live registration
#: and a literal, so adding or dropping a tool is always a deliberate, visible edit.
REGISTERED_TOOLS: frozenset[str] = frozenset(
    (
        *info.TOOL_NAMES,
        *catalogue.TOOL_NAMES,
        *jobs.TOOL_NAMES,
        *runs.TOOL_NAMES,
        *studies.TOOL_NAMES,
        *research.TOOL_NAMES,
        *analysis.TOOL_NAMES,
        *paper.TOOL_NAMES,
        *portfolio.TOOL_NAMES,
        *robustness.TOOL_NAMES,
        *regimes.TOOL_NAMES,
    )
)

INSTRUCTIONS = """\
NTrader research server. Backtests run natively on the Mac against NTrader's
Parquet catalogs and are persisted in NTrader's database (visible in its web UI).
Research happens in studies (one per idea): create_study locks the out-of-sample
window and sets a trial budget. Then, inside the study: submit_backtest(study=...)
for in-sample trials (counted; poll get_job), submit_benchmark beside them,
get_regime_breakdown / get_equity_curve / get_trades / compare_runs to read them,
export_bars for in-sample concept probes. freeze_candidate on the chosen run,
run_out_of_sample once, then get_scorecard against the vault's gates;
new_candidate_version or update_study (rejected / parked / promoted) to decide.
export_results(study=...) files the record in the vault. Paper loop, after the
out-of-sample run: paper_commands gives the live check / create / start commands
for Allay to run (linked to that run); list_sessions and get_session read a session
against its expectation band each week, with drift flags and G4 progress;
export_results(session=...) files the reading. Robustness, before and after the
freeze: submit_sweep (a grid or a neighbourhood around a parameter set, counted)
then run_sensitivity for the plateau map; run_monte_carlo on a run for ranges and
intervals; once frozen, submit_cost_stress, submit_breadth on untuned symbols and
submit_walk_forward (sees the holdout); get_analysis reads any of them and the
scorecard's G2/G3 rows cite them. Portfolio, from stored curves only:
get_sleeve_correlation across any runs (correlation, drawdown overlap, regimes side by
side); run_portfolio_backtest judges a study's candidate inside the held sleeves,
before and after, stored as a 'portfolio' analysis (no engine run, no gate yet).
Regimes: build_regime_calendar stores SPY's versioned regime calendar and get_regime_labels
reads it by date; ground-truth labels are hindsight, stamped and never used to trade.
get_regime_scorecard reads how each detector tracks the ground truth (stored by the build).
run_regime_attribution profiles runs against that calendar and stores the report;
run_regime_filter_test tests a detector-bucket filter on a run against random removal.
Ad-hoc runs without a study are allowed but never count as evidence. Failures come back as
{ok: false, error: {code, message, fix}}. This server never trades, never starts,
stops or creates sessions, and never fetches or imports data.
"""


def build_server(ctx: ServerContext | None = None) -> MCPServer:
    """A server with every tool in ``REGISTERED_TOOLS`` registered."""
    ctx = ctx or ServerContext()
    if ctx.runner is None:
        store = JobStore(ctx.settings.jobs_dir)
        ctx.runner = JobRunner(
            store,
            timeout_s=ctx.settings.job_timeout_s,
            find_run=partial(service.saved_run_of, store),
        )
    runner = ctx.runner

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
        # Resumes jobs a previous server left queued and adopts its live worker.
        # No shutdown step: a worker outlives the server, and the next one adopts it.
        runner.start()
        yield

    server = MCPServer("ntrader-research", instructions=INSTRUCTIONS, lifespan=lifespan)
    info.register(server, ctx, capabilities=sorted(REGISTERED_TOOLS))
    catalogue.register(server, ctx)
    jobs.register(server, ctx)
    runs.register(server, ctx)
    studies.register(server, ctx)
    research.register(server, ctx)
    analysis.register(server, ctx)
    paper.register(server, ctx)
    portfolio.register(server, ctx)
    robustness.register(server, ctx)
    regimes.register(server, ctx)
    return server
