"""The random-entry baseline for one run: does the strategy beat seeded random long entries?

``simulate_baseline`` takes a finished run's bars, trades and cost terms (plain inputs, see
``adapter.py``) and, per part of the window and per variant, simulates ``iterations`` sets
of random long trades that mirror the strategy: the same trade count, (holding period, entry
notional) pairs drawn from its own closed long trades, the same fill-price convention and the
same costs. The strategy's own trades go through the same pricing and metric code (design D2),
and the gap between that re-simulated net P&L and the engine's is reported, not hidden.

Seeding (design D13): one ``SeedSequence(seed, spawn_key=(part, stream))`` generator per part
and per stream (each variant, and the strategy's own slippage draws), so adding a variant or
a holdout split never reshuffles another. Python's ``random`` (seeded by the engine's fill
model) is never touched.

The result is JSON-ready (``inf`` and ``-inf`` as strings, undefined values as ``None``) and
identical for the same inputs, seed and iteration count.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from src.core.baselines.buy_and_hold import buy_and_hold
from src.core.baselines.conventions import CLOSE, NEXT_OPEN
from src.core.baselines.costs import CostSpec, fill_prices
from src.core.baselines.inputs import BarSeries, StrategyTrade, select_closed_longs
from src.core.baselines.metrics import METRICS, TradeBook, compute_metrics
from src.core.baselines.placement import Placement, random_long, random_long_trend
from src.core.baselines.sampling import draw_pairs, quantities
from src.core.baselines.stats import P_VALUE_METRICS, summarize, verdicts
from src.core.baselines.trend_filter import trend_up_eligible

VARIANTS = ("random_long", "random_long_trend_up")
DEFAULT_ITERATIONS = 1000
PART_KEYS = {"full": 0, "in_sample": 1, "out_of_sample": 2}
_STREAMS = {"random_long": 0, "random_long_trend_up": 1, "strategy": 2}
GAP_WARNING_PCT = 1.0
TREND_NOTE = (
    "random_long_trend_up places trades greedily (shuffled eligible bars), not exactly "
    "uniformly; it is compared only with the strategy."
)


@dataclass(frozen=True)
class Conventions:
    """Fill-price convention per side (``close`` or ``next_open``); flagged when guessed."""

    entry: str = CLOSE
    exit: str = CLOSE
    flagged: bool = False


@dataclass(frozen=True)
class _Part:
    name: str
    start: int
    stop: int
    trades: list[StrategyTrade]


def _rng(seed: int, part: str, stream: str) -> np.random.Generator:
    sequence = np.random.SeedSequence(seed, spawn_key=(PART_KEYS[part], _STREAMS[stream]))
    return np.random.default_rng(sequence)


def jsonable(value: Any) -> Any:
    """Floats made JSON-safe: NaN to ``None``, infinities to ``"inf"`` / ``"-inf"``."""
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, (float, np.floating)):
        if math.isnan(value):
            return None
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return float(value)
    if isinstance(value, np.integer):
        return int(value)
    return value


def _fill_bars(signal: np.ndarray, conv: str) -> np.ndarray:
    return signal + 1 if conv == NEXT_OPEN else signal


def _raw_prices(bars: BarSeries, fill_bar: np.ndarray, conv: str) -> np.ndarray:
    safe = np.clip(fill_bar, 0, len(bars) - 1)
    if conv != NEXT_OPEN:
        return bars.close[safe]
    # A strategy fill matched at the last bar's close (an end-of-run flatten on a next-open
    # side) has no next bar: it filled at that close.
    return np.where(fill_bar >= len(bars), bars.close[-1], bars.open[safe])


def _book(
    bars: BarSeries,
    starts: np.ndarray,
    lengths: np.ndarray,
    qty_or_notional: np.ndarray,
    conv: Conventions,
    spec: CostSpec,
    rng: np.random.Generator,
    *,
    sized_by_notional: bool,
) -> TradeBook:
    """Trades at their signal bars priced and sized: the same code for strategy and baseline."""
    placed = starts >= 0
    entry_bar = _fill_bars(starts, conv.entry)
    exit_bar = _fill_bars(starts + lengths, conv.exit)
    entry_px = fill_prices(_raw_prices(bars, entry_bar, conv.entry), buy=True, spec=spec, rng=rng)
    exit_px = fill_prices(_raw_prices(bars, exit_bar, conv.exit), buy=False, spec=spec, rng=rng)
    qty = (
        quantities(qty_or_notional, entry_px, spec.size_increment)
        if sized_by_notional
        else qty_or_notional.astype(float)
    )
    last = len(bars) - 1  # only a strategy fill on the last bar can point past it
    return TradeBook(
        entry_bar=np.where(placed, np.minimum(entry_bar, last), -1),
        exit_bar=np.where(placed, np.minimum(exit_bar, last), -1),
        qty=np.where(placed, qty, 0.0),
        entry_px=entry_px,
        exit_px=exit_px,
    )


def _place(
    variant: str, lengths: np.ndarray, eligible: np.ndarray, usable: int, rng: np.random.Generator
) -> Placement:
    if variant == "random_long":
        return random_long(lengths, usable=usable, rng=rng)
    return random_long_trend(lengths, eligible, usable=usable, rng=rng)


def _variant(
    variant: str,
    bars: BarSeries,
    trades: list[StrategyTrade],
    strategy: dict[str, float],
    ctx: dict[str, Any],
) -> dict[str, Any]:
    rng = _rng(ctx["seed"], ctx["part"], variant)
    holding = np.array([t.holding_bars for t in trades])
    notional = np.array([t.entry_notional for t in trades])
    lengths, notionals = draw_pairs(
        holding, notional, iterations=ctx["iterations"], n=len(trades), rng=rng
    )
    placement = _place(variant, lengths, ctx["eligible"], ctx["usable"], rng)
    book = _book(
        bars,
        placement.starts,
        lengths,
        notionals,
        ctx["conv"],
        ctx["spec"],
        rng,
        sized_by_notional=True,
    )
    baseline = compute_metrics(bars, book, ctx["spec"], ctx["start"])
    metrics = {m: summarize(strategy[m], baseline[m]) for m in METRICS}
    p_values = {m: metrics[m]["p_value"] for m in P_VALUE_METRICS}
    short = placement.shortfall
    shortfall_pct = float(100 * np.mean(short > 0)) if len(short) else 0.0
    return {
        "metrics": metrics,
        "p_values": p_values,
        "verdicts": verdicts(variant, p_values, shortfall_pct),
        "shortfall": {"iterations_pct": shortfall_pct, "mean": float(short.mean())},
    }


def _strategy_row(
    bars: BarSeries, trades: list[StrategyTrade], ctx: dict[str, Any]
) -> tuple[dict[str, float], dict[str, Any]]:
    """The strategy's own trades re-simulated, and the reconciliation against the engine."""
    rng = _rng(ctx["seed"], ctx["part"], "strategy")
    starts = np.array([[t.entry_bar for t in trades]])
    lengths = np.array([[t.holding_bars for t in trades]])
    qty = np.array([[t.qty for t in trades]])
    book = _book(bars, starts, lengths, qty, ctx["conv"], ctx["spec"], rng, sized_by_notional=False)
    row = {
        k: float(v[0]) for k, v in compute_metrics(bars, book, ctx["spec"], ctx["start"]).items()
    }
    resim = row["total_return"] * ctx["start"]
    known = [t.realized_pnl for t in trades if t.realized_pnl is not None]
    engine = float(sum(known)) if len(known) == len(trades) else None
    gap = abs(resim - engine) / abs(engine) * 100 if engine else None
    return row, {"engine_net_pnl": engine, "resim_net_pnl": resim, "gap_pct": gap}


