"""From a finished engine run to the baseline's plain inputs, and the baseline for that run.

The only module of ``src/core/baselines/`` that knows Nautilus objects. It reads the run's
bars (``ts_init``, open, close), its positions from the engine cache (signal bars inferred
from where each fill landed, see ``conventions.py``), and the equity cost terms the run's
venue charged (``Settings`` scaled by ``request.cost_multiplier``, the instrument's tick and
size increment, the engine's one-tick slippage probability).

Equities only in v1. A futures, spot FX or spot crypto run records ``not_supported`` with
the asset class named instead of guessing their contract, spread or fee-tier cost models.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.instruments import CurrencyPair, Equity, FuturesContract, Instrument

from src.config import get_settings
from src.core.baselines.conventions import infer_side
from src.core.baselines.costs import ENGINE_SLIPPAGE_PROB, CostSpec
from src.core.baselines.inputs import BarSeries, StrategyTrade
from src.core.baselines.random_entry import Conventions, simulate_baseline
from src.core.fx_rates import is_fx
from src.core.position_sizing import is_crypto


@dataclass(frozen=True)
class RunInputs:
    bars: BarSeries
    trades: list[StrategyTrade]
    costs: CostSpec
    conventions: Conventions
    fill_model: str


def asset_class(instrument: Instrument) -> str | None:
    """The unsupported asset class of ``instrument``, or None for an equity."""
    if isinstance(instrument, FuturesContract):
        return "futures"
    if is_fx(instrument):
        return "spot FX"
    if is_crypto(instrument) or isinstance(instrument, CurrencyPair):
        return "spot crypto"
    if isinstance(instrument, Equity):
        return None
    return type(instrument).__name__


def _num(value: Any) -> float:
    return float(value.as_double()) if hasattr(value, "as_double") else float(value)


def _bar_series(bars: list) -> BarSeries:
    return BarSeries.from_arrays(
        np.array([b.ts_init for b in bars], dtype=np.int64),
        np.array([b.open.as_double() for b in bars]),
        np.array([b.close.as_double() for b in bars]),
    )


def _fill_bars(series: BarSeries, stamps: list[int]) -> np.ndarray:
    """The bar each fill is stamped on: the last bar at or before its timestamp."""
    idx = np.searchsorted(series.ts_ns, np.array(stamps, dtype=np.int64), side="right") - 1
    return np.clip(idx, 0, len(series) - 1)


def _trades(series: BarSeries, positions: list, tick: float) -> tuple[list, Conventions]:
    if not positions:
        return [], Conventions()
    entry_bars = _fill_bars(series, [p.ts_opened for p in positions])
    entry = infer_side(np.array([p.avg_px_open for p in positions]), entry_bars, series, tick)
    closed = [i for i, p in enumerate(positions) if p.is_closed]
    exit_signal: dict[int, int] = {}
    exit_conv, exit_flagged = "close", False
    if closed:
        exit_bars = _fill_bars(series, [positions[i].ts_closed for i in closed])
        prices = np.array([positions[i].avg_px_close for i in closed])
        side = infer_side(prices, exit_bars, series, tick)
        exit_signal = dict(zip(closed, side.signal_bars.tolist()))
        exit_conv, exit_flagged = side.convention, side.flagged
    trades = []
    for i, p in enumerate(positions):
        start = int(entry.signal_bars[i])
        stop = exit_signal.get(i)
        trades.append(
            StrategyTrade(
                entry_bar=start,
                exit_bar=None if stop is None else max(stop, start),
                qty=_num(p.peak_qty),
                entry_price=float(p.avg_px_open),
                exit_price=None if stop is None else float(p.avg_px_close),
                side="LONG" if p.entry == OrderSide.BUY else "SHORT",
                realized_pnl=None if p.realized_pnl is None else _num(p.realized_pnl),
            )
        )
    conv = Conventions(entry.convention, exit_conv, entry.flagged or exit_flagged)
    return trades, conv


def _costs(request: Any, instrument: Instrument, settings: Any) -> CostSpec:
    return CostSpec(
        per_share=float(settings.commission_per_share),
        min_per_order=float(settings.commission_min_per_order),
        max_rate=float(settings.commission_max_rate),
        slippage_per_share=float(settings.slippage_per_share),
        multiplier=float(request.cost_multiplier),
        slippage_prob=ENGINE_SLIPPAGE_PROB,
        tick_size=_num(instrument.price_increment),
        size_increment=_num(instrument.size_increment),
    )


def build_inputs(
    engine: Any, request: Any, bars: list, instrument: Instrument, settings: Any
) -> RunInputs:
    """The baseline's inputs from a finished run of ``instrument`` on ``bars``."""
    series = _bar_series(bars)
    positions = sorted(
        (p for p in engine.cache.positions() if p.instrument_id == instrument.id),
        key=lambda p: p.ts_opened,
    )
    costs = _costs(request, instrument, settings)
    trades, conventions = _trades(series, positions, costs.tick_size)
    return RunInputs(series, trades, costs, conventions, request.fill_model)


def status_only(request: Any, status: str, reason: str) -> dict[str, Any]:
    """A baseline result with no distribution: ``not_supported``, ``no_trades`` or ``error``."""
    return {
        "iterations": request.baseline_iterations,
        "seed": request.baseline_seed,
        "holdout_start": None if request.holdout_start is None else str(request.holdout_start),
        "parts": [{"part": "full", "status": status, "reason": reason}],
    }


def baseline_for_run(
    engine: Any, request: Any, bars: list, instrument: Instrument, settings: Any = None
) -> dict[str, Any] | None:
    """The run's random-entry baseline, or None when ``baseline_iterations`` is 0."""
    if request.baseline_iterations == 0:
        return None
    unsupported = asset_class(instrument)
    if unsupported is not None:
        reason = f"random-entry baseline supports equities only; this is a {unsupported} run"
        return status_only(request, "not_supported", reason)
    inputs = build_inputs(engine, request, bars, instrument, settings or get_settings())
    holdout = None
    if request.holdout_start is not None:
        holdout = pd.Timestamp(request.holdout_start, tz="UTC").value
    result = simulate_baseline(
        inputs.bars,
        inputs.trades,
        inputs.costs,
        starting_balance=float(request.starting_balance),
        conventions=inputs.conventions,
        iterations=request.baseline_iterations,
        seed=request.baseline_seed,
        holdout_start_ns=holdout,
    )
    return {**result, "fill_model": inputs.fill_model}
