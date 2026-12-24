"""Export runs to the Trading Research vault (S8.1).

The files match what the vault's ``Lab/queue`` runner writes (``System/Runner.md``:
"two run layers, same results format"): ``<slug>.json`` with git state and, per
run, its fields, ``config_snapshot``, all metrics and ``trade_stats``; and
``<slug>.trades.csv`` with every trade. ``trade_stats`` is ported from
``Lab/runner/run_queue.py`` so both layers compute it the same way.

Writes go only to the vault folders listed in ``NTRADER_MCP_EXPORT_FOLDERS``,
resolved through symlinks and checked to stay inside the vault.
"""

import csv
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import Text, cast, func, select
from sqlalchemy.orm import noload, selectinload

from src.db.models.backtest import BacktestRun
from src.db.models.trade import Trade
from src.db.session_sync import get_sync_session
from src.mcp_server.errors import ToolFailure
from src.mcp_server.jobs.store import utc_now
from src.mcp_server.jsonable import to_jsonable
from src.mcp_server.runs import parse_run_ids
from src.mcp_server.settings import McpSettings
from src.services.crypto import returns as crypto_returns
from src.services.futures.returns import report_fields, summarise_run, trade_rows
from src.services.fx import returns as fx_returns
from src.services.provenance import REPO_ROOT, STRATEGIES_SUBMODULE, git_output

_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")
TRADE_COLUMNS = (
    "instrument_id",
    "order_side",
    "quantity",
    "entry_price",
    "exit_price",
    "commission_amount",
    "fees_amount",
    "profit_loss",
    "profit_pct",
    "holding_period_seconds",
    "entry_timestamp",
    "exit_timestamp",
)
# Backtest reads (``get_trades``, the run export) add the strategy's per-trade metadata. It is a
# separate tuple because ``TRADE_COLUMNS`` also shapes the paper-session reads, which must keep
# their keys.
BACKTEST_TRADE_COLUMNS = (*TRADE_COLUMNS, "trade_metadata")
# The most JSONB text (UTF-8 bytes) one export may read. Each annotation is capped at 16 KiB, so
# without a bound 200 runs of trades could be pulled into memory on a 4 GB host. Checked in SQL
# (``octet_length``), before any trade row is loaded.
MAX_EXPORT_METADATA_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class ExportTarget:
    json_path: Path
    csv_path: Path


def vault_directory(settings: McpSettings, folder: str, slug: str) -> Path:
    """An allow-listed, existing vault folder, after checking the slug that names files in it."""
    if settings.vault_path is None:
        raise ToolFailure(
            "vault_not_configured", "No vault is configured.", fix="Set NTRADER_MCP_VAULT_PATH."
        )
    allowed = ", ".join(settings.export_folders)
    if not _SLUG.match(slug):
        raise ToolFailure(
            "invalid_slug",
            f"Slug '{slug}' is not allowed.",
            fix="Use lowercase letters, digits, '.', '_' or '-' (max 81 chars), e.g. rsi2-qqq-01.",
        )
    vault = settings.vault_path.resolve()
    directory = (vault / folder).resolve()
    if folder not in settings.export_folders or not directory.is_relative_to(vault):
        raise ToolFailure(
            "folder_not_allowed", f"Export to '{folder}' is not allowed.", fix=f"Use: {allowed}."
        )
    if not directory.is_dir():
        raise ToolFailure(
            "folder_missing", f"Vault folder '{folder}' does not exist.", fix="Create it first."
        )
    return directory


def refuse_existing(paths: list[Path], *, slug: str, folder: str, overwrite: bool) -> None:
    """Refuse to replace an earlier export unless asked to."""
    if not overwrite and any(p.exists() for p in paths):
        raise ToolFailure(
            "file_exists",
            f"'{slug}' already exists in '{folder}'.",
            fix="Choose another slug, or pass overwrite=true.",
        )


