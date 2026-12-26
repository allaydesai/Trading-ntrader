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
        if not opts_in(order) or self._is_exit(order):
            return
        if not filled_after_signal(order, event):
            self.log.error("next-open entry filled on its signal bar: is fill_model gap_aware?")
        bracket = bracket_from_fill(
            self.instrument, order.side, event.last_px, stop_distance, target_distance
        )
        exit_side = OrderSide.SELL if order.side == OrderSide.BUY else OrderSide.BUY
        # Both legs reduce-only and tied to the position: neither can open a reverse
        # position (Nautilus cancels a reduce-only leg once the position is flat).
        self._stop = self.order_factory.stop_market(
            self.instrument.id, exit_side, order.filled_qty, bracket.stop, reduce_only=True
        )
        self._target = self.order_factory.limit(
            self.instrument.id,
            exit_side,
            order.filled_qty,
            bracket.target,
            reduce_only=True,
            tags=[NEXT_OPEN_TAG],  # matched only against bars it was live for
        )
        self.submit_order(self._stop, position_id=event.position_id)
        self.submit_order(self._target, position_id=event.position_id)
        # They reach the venue with the next bar (see "Stops and targets" below). No OCO
        # link is set (OrderFactory.stop_market/limit take none), so when one leg fills,
        # cancel the other: self.cancel_order(self._target or self._stop).

Edge cases:

- **No next bar:** an entry sent on the last bar of the data never fills (it stays
  ``SUBMITTED``) and opens no position.
- **Gaps:** the fill is the next bar's open wherever it gapped to (before the venue's
  configured slippage), so stops and targets should be computed from the fill
  (``bracket_from_fill``), not from the signal close.
- **Stops and targets activate on the following bar.** The entry fills as bar N+1 starts;
  orders submitted from ``on_order_filled`` are in flight like any other command and reach
  the venue at the start of N+2, so bar N+1's high, low and close are not protected. A stop
  that N+1 has already closed through arrives triggered and is rejected (Nautilus' default):
  handle ``OrderRejected``, for example with a next-open exit. A limit target tagged
  ``NEXT_OPEN`` is matched only against N+2's own prices (never at N+1's stale close); an
  untagged one is matched on arrival against N+1's close. Either fills at N+2's open if N+2
  opens beyond it. A tagged IOC/FOK target is cancelled on arrival, even then. A
  ``NEXT_OPEN`` market order sent from ``on_order_filled`` fills at N+2's open.
- **Order lists protect the entry bar.** Orders sent *with* the entry, as its children, do not
  wait a bar: give ``order_factory.bracket`` ``entry_tags=[NEXT_OPEN_TAG]``, or link a stop
  alone to the entry (one-triggers-other). The entry fills at N+1's open and the children are
  matched against N+1's own prices; if N+1 opens beyond the stop or the target, both fill at
  that open. The price is that the levels must be chosen on bar N, before the fill is known, so
  the risk per share differs from the plan by the gap.
- **Cancelled signal:** ``cancel_order`` on the signal bar (or anywhere before the next bar
  is processed) cancels the entry before it can fill: the order ends ``CANCELED``. A
  "not found" ``OrderCancelRejected`` and one Nautilus "no fills from book" error follow. A
  cancel requested after the open (from a fill callback) is too late; the order fills.
- **Timers between bars:** a time alert or internally aggregated bar firing between the
  signal bar and the next bar releases the order early; it is rejected, never filled at the
  signal close.
- **Sent after the next bar opened:** bars are stamped at their close, so the next bar opens
  before the engine reaches it (one step earlier intraday, one session earlier for a daily
  bar stamped at its session close: US equities 09:30 New York, CME the previous 18:00, FX
  and crypto a full day; a full day for any other daily stamp). An entry
  sent from a timer after that open (a noon alert during the session) is rejected, never
  filled at the earlier open; one sent before it (from ``on_bar`` at the previous close, or a
  timer before the session) fills at the open. A cancel counts the same way.
- **Spot FX and spot crypto:** on a gap-aware venue the margin gate refuses ``NEXT_OPEN``
  entries (their margin moves with a price unknown at submit).
- **Weekly bars from daily bars:** a strategy subscribed to Nautilus' internal aggregation
  (``<id>-1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL``) fills at the first daily open after the
  week. The daily bars must be stamped at their close; stamped at the open, the aggregator
  folds the next week's first day into the closing week. The weekly bar is emitted at Monday
  00:00 UTC: US equities (Monday opens 09:30 New York) fill at Monday's open, while CME
  futures and spot FX, whose Monday session opened on Sunday evening, are rejected.

Backtest only: a live venue does not read the tag. Exits can use the same tag. Orders tagged
only with the older ``MOO_EXIT_TAG`` fill at the next open as before, without any of the
opt-in behaviour above (no tick snapping, cancel, timer or margin rules). One exception: such
an order sent after the bar it is released on opened (a mixed-timeframe run releasing it on a
coarser bar, such as a crypto daily bar closing before the hourly one) is not repriced to that
earlier open; it takes the venue's default fill.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, TypeAlias

from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.events import OrderSubmitted
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import MarketOrder, Order

from src.core.fill_models import NEXT_OPEN_TAG, is_next_open, opts_in, snap_to_tick

__all__ = [
    "NEXT_OPEN_TAG",
    "Bracket",
    "bracket_from_fill",
    "filled_after_signal",
    "is_next_open",
    "next_open_market_order",
    "opts_in",
]

Number: TypeAlias = Price | Decimal | float | int
_AUCTION = (TimeInForce.AT_THE_OPEN, TimeInForce.AT_THE_CLOSE)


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

    Raises:
        ValueError: ``time_in_force`` is ``AT_THE_OPEN`` or ``AT_THE_CLOSE`` (the simulated
            exchange never fills auction market orders).
    """
    if kwargs.get("time_in_force") in _AUCTION:
        raise ValueError(
            "auction time in force (AT_THE_OPEN / AT_THE_CLOSE) is not supported by the "
            "simulated exchange: such an order never fills; the NEXT_OPEN tag gives next-open "
            "execution with a supported time in force"
        )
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
    """True when ``fill`` (an ``OrderFilled``) came after the bar the order was submitted on.

    A next-open order filled on its own signal bar means the venue has no next-bar
    execution (the run's fill model is not ``gap_aware``), so it filled at that bar's close.
    The submit time is used, not the creation time: an order built earlier and sent on a
    later signal bar is judged by that later bar.
    """
    submitted = [e.ts_event for e in order.events if isinstance(e, OrderSubmitted)]
    sent = submitted[-1] if submitted else order.ts_init
    return bool(fill.ts_event > sent)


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
