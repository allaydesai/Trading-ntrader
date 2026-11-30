"""US equity/ETF price ticks, decided once per load window (SEC Rule 612).

A quote at or above $1.00 ticks in whole cents; under $1.00 it may tick at 0.0001. A Nautilus
instrument has one fixed ``price_increment``, so a backtest gets one tick for its whole
window: 0.0001 if any bar it loads has a low under $1.00, else 0.01. The rule is
deterministic for a given series and window. A window that crosses $1 (split-adjusted
TQQQ 2010-2013) keeps 0.0001 for its above-$1 part too: finer than the real grid there, but
never coarser than it anywhere, so no order is pushed further from its computed price than
the market would allow. See ``openspec/changes/fix-instrument-tick-sizes/design.md``.

Nautilus requires ``price_increment.precision == price_precision`` and rejects bars whose
precision differs from the instrument's, so the tick is padded to the bars' precision
(``0.0100`` at 4 dp). Sub-dollar bars stored at 2 or 3 decimals cannot hold 0.0001; they
get their own finest step (``10^-precision``) and a warning.
"""

from __future__ import annotations

from decimal import Decimal

import structlog
from nautilus_trader.model.instruments import Equity
from nautilus_trader.model.objects import Price

from src.services.futures.contract_specs import decimal_places

logger = structlog.get_logger(__name__)

US_EQUITY_TICK = Decimal("0.01")
US_SUB_DOLLAR_TICK = Decimal("0.0001")
SUB_DOLLAR_BELOW = 1.0
CENT_PLACES = decimal_places(US_EQUITY_TICK)


def equity_tick(min_low: float | None) -> Decimal:
    """0.0001 when the window's lowest price is under $1.00, else 0.01 (also for ``None``)."""
    if min_low is not None and min_low < SUB_DOLLAR_BELOW:
        return US_SUB_DOLLAR_TICK
    return US_EQUITY_TICK


def window_min_low(bars) -> float | None:
    """The lowest bar low in ``bars``, or ``None`` when the bars carry no readable lows."""
    try:
        lowest = min(bar.low.as_double() for bar in bars)
    except (AttributeError, TypeError, ValueError):  # test doubles, empty input
        return None
    return float(lowest) if isinstance(lowest, (int, float)) else None


def equity_price_increment(precision: int, tick: Decimal = US_EQUITY_TICK) -> Price:
    """``tick`` at ``precision``, e.g. ``0.0100`` for the cent at 4 decimals.

    Raises:
        ValueError: ``precision`` is under 2, too few decimals for a cent.
    """
    if precision < CENT_PLACES:
        raise ValueError(
            f"Equity bars carry {precision} price decimals, too few for the "
            f"{US_EQUITY_TICK} tick (need at least {CENT_PLACES}); the catalog "
            "stores each file at its most decimals, so such a file holds only round prices."
        )
    if decimal_places(tick) > precision:
        logger.warning(
            "equity_sub_dollar_tick_coarsened",
            tick=str(tick),
            price_precision=precision,
            used=str(Decimal(1).scaleb(-precision)),
        )
        tick = Decimal(1).scaleb(-precision)
    return Price(tick, precision)


def window_price_increment(bars, precision: int) -> Price:
    """The increment for an equity whose run loads ``bars`` at ``precision``."""
    return equity_price_increment(precision, equity_tick(window_min_low(bars)))


def repad_equity(instrument: Equity, precision: int, increment: Price | None = None) -> Equity:
    """``instrument`` at ``precision`` and ``increment``, with every other field kept.

    The stored instrument is copied, not re-synthesised: lot size, quantity limits, margins,
    fees, ISIN, timestamps, tick scheme and ``info`` all carry over, so a tick correction
    changes nothing but the price grid. ``increment`` is the corrected tick (a USD equity's
    window tick, already at ``precision``). Without it the instrument keeps its own tick,
    padded to ``precision`` (``0.05`` -> ``0.0500``), as for equities outside the US tick
    rule (non-USD listings).

    Raises:
        ValueError: ``increment`` is not at ``precision``, or (without ``increment``) the
            instrument's tick needs more decimals than ``precision``.
    """
    if increment is None:
        tick = instrument.price_increment.as_decimal()
        if decimal_places(tick) > precision:
            raise ValueError(
                f"{instrument.id} ticks at {tick}, finer than its bars' {precision} price decimals."
            )
        increment = Price(tick, precision)
    elif increment.precision != precision:
        raise ValueError(f"{instrument.id}: increment {increment} is not at {precision} decimals.")
    # Built directly: Equity.from_dict(Equity.to_dict(...)) drops max/min_quantity in 1.220.
    return Equity(
        instrument_id=instrument.id,
        raw_symbol=instrument.raw_symbol,
        currency=instrument.quote_currency,
        price_precision=precision,
        price_increment=increment,
        lot_size=instrument.lot_size,
        ts_event=instrument.ts_event,
        ts_init=instrument.ts_init,
        max_quantity=instrument.max_quantity,
        min_quantity=instrument.min_quantity,
        margin_init=instrument.margin_init,
        margin_maint=instrument.margin_maint,
        maker_fee=instrument.maker_fee,
        taker_fee=instrument.taker_fee,
        isin=instrument.isin,
        tick_scheme_name=instrument.tick_scheme_name,
        info=instrument.info,
    )