def export_target(
    settings: McpSettings, folder: str, slug: str, *, overwrite: bool
) -> ExportTarget:
    """Where an export goes, after every check that it may be written there."""
    directory = vault_directory(settings, folder, slug)
    target = ExportTarget(directory / f"{slug}.json", directory / f"{slug}.trades.csv")
    refuse_existing(
        [target.json_path, target.csv_path], slug=slug, folder=folder, overwrite=overwrite
    )
    return target


def trade_stats(trades: list[dict[str, Any]], run: dict[str, Any]) -> dict[str, Any]:
    """Stats the DB doesn't store: P&L by exit year, exposure, holding time, concentration."""
    closed = [t for t in trades if t.get("exit_timestamp") and t.get("profit_loss") is not None]
    if not closed:
        return {"closed_trades": 0}
    by_year: dict[str, float] = {}
    for t in closed:
        year = str(t["exit_timestamp"].year)
        by_year[year] = by_year.get(year, 0.0) + float(t["profit_loss"])
    pnl = sorted((float(t["profit_loss"]) for t in closed), reverse=True)
    total = sum(pnl)
    hold_days = [
        t["holding_period_seconds"] / 86400 for t in closed if t.get("holding_period_seconds")
    ]
    end = run.get("end_date")
    span = (end - run["start_date"]).total_seconds() / 86400 if end else None
    return {
        "closed_trades": len(closed),
        "pnl_by_exit_year": {k: round(v, 2) for k, v in sorted(by_year.items())},
        "losing_years": [k for k, v in sorted(by_year.items()) if v < 0],
        "avg_hold_days": round(sum(hold_days) / len(hold_days), 2) if hold_days else None,
        "max_hold_days": round(max(hold_days), 2) if hold_days else None,
        # Time in market ignoring overlap: for single-instrument strategies this is exposure.
        "exposure_pct": round(100 * sum(hold_days) / span, 2) if hold_days and span else None,
        "top5_trades_share_of_pnl_pct": round(100 * sum(pnl[:5]) / total, 1) if total > 0 else None,
        "total_commission": round(sum(float(t["commission_amount"] or 0) for t in closed), 2),
    }


