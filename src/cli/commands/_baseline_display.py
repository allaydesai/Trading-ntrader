"""The random-entry baseline in the terminal: one Rich table per (part, variant), then verdicts.

Takes either ``simulate_baseline``'s result (``backtest run``) or the stored parts read back
from ``run_baselines`` (``show <run_id>``); both print the same thing. A part with no
distribution (``not_supported``, ``no_trades``, ``error``) prints one explanatory line.
"""

from __future__ import annotations

from typing import Any, Callable

from rich.console import Console
from rich.table import Table

_ROWS: tuple[tuple[str, str, Callable[[float], str]], ...] = (
    ("total_return", "Total return", lambda v: f"{v:.2%}"),
    ("cagr", "CAGR", lambda v: f"{v:.2%}"),
    ("profit_factor", "Profit factor", lambda v: f"{v:.2f}"),
    ("win_rate", "Win rate", lambda v: f"{v:.1%}"),
    ("avg_trade", "Avg trade", lambda v: f"${v:,.2f}"),
    ("sharpe", "Sharpe", lambda v: f"{v:.2f}"),
    ("max_drawdown", "Max drawdown", lambda v: f"{v:.2%}"),
    ("exposure", "Exposure", lambda v: f"{v:.1%}"),
)


def _fmt(value: Any, fmt: Callable[[float], str]) -> str:
    if value is None:
        return "n/a"
    if value == "inf":
        return "∞"
    if value == "-inf":
        return "-∞"
    return fmt(float(value))


def _parts(baseline: dict[str, Any] | list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Stored parts as they are; a live result's parts with its run-wide settings merged in."""
    if not baseline:
        return []
    if isinstance(baseline, list):
        return baseline
    shared = {k: baseline[k] for k in ("iterations", "seed") if k in baseline}
    return [{**part, **shared} for part in baseline.get("parts", [])]


def _table(part: dict[str, Any], name: str, variant: dict[str, Any]) -> Table:
    title = (
        f"Random-entry baseline: {part['part']} · {name} "
        f"({part.get('iterations')} iterations, seed {part.get('seed')}, "
        f"{part.get('trades')} trades)"
    )
    table = Table(title=title, title_justify="left")
    for column in ("Metric", "Strategy", "Buy&Hold", "p5", "p50", "p95", "Rank", "p-value"):
        table.add_column(column, justify="left" if column == "Metric" else "right")
    for key, label, fmt in _ROWS:
        row = variant["metrics"][key]
        rank = "n/a" if row["rank"] is None else f"{row['rank']:.1f}"
        p_value = "—" if key not in variant["p_values"] else _fmt(row["p_value"], "{:.3f}".format)
        table.add_row(
            label,
            _fmt(row["strategy"], fmt),
            _fmt(part["buy_and_hold"].get(key), fmt),
            _fmt(row["p5"], fmt),
            _fmt(row["p50"], fmt),
            _fmt(row["p95"], fmt),
            rank,
            p_value,
        )
    return table


def _footer(part: dict[str, Any], console: Console) -> None:
    rec = part.get("reconciliation") or {}
    engine, resim, gap = rec.get("engine_net_pnl"), rec.get("resim_net_pnl"), rec.get("gap_pct")
    console.print(
        f"Reconciliation ({part['part']}): engine net P&L {_fmt(engine, '${:,.2f}'.format)}, "
        f"re-simulated {_fmt(resim, '${:,.2f}'.format)}, gap {_fmt(gap, '{:.2f}%'.format)}"
    )
    for note in part.get("notes", []):
        console.print(f"  {note}", style="yellow" if note.startswith("WARNING") else "dim")


def render_baseline(
    baseline: dict[str, Any] | list[dict[str, Any]] | None, console: Console
) -> None:
    """Print every part of ``baseline``; nothing when there is none."""
    for part in _parts(baseline):
        if part.get("status") != "ok":
            console.print(
                f"Random-entry baseline ({part.get('part')}): {part.get('status')}: "
                f"{part.get('reason', '')}",
                style="yellow",
            )
            continue
        for name, variant in part["variants"].items():
            console.print()
            console.print(_table(part, name, variant))
            for line in variant["verdicts"]:
                console.print(line, style="bold" if " on PF: " in line else None)
        _footer(part, console)