def _parts(
    bars: BarSeries, trades: list[StrategyTrade], holdout_start_ns: int | None
) -> list[_Part]:
    if holdout_start_ns is None:
        return [_Part("full", 0, len(bars), trades)]
    h = int(np.searchsorted(bars.ts_ns, holdout_start_ns, side="left"))
    if h <= 0 or h >= len(bars):
        raise ValueError("holdout start must fall strictly inside the run's bar window")
    early = [t for t in trades if t.entry_bar < h]
    late = [t for t in trades if t.entry_bar >= h]
    # An in-sample trade still open at the holdout keeps its exit bars in its part.
    end = max([h] + [(t.exit_bar or 0) + 2 for t in early])
    return [
        _Part("in_sample", 0, min(end, len(bars)), early),
        _Part("out_of_sample", h, len(bars), late),
    ]


def _window(bars: BarSeries) -> dict[str, Any]:
    return {
        "start_ns": int(bars.ts_ns[0]),
        "end_ns": int(bars.ts_ns[-1]),
        "start": pd.Timestamp(int(bars.ts_ns[0]), tz="UTC").isoformat(),
        "end": pd.Timestamp(int(bars.ts_ns[-1]), tz="UTC").isoformat(),
        "bars": len(bars),
    }


def _rebased(trades: list[StrategyTrade], offset: int) -> list[StrategyTrade]:
    return [
        StrategyTrade(
            t.entry_bar - offset,
            (t.exit_bar or 0) - offset,
            t.qty,
            t.entry_price,
            t.exit_price,
            t.side,
            t.realized_pnl,
        )
        for t in trades
    ]