def futures_trade_fields(
    row: dict[str, Any], snapshot: dict[str, Any] | None, trades: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """A futures run's trades with their futures columns, and ``row["futures"]`` (M4).

    An equity run's trades come back as they are (the same list) and ``row`` is untouched.
    """
    summary = summarise_run(snapshot, trades)
    if summary is None:
        return trades
    row["futures"] = report_fields(summary)
    return [{**t, **f} for t, f in zip(trades, trade_rows(snapshot, trades))]


def fx_trade_fields(
    row: dict[str, Any], snapshot: dict[str, Any] | None, trades: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """An FX run's trades with their FX columns, and ``row["fx"]`` (M5).

    Any other run's trades come back as they are (the same list) and ``row`` is untouched.
    """
    summary = fx_returns.summarise_run(snapshot, trades, row.get("initial_capital"))
    if summary is None:
        return trades
    row["fx"] = fx_returns.report_fields(summary)
    return [{**t, **f} for t, f in zip(trades, fx_returns.trade_rows(snapshot, trades))]


def crypto_trade_fields(
    row: dict[str, Any], snapshot: dict[str, Any] | None, trades: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """A crypto run's trades with their crypto columns, and ``row["crypto"]`` (crypto M5).

    Any other run's trades come back as they are (the same list) and ``row`` is untouched.
    """
    summary = crypto_returns.summarise_run(snapshot, trades, row.get("initial_capital"))
    if summary is None:
        return trades
    row["crypto"] = crypto_returns.report_fields(summary)
    return [{**t, **f} for t, f in zip(trades, crypto_returns.trade_rows(snapshot, trades))]


def git_info() -> dict[str, Any]:
    """Repository state in the runner's ``git`` shape."""
    submodule = REPO_ROOT / STRATEGIES_SUBMODULE
    custom_status = git_output(submodule, "status", "--porcelain") if submodule.is_dir() else None
    return {
        "repo": str(REPO_ROOT),
        "commit": git_output(REPO_ROOT, "rev-parse", "HEAD"),
        "branch": git_output(REPO_ROOT, "rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(git_output(REPO_ROOT, "status", "--porcelain")),
        "custom_commit": git_output(submodule, "rev-parse", "HEAD") if submodule.is_dir() else None,
        "custom_dirty": None if custom_status is None else bool(custom_status),
    }


def metadata_cell(value: Any) -> str:
    """The CSV cell for a trade's metadata: compact, key-sorted JSON text, ``null`` when absent.

    Text is taken as already encoded (an annotation is always an object, never a string), so
    the loader can hold the compact text instead of the parsed object. Non-ASCII characters are
    kept as they are (the CSV is UTF-8), so the held text is no bigger than the stored JSONB.
    """
    if isinstance(value, str):
        return value
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def check_metadata_budget(used: int, additional: int) -> int:
    """``used + additional`` bytes of metadata, or ``export_too_large`` past the export cap."""
    total = used + additional
    if total > MAX_EXPORT_METADATA_BYTES:
        raise ToolFailure(
            "export_too_large",
            f"The runs' trade metadata is {total / 2**20:.0f} MiB; one export reads at most "
            f"{MAX_EXPORT_METADATA_BYTES // 2**20} MiB.",
            fix="Export fewer runs per call, or page one run's trades with get_trades.",
        )
    return total


def _check_export_metadata(session: Any, run_pks: list[int]) -> None:
    """Refuse an export whose metadata would not fit, before loading any trade row."""
    size = session.scalar(
        select(
            func.coalesce(func.sum(func.octet_length(cast(Trade.trade_metadata, Text))), 0)
        ).where(Trade.backtest_run_id.in_(run_pks))
    )
    check_metadata_budget(0, int(size or 0))


def check_runs_metadata(run_ids: list[str]) -> None:
    """Refuse (``export_too_large``) before anything is written if these runs' metadata is too big.

    For exports made of several steps (a paper session also exports its compare-to run): call
    it first, so a refusal cannot leave the earlier steps' files behind.
    """
    with get_sync_session() as session:
        pks = list(
            session.scalars(
                select(BacktestRun.id).where(BacktestRun.run_id.in_([UUID(r) for r in run_ids]))
            )
        )
        if pks:
            _check_export_metadata(session, pks)


def _run_trades(session: Any, run_pk: int) -> list[dict[str, Any]]:
    """A run's trades in entry order. Metadata is read as text and kept as compact JSON text,
    so the export never holds the parsed objects, and rows stream from the database."""
    columns = [getattr(Trade, c) for c in TRADE_COLUMNS]
    stmt = (
        select(*columns, cast(Trade.trade_metadata, Text).label("trade_metadata"))
        .where(Trade.backtest_run_id == run_pk)
        .order_by(Trade.entry_timestamp, Trade.id)
        .execution_options(yield_per=1000)
    )
    trades = []
    for row in session.execute(stmt):
        trade = dict(row._mapping)
        raw = trade["trade_metadata"]
        trade["trade_metadata"] = metadata_cell(None if raw is None else json.loads(raw))
        trades.append(trade)
    return trades


def _find_runs(session: Any, run_ids: list[UUID]) -> list[BacktestRun]:
    """The runs with their metrics and *without* their trades.

    ``BacktestRun.trades`` is ``selectin``, so the repository's ``find_by_run_ids`` would read
    every trade of every run before the metadata budget is checked, and again below. The
    trades are read once, by ``_run_trades``.
    """
    stmt = (
        select(BacktestRun)
        .options(selectinload(BacktestRun.metrics), noload(BacktestRun.trades))
        .where(BacktestRun.run_id.in_(run_ids))
        .order_by(BacktestRun.created_at.desc())
    )
    return list(session.scalars(stmt))


def load_runs(run_ids: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Runs (all columns, metrics, trade_stats) and their trades, in requested order."""
    with get_sync_session() as session:
        found = _find_runs(session, [UUID(r) for r in run_ids])
        by_id = {str(r.run_id): r for r in found}
        _check_export_metadata(session, [r.id for r in found])
        runs, all_trades = [], []
        for run_id in (r for r in run_ids if r in by_id):
            run = by_id[run_id]
            row = {c.name: getattr(run, c.name) for c in BacktestRun.__table__.columns}
            metrics = run.metrics
            row["metrics"] = (
                {c.name: getattr(metrics, c.name) for c in metrics.__table__.columns}
                if metrics
                else {}
            )
            for key in ("id", "backtest_run_id", "created_at"):
                row["metrics"].pop(key, None)
            trades = _run_trades(session, run.id)
            row["trade_stats"] = trade_stats(trades, row)
            trades = futures_trade_fields(row, run.config_snapshot, trades)
            trades = fx_trade_fields(row, run.config_snapshot, trades)
            trades = crypto_trade_fields(row, run.config_snapshot, trades)
            row.pop("id", None)
            runs.append(row)
            all_trades += [{**t, "run_id": run_id} for t in trades]
    return runs, all_trades


def _tmp(path: Path) -> Path:
    return path.with_name(f".{path.name}.tmp")


def _csv_rows(trades: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """The CSV rows one at a time (no second copy of the list), metadata as JSON text."""
    for trade in trades:
        row = to_jsonable({k: v for k, v in trade.items() if k != "trade_metadata"})
        if "trade_metadata" in trade:
            row["trade_metadata"] = metadata_cell(trade["trade_metadata"])
        yield row


def write_export(
    target: ExportTarget,
    *,
    slug: str,
    runs: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    missing: list[str],
    git: dict[str, Any],
) -> dict[str, str | None]:
    """Write the JSON and (when there are trades) the CSV; returns the paths written.

    Both files are written under temporary names and renamed only once both are
    complete, so a failure leaves any previous export untouched. An export with
    no trades removes a CSV left by an earlier export of the same slug.
    """
    started = utc_now()
    payload = {
        "job": slug,
        "kind": "export-runs",
        "source": "ntrader-mcp",
        "started": started,
        "finished": utc_now(),
        "status": "ok",
        "git": git,
        "runs": runs,
        "missing": missing,
        "trades_csv": target.csv_path.name if trades else None,
    }
    text = json.dumps(to_jsonable(payload), indent=2)
    json_tmp, csv_tmp = _tmp(target.json_path), _tmp(target.csv_path)
    try:
        json_tmp.write_text(text, encoding="utf-8")
        if trades:
            with csv_tmp.open("w", newline="", encoding="utf-8") as handle:
                # Every key in first-seen order: futures/FX/crypto runs add columns equity lacks.
                columns = list(dict.fromkeys(k for t in trades for k in t))
                writer = csv.DictWriter(handle, fieldnames=columns, restval="")
                writer.writeheader()
                writer.writerows(_csv_rows(trades))
            os.replace(csv_tmp, target.csv_path)
        else:
            target.csv_path.unlink(missing_ok=True)
        os.replace(json_tmp, target.json_path)
    finally:
        json_tmp.unlink(missing_ok=True)
        csv_tmp.unlink(missing_ok=True)
    return {"json": str(target.json_path), "trades_csv": str(target.csv_path) if trades else None}


def export_results(
    settings: McpSettings, run_ids: list[str], slug: str, folder: str, overwrite: bool
) -> dict[str, Any]:
    """Export runs to ``<vault>/<folder>/<slug>.json`` and ``.trades.csv``."""
    target = export_target(settings, folder, slug, overwrite=overwrite)
    ids = parse_run_ids(run_ids, minimum=1, maximum=200)
    runs, trades = load_runs(ids)
    if not runs:
        raise ToolFailure("unknown_run", "None of the run ids exist.", fix="Check the run ids.")
    found = {str(r["run_id"]) for r in runs}
    missing = [r for r in ids if r not in found]
    files = write_export(
        target, slug=slug, runs=runs, trades=trades, missing=missing, git=git_info()
    )
    return {"files": files, "runs": len(runs), "trades": len(trades), "missing": missing}
