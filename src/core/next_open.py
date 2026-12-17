"""Next-bar-open entries for backtest strategies (opt-in).

A strategy that decides on a bar's close cannot honestly trade at that close: the close is
only known once the bar is over. With these helpers it enters at the **next** bar's open
instead, so a signal on bar N fills at bar N+1's open price, never at N's close.

Opting in takes two steps, and both are required:

1. Send the entry with :func:`next_open_market_order` (a market order tagged
   ``NEXT_OPEN_TAG``), from ``on_bar`` or any other handler.
2. Run the backtest on a gap-aware venue: a config's ``backtest.fill_model: gap_aware``. Its
   next-bar execution releases the order as bar N+1 starts and ``GapAwareFillModel`` fills
   it at N+1's open, snapped to the instrument's tick (``src/core/fill_models.py``).

On any other venue the order fills at N's close; :func:`filled_after_signal` lets a strategy
notice that. Strategies that use neither step are unaffected.

Typical use::

    def on_bar(self, bar: Bar) -> None:
        if self._entry_signal(bar):
            order = next_open_market_order(
                self.order_factory, self.instrument.id, OrderSide.BUY, quantity
            )
            self.submit_order(order)

    def on_order_filled(self, event: OrderFilled) -> None:
        order = self.cache.order(event.client_order_id)
        if not is_next_open(order) or self._is_exit(order):
            return
        if not filled_after_signal(order, event):
            self.log.error("next-open entry filled on its signal bar: is fill_model gap_aware?")
        bracket = bracket_from_fill(
            self.instrument, order.side, event.last_px, stop_distance, target_distance
        )
        # submit a stop-market at bracket.stop and a limit at bracket.target, opposite side

Edge cases:

- **No next bar:** an entry sent on the last bar of the data never fills (it stays
  ``SUBMITTED``) and opens no position.
- **Gaps:** the fill is the next bar's open wherever it gapped to (before the venue's
  configured slippage), so stops and targets should be computed from the fill
  (``bracket_from_fill``), not from the signal close. A stop submitted from
  ``on_order_filled`` rests before the fill bar's high, low and close are matched (one at or
  through the open is rejected, as Nautilus does; keep the distance wider than the
  slippage). A next-open order sent from ``on_order_filled`` is rejected: it was sent after
  seeing the open it would fill at.
- **Cancelled signal:** ``cancel_order`` on the signal bar (or anywhere before the next bar
  is processed) cancels the entry before it can fill: the order ends ``CANCELED``. A
  "not found" ``OrderCancelRejected`` and one Nautilus "no fills from book" error follow. A
  cancel requested after the open (from a fill callback) is too late; the order fills.
- **Timers between bars:** a time alert or internally aggregated bar firing between the
  signal bar and the next bar releases the order early; it is rejected, never filled at the
  signal close.
- **Spot FX and spot crypto:** on a gap-aware venue the margin gate refuses next-open entries
  (their margin moves with a price unknown at submit).
- **Weekly bars from daily bars:** a strategy subscribed to Nautilus' internal aggregation
  (``<id>-1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL``) fills at the first daily open after the
  week. The daily bars must be stamped at their close; stamped at the open, the aggregator
  folds the next week's first day into the closing week.

Backtest only: a live venue does not read the tag. Exits can use the same tag
(``MOO_EXIT_TAG`` is the older, exit-only alias).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, TypeAlias

from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import MarketOrder, Order

from src.core.fill_models import NEXT_OPEN_TAG, is_next_open, snap_to_tick

__all__ = [
    "NEXT_OPEN_TAG",
    "Bracket",
    "bracket_from_fill",
    "filled_after_signal",
    "is_next_open",
    "next_open_market_order",
]

Number: TypeAlias = Price | Decimal | float | int


@dataclass(frozen=True)
class Bracket:
    """Protective prices for a position, on the instrument's tick."""

    stop: Price
    target: Price | None


def next_open_market_order(
    order_factory: OrderFactory,
    instrument_id: InstrumentId,
    order_side: OrderSide,
    quantity: Quantity,
    *,
    tags: list[str] | None = None,
    **kwargs: Any,
) -> MarketOrder:
    """A market order that fills at the next bar's open on a gap-aware venue.

    ``tags`` are kept after ``NEXT_OPEN_TAG``; other keyword arguments go to
    ``OrderFactory.market`` (``time_in_force``, ``reduce_only`` and so on).
    """
    return order_factory.market(
        instrument_id, order_side, quantity, tags=[NEXT_OPEN_TAG, *(tags or [])], **kwargs
    )


def bracket_from_fill(
    instrument: Instrument,
    entry_side: OrderSide,
    fill_price: Number,
    stop_distance: Number,
    target_distance: Number | None = None,
) -> Bracket:
    """Stop (and target) ``distance`` away from the entry's fill price, on the tick.

    Each price snaps toward the fill price: a long's stop up and its target down, a short's
    stop down and its target up. So the stop is never wider than asked, and the target never
    further away.

    Raises:
        ValueError: ``entry_side`` is not BUY or SELL, a distance is not positive, or a
            distance is under one tick (it would snap onto the fill price).
    """
    if entry_side not in (OrderSide.BUY, OrderSide.SELL):
        raise ValueError(f"entry side must be BUY or SELL, was {entry_side!r}")
    fill = _decimal(fill_price)
    direction = 1 if entry_side == OrderSide.BUY else -1
    stop = _toward_fill(instrument, fill, -direction * _distance(stop_distance))
    target = None
    if target_distance is not None:
        target = _toward_fill(instrument, fill, direction * _distance(target_distance))
    return Bracket(stop=stop, target=target)


def filled_after_signal(order: Order, fill: Any) -> bool:
    """True when ``fill`` (an ``OrderFilled``) came after the bar the order was created on.

    A next-open order filled on its own signal bar means the venue has no next-bar
    execution (the run's fill model is not ``gap_aware``), so it filled at that bar's close.
    """
    return bool(fill.ts_event > order.ts_init)


def _decimal(value: Number) -> Decimal:
    return Decimal(str(value))


def _distance(value: Number) -> Decimal:
    distance = _decimal(value)
    if distance <= 0:
        raise ValueError(f"stop and target distances must be positive, was {value}")
    return distance


def _toward_fill(instrument: Instrument, fill: Decimal, offset: Decimal) -> Price:
    """``fill + offset`` snapped toward ``fill``; refused unless it stays on its side of it.

    Compared with the actual fill, not its nearest tick: an off-tick fill (101.02 on a 0.05
    tick) would otherwise get a stop snapped up to 101.05, above the long entry.
    """
    rounding = ROUND_CEILING if offset < 0 else ROUND_FLOOR
    price = snap_to_tick(fill + offset, instrument.price_increment, rounding)
    level = price.as_decimal()
    if (offset < 0 and level >= fill) or (offset > 0 and level <= fill):
        raise ValueError(
            f"distance {abs(offset)} is under one tick ({instrument.price_increment}) "
            f"of {instrument.id} from the fill {fill}"
        )
    return price
