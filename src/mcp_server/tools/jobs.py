"""Job tools: submit_backtest, get_job, list_jobs, cancel_job (S2.1, S2.2, S2.3)."""

from datetime import date
from decimal import Decimal
from typing import Any

from mcp.server import MCPServer
from pydantic import StrictFloat, StrictInt

from src.mcp_server.context import ServerContext
from src.mcp_server.errors import ToolFailure
from src.mcp_server.jobs import service
from src.mcp_server.jobs.runner import JobRunner
from src.mcp_server.studies.batch import cancel_batch
from src.mcp_server.studies.submit import prepare_in_sample, queue_study_job
from src.mcp_server.tools import build_spec, call
from src.models.backtest_request import DEFAULT_FILL_MODEL

TOOL_NAMES = ("submit_backtest", "get_job", "list_jobs", "cancel_job")


def register(server: MCPServer, ctx: ServerContext) -> None:
    """Add the job tools to ``server``."""

    def runner() -> JobRunner:
        assert ctx.runner is not None, "build_server always creates the runner"
        ctx.runner.start()
        return ctx.runner

    @server.tool()
    async def submit_backtest(
        strategy: str | None = None,
        symbol: str | None = None,
        start: date | None = None,
        end: date | None = None,
        timeframe: str | None = None,
        catalog: str | None = None,
        params: dict[str, Any] | None = None,
        starting_balance: Decimal | None = None,
        study: str | None = None,
        over_budget_reason: str | None = None,
        units: StrictInt | StrictFloat | None = None,
        contracts: StrictInt | None = None,
        fee_tier: StrictInt | None = None,
        spread_bps: StrictInt | StrictFloat | None = None,
        fill_model: str | None = None,
    ) -> dict[str, Any]:
        """Validate and queue one backtest; returns a job id at once. Poll get_job.

        With study (slug or id) it is an in-sample trial: strategy, symbol, window,
        timeframe and catalog default from the study, the window must end on or
        before the in-sample end (the out-of-sample window is locked), and it counts
        against the trial budget (past it, give over_budget_reason). Without study,
        strategy, symbol, start and end are required and the run is unattributed:
        never evidence on a scorecard. Runs are persisted with git commit, dirty
        state and config hash and appear in NTrader's history. One job at a time.
        units (FX pairs: whole units; spot crypto: a decimal coin size such as 0.25) or
        contracts (futures roots) trade that fixed size per entry instead of sizing by
        notional, like the CLI's --units/--contracts; only for
        strategies whose config has that setting (describe_strategy).
        Spot crypto only, like the CLI's --fee-tier/--spread-bps: fee_tier (Kraken Pro spot
        tier 1-17; default 2) and spread_bps (the coin's modelled full spread, finite >= 0)
        set the run's costs and are part of its config hash only when given; refused for any
        other instrument and, for now, in a study.
        fill_model: default, or gap_aware (orders tagged NEXT_OPEN fill at the next bar's
        open, and a stop gapped through fills at the open instead of its trigger). A study
        run takes the study's; naming a different one is refused.
        """
        fields = dict(
            strategy=strategy,
            symbol=symbol,
            start=start,
            end=end,
            timeframe=timeframe,
            catalog=catalog,
            params=params or {},
            starting_balance=starting_balance,
            units=units,
            contracts=contracts,
            fee_tier=fee_tier,
            spread_bps=spread_bps,
            fill_model=fill_model,
        )
        if study is not None:
            return await _submit_in_study(runner(), study, fields, over_budget_reason)
        return await _submit_unattributed(runner(), ctx.settings.resolved_default_catalog(), fields)

    @server.tool()
    async def get_job(job_id: str) -> dict[str, Any]:
        """State, phase, elapsed time, result (run id and headline) or error, and log tail."""
        return await call(service.job_view, runner(), job_id, ctx.settings.log_tail_lines)

    @server.tool()
    async def list_jobs(limit: int = 20, state: str | None = None) -> dict[str, Any]:
        """Recent jobs, newest first; state filters (queued, running, succeeded, failed...)."""
        return await call(service.list_jobs, runner(), limit, state)

    @server.tool()
    async def cancel_job(job_id: str | None = None, analysis: str | None = None) -> dict[str, Any]:
        """Cancel a queued or running job; a running worker is stopped within 5 seconds.

        analysis=<id> cancels every unfinished member of a batch (sweep, breadth,
        walk-forward) instead.
        """
        try:
            if analysis is not None:
                return {"ok": True, **(await cancel_batch(runner(), analysis))}
            if job_id is None:
                raise ToolFailure("invalid_request", "Give job_id or analysis.", fix="Pass one.")
            status = await runner().cancel(job_id)
        except ToolFailure as failure:
            return failure.to_dict()
        return {"ok": True, **status}


def _unattributed(default_catalog: str, fields: dict[str, Any]) -> dict[str, Any]:
    missing = [n for n in ("strategy", "symbol", "start", "end") if fields[n] is None]
    if missing:
        raise ToolFailure(
            "invalid_request",
            f"Missing {', '.join(missing)}.",
            fix="Give them, or pass study to take them from a study.",
        )
    fill_model = fields["fill_model"]
    spec = build_spec(
        **{
            **fields,
            "fill_model": DEFAULT_FILL_MODEL if fill_model is None else fill_model,
            "timeframe": fields["timeframe"] or "1-DAY",
            "starting_balance": fields["starting_balance"] or Decimal("1000000"),
        }
    )
    return service.prepare_backtest(spec, default_catalog)


async def _submit_unattributed(
    runner: JobRunner, default_catalog: str, fields: dict[str, Any]
) -> dict[str, Any]:
    prepared = await call(_unattributed, default_catalog, fields)
    if not prepared.pop("ok"):
        return {"ok": False, **prepared}
    job_id = await runner.submit(prepared)
    return {
        "ok": True,
        "job_id": job_id,
        "state": "queued",
        "resolved": prepared["resolved"],
        "warnings": prepared["warnings"] + ["Unattributed: not in a study."],
        "queue": runner.queue_state(),
    }


#: Per-run cost overrides a study cannot carry yet: its frozen candidate (and so its
#: out-of-sample run and candidate hash) records no fee tier or spread.
STUDY_UNSUPPORTED = ("fee_tier", "spread_bps")


def _in_study(study: str, fields: dict[str, Any], reason: str | None) -> dict[str, Any]:
    given = [name for name in STUDY_UNSUPPORTED if fields.pop(name, None) is not None]
    if given:
        raise ToolFailure(
            "invalid_request",
            f"{', '.join(given)} cannot be set on a study run: the study's frozen candidate "
            "and its out-of-sample run would not carry it.",
            fix="Drop it, or submit without study for an unattributed run.",
        )
    job, warnings = prepare_in_sample(study, **fields, over_budget_reason=reason)
    return {"job": job, "warnings": warnings}


async def _submit_in_study(
    runner: JobRunner, study: str, fields: dict[str, Any], reason: str | None
) -> dict[str, Any]:
    prepared = await call(_in_study, study, fields, reason)
    if not prepared.pop("ok"):
        return {"ok": False, **prepared}
    return await queue_study_job(runner, prepared["job"], prepared["warnings"])