def _notes(conv: Conventions, reconciliation: dict[str, Any], excluded: dict[str, int]) -> list:
    notes = [TREND_NOTE]
    if conv.flagged:
        notes.append("Fill convention could not be inferred from every fill; close assumed.")
    gap = reconciliation["gap_pct"]
    if gap is not None and gap > GAP_WARNING_PCT:
        notes.append(f"WARNING: re-simulated net P&L differs from the engine's by {gap:.2f}%.")
    if excluded["short"] or excluded["open"]:
        notes.append(
            f"Excluded {excluded['short']} short and {excluded['open']} open trade(s): "
            "the baseline mirrors closed long trades only."
        )
    return notes


def _simulate_part(part: _Part, bars: BarSeries, ctx: dict[str, Any]) -> dict[str, Any]:
    selection = select_closed_longs(part.trades)
    excluded = {"short": selection.excluded_short, "open": selection.excluded_open}
    head = {"part": part.name, "excluded": excluded}
    sub = bars.slice(part.start, part.stop)
    if not selection.kept:
        reason = f"{part.name}: no closed long trades to mirror"
        return {**head, "status": "no_trades", "reason": reason, "window": _window(sub)}
    trades = _rebased(selection.kept, part.start)
    conv: Conventions = ctx["conv"]
    usable = len(sub) - (1 if NEXT_OPEN in (conv.entry, conv.exit) else 0)
    pctx = {**ctx, "part": part.name, "usable": usable,
            "eligible": ctx["eligible"][part.start : part.stop]}  # fmt: skip
    strategy, reconciliation = _strategy_row(sub, trades, pctx)
    notionals = np.array([t.entry_notional for t in trades])
    return {
        **head,
        "status": "ok",
        "window": _window(sub),
        "trades": len(trades),
        "conventions": {"entry": conv.entry, "exit": conv.exit, "flagged": conv.flagged},
        "strategy": strategy,
        "buy_and_hold": buy_and_hold(sub, notionals, ctx["spec"], ctx["start"]),
        "reconciliation": reconciliation,
        "variants": {v: _variant(v, sub, trades, strategy, pctx) for v in VARIANTS},
        "notes": _notes(conv, reconciliation, excluded),
    }


def simulate_baseline(
    bars: BarSeries,
    trades: list[StrategyTrade],
    spec: CostSpec,
    *,
    starting_balance: float,
    conventions: Conventions = Conventions(),
    iterations: int = DEFAULT_ITERATIONS,
    seed: int = 0,
    holdout_start_ns: int | None = None,
) -> dict[str, Any]:
    """The baseline comparison for a run, one entry in ``parts`` per part of the window.

    Raises:
        ValueError: ``iterations`` is below 1, or the holdout start is not strictly inside
            the bar window.
    """
    if iterations < 1:
        raise ValueError("iterations must be at least 1")
    ctx = {
        "seed": seed,
        "iterations": iterations,
        "spec": spec,
        "start": float(starting_balance),
        "conv": conventions,
        "eligible": trend_up_eligible(bars),
    }
    parts = [_simulate_part(p, bars, ctx) for p in _parts(bars, trades, holdout_start_ns)]
    holdout = (
        None if holdout_start_ns is None else pd.Timestamp(holdout_start_ns, tz="UTC").isoformat()
    )
    return jsonable(
        {
            "iterations": iterations,
            "seed": seed,
            "holdout_start": holdout,
            "costs": spec.to_dict(),
            "parts": parts,
        }
    )
