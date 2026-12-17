"""Custom fill models for realistic backtest execution.

``GapAwareFillModel`` corrects two artifacts of the Nautilus ``SimulatedExchange``
when matching against L1 daily-bar data (verified against nautilus_trader 1.220):

1. **Stop-market gap fills** — the engine fills a triggered stop-market order at
   its trigger price even when the bar *opens* beyond it (an overnight gap),
   overstating stop protection and understating tail losses. This model fills
   such stops at the bar's open; stops reached intrabar still fill at the
   trigger (the standard modeling assumption).
2. **Next-open market orders** — ``TimeInForce.AT_THE_OPEN`` market orders are not
   supported by the simulated exchange, and a market order submitted from
   ``on_bar(T)`` is matched in the same bar, at T's close. A fill model can only
   reprice that fill, not move it to a later bar (an empty book rejects the order).

   So a gap-aware venue also gets **next-bar execution** (``gap_aware_venue_options``):
   a 1 ns ``LatencyModel`` keeps every command sent while bar T is handled in flight,
   and ``NextBarExecutionModule`` releases them at the start of bar T+1, before the
   matching engine sees T+1's prices. A market order tagged ``NEXT_OPEN_TAG`` (an entry
   or an exit; ``MOO_EXIT_TAG`` is an alias) then fills at the open of the bar it
   executes on (T+1), and the fill, the position change and any realised P&L all carry
   T+1's timestamp. The strategy-side helpers are in ``src/core/next_open.py``.

   Limit, stop and cancel commands behave as before: when they are released the book
   still holds T's close, and nothing has traded since. An *untagged* market order on
   a gap-aware venue fills at T's close but is stamped on T+1. A next-open order
   signalled on the final bar has no next bar and does not fill. A next-open order
   cancelled before release does not fill either (``NextBarExecutionModule``). Nautilus
   processes every venue after each data point, so every instrument in a gap-aware run
   must have bars at the same timestamps (``bind_fill_model`` checks).

A ``NEXT_OPEN``-tagged fill is snapped to the instrument's ``price_increment``
(``snap_against``): the engine only rounds to ``price_precision``, which leaves an off-tick
open (a 0.25-tick future, a 0.05-tick price band) off the tick. An order tagged only with the
older ``MOO_EXIT`` alias, and a gapped stop, keep their previous precision-only price, so
existing strategies fill exactly as before.

``bind_fill_model`` registers what the model needs before the run (the orchestrator
calls it): the engine clock (to know which bar is being matched) and the bar series
(to look up bar opens). Without them it degrades to the default engine fill logic.
All other order types pass through untouched.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Any, Sequence

from nautilus_trader.backtest.config import SimulationModuleConfig
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.backtest.models import FillModel, LatencyModel
from nautilus_trader.backtest.modules import SimulationModule
from nautilus_trader.common.component import Clock, Logger
from nautilus_trader.core.data import Data
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import Bar, BookOrder, QuoteTick
from nautilus_trader.model.enums import BookType, OrderSide, OrderStatus, OrderType
from nautilus_trader.model.events import OrderPendingCancel, OrderSubmitted
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import Order

# Strategies tag market orders (entries or exits) with this to fill at the next bar's open.
NEXT_OPEN_TAG = "NEXT_OPEN"
# The original exit-only name; an accepted alias of NEXT_OPEN_TAG.
MOO_EXIT_TAG = "MOO_EXIT"
NEXT_OPEN_TAGS = frozenset({NEXT_OPEN_TAG, MOO_EXIT_TAG})

# Effectively infinite book depth so the simulated level always fills in full.
_UNLIMITED_SIZE = 1_000_000_000


def is_next_open(order: Order) -> bool:
    """True for a market order tagged to fill at the next bar's open."""
    return order.order_type == OrderType.MARKET and bool(
        NEXT_OPEN_TAGS.intersection(getattr(order, "tags", None) or ())
    )


def snap_to_tick(
    value: float | Decimal, increment: Price, rounding: str = ROUND_HALF_EVEN
) -> Price:
    """``value`` rounded to a whole number of ``increment`` ticks, at the increment's precision.

    ``rounding`` is a ``decimal`` rounding mode (nearest tick by default). A float goes through
    its shortest ``repr``, so binary noise (``0.1 + 0.2``) does not move an on-tick price.
    """
    tick = increment.as_decimal()
    ticks = (Decimal(str(value)) / tick).quantize(Decimal(1), rounding=rounding)
    # Built at the increment's own precision: ``as_decimal`` drops padded zeros (0.010).
    return Price.from_str(f"{ticks * tick:.{increment.precision}f}")


def snap_against(value: float | Decimal, increment: Price, side: OrderSide) -> Price:
    """``value`` on the nearest tick, an exact half tick against the order (buy up, sell down).

    Sign-aware: a negative price (a spread, a negative future) rounds the same way.
    """
    half = increment.as_decimal() / 2
    shifted = Decimal(str(value)) + (half if side == OrderSide.BUY else -half)
    return snap_to_tick(shifted, increment, ROUND_FLOOR if side == OrderSide.BUY else ROUND_CEILING)


class GapAwareFillModel(FillModel):
    """Fill model with realistic overnight-gap handling for daily-bar backtests.

    Accepts the same probabilistic parameters as ``FillModel``; they apply to
    the order types this model does not intercept.
    """

    def __init__(
        self,
        prob_fill_on_limit: float = 1.0,
        prob_fill_on_stop: float = 1.0,
        prob_slippage: float = 0.0,
        random_seed: int | None = None,
    ) -> None:
        super().__init__(
            prob_fill_on_limit=prob_fill_on_limit,
            prob_fill_on_stop=prob_fill_on_stop,
            prob_slippage=prob_slippage,
            random_seed=random_seed,
        )
        self._clock: Clock | None = None
        self._bar_ts: dict[str, list[int]] = {}
        self._bar_opens: dict[str, list[Decimal]] = {}
        self._tick_sizes: dict[tuple[str, int], Decimal] = {}
        self.release = NextOpenRelease(self)

    def register_clock(self, clock: Clock) -> None:
        """Register the engine clock (``engine.kernel.clock``) used for bar lookup."""
        self._clock = clock

    def register_bars(self, bars: Sequence[Bar]) -> None:
        """Register the bar series so bar opens can be looked up at fill time."""
        opens_by_ts: dict[str, dict[int, Decimal]] = defaultdict(dict)
        for key, ts_list in self._bar_ts.items():
            opens_by_ts[key] = dict(zip(ts_list, self._bar_opens[key]))
        for bar in bars:
            key = str(bar.bar_type.instrument_id)
            # Keyed by ts_init: the engine sets its clock to each bar's ts_init. Exact
            # (Decimal): a float can move an exact half tick across the tie.
            opens_by_ts[key][bar.ts_init] = bar.open.as_decimal()
            volume = getattr(bar, "volume", None)
            if volume is not None:  # the liquidity Nautilus gives each of the bar's ticks
                self._tick_sizes[(key, bar.ts_init)] = volume.as_decimal() / 4
        for key, by_ts in opens_by_ts.items():
            ordered = sorted(by_ts.items())
            self._bar_ts[key] = [ts for ts, _ in ordered]
            self._bar_opens[key] = [open_ for _, open_ in ordered]

    def get_orderbook_for_fill_simulation(
        self,
        instrument: Instrument,
        order: Order,
        best_bid: Price,
        best_ask: Price,
    ) -> OrderBook | None:
        """Return a one-level book at the corrected price, or None for default logic.

        An empty book (no fill) goes to a closed order, to a next-open order cancelled
        before release (cancelled at its venue here, so the run sees ``OrderCanceled``), and
        to a next-open order released with no bar at the clock (a timer between bars drained
        the queue): the engine rejects it rather than fill it at the previous bar's close.
        """
        if order.is_closed:
            return _empty_book(instrument)
        if is_next_open(order) and self._knows(order):
            now = self._clock.timestamp_ns()  # type: ignore[union-attr]  # _knows: bound
            if order.status == OrderStatus.PENDING_CANCEL and _before(order, _CANCEL, now):
                self.release.cancel(order)  # requested before this bar opened
                return _empty_book(instrument)
            if self._fill_price_for(order) is None or not _before(order, _SUBMIT, now):
                return _empty_book(instrument)  # no bar now, or sent after seeing this open
        elif self.release.unopened(order.instrument_id):
            # A reply in another instrument's opening release: this book still holds the
            # previous close, so it gets no liquidity (a market order is rejected).
            return _empty_book(instrument)
        fill_price = self._fill_price_for(order)
        if fill_price is None:
            return None
        # Only next-open market orders tagged NEXT_OPEN; MOO_EXIT-only and stops: as before.
        snap = is_next_open(order) and NEXT_OPEN_TAG in (order.tags or ())
        return self._single_level_book(instrument, order.side, fill_price, snap=snap)

    def tick_size(self, instrument_id: Any, ts: int) -> Decimal | None:
        """The liquidity of each tick Nautilus derives from the bar at ``ts`` (volume / 4)."""
        return self._tick_sizes.get((str(instrument_id), ts))

    def _knows(self, order: Order) -> bool:
        """Bound to the engine clock and to bars for the order's instrument."""
        return self._clock is not None and bool(self._bar_ts.get(str(order.instrument_id)))

    def open_at(self, instrument_id: Any, ts: int) -> Decimal | None:
        """The open of ``instrument_id``'s bar stamped ``ts``, or None."""
        key = str(instrument_id)
        if key not in self._bar_ts:
            return None
        return self._open_at(self._bar_ts[key], self._bar_opens[key], ts)

    def _fill_price_for(self, order: Order) -> Decimal | None:
        """Corrected fill price for the order, or None to use default engine logic."""
        if self._clock is None:
            return None
        ts_list = self._bar_ts.get(str(order.instrument_id))
        if not ts_list:
            return None
        opens = self._bar_opens[str(order.instrument_id)]
        now = self._clock.timestamp_ns()

        if order.order_type == OrderType.STOP_MARKET:
            bar_open = self._open_at(ts_list, opens, now)
            if bar_open is None:
                return None
            return self._stop_fill_price(order.side, order.trigger_price.as_decimal(), bar_open)

        if is_next_open(order):
            # Next-bar execution releases the order as bar T+1 starts, so the clock reads
            # T+1: fill at its open. No bar at the clock: the default fill.
            return self._open_at(ts_list, opens, now)

        return None

    @staticmethod
    def _stop_fill_price(side: OrderSide, trigger: Any, bar_open: Any) -> Any:
        """Trigger price intrabar; the bar's open when price gapped through it."""
        if side == OrderSide.SELL:
            return min(trigger, bar_open)
        return max(trigger, bar_open)

    @staticmethod
    def _open_at(ts_list: Sequence[int], opens: Sequence[Any], ts: int) -> Any:
        """Open of the bar at exactly ``ts``, or None if unknown."""
        i = bisect_left(ts_list, ts)
        if i < len(ts_list) and ts_list[i] == ts:
            return opens[i]
        return None

    @staticmethod
    def _single_level_book(
        instrument: Instrument, side: OrderSide, price: Any, snap: bool = False
    ) -> OrderBook:
        """One opposing level of effectively infinite size at ``price``.

        With ``snap`` the level sits on the instrument's tick, an exact half tick against the
        order (a buy up, a sell down); without, at ``price_precision`` as Nautilus builds it.
        """
        level_price = (
            snap_against(price, instrument.price_increment, side)
            if snap
            else Price(float(price), instrument.price_precision)
        )
        book = OrderBook(instrument_id=instrument.id, book_type=BookType.L2_MBP)
        level = BookOrder(
            side=OrderSide.BUY if side == OrderSide.SELL else OrderSide.SELL,
            price=level_price,
            size=Quantity(_UNLIMITED_SIZE, instrument.size_precision),
            order_id=1,
        )
        book.add(level, 0, 0)
        return book


_SUBMIT, _CANCEL = OrderSubmitted, OrderPendingCancel


def _before(order: Order, event_type: type[Any], now: int) -> bool:
    """The order's last ``event_type`` event (submit, cancel request) came before ``now``.

    An order sent, or a cancel requested, while this bar's open is being released (after
    seeing it) is not "before": next-open orders fill, and are cancelled, only at an open
    the strategy had not seen. With no submit event the order's creation time stands in.
    """
    stamps = [e.ts_event for e in order.events if isinstance(e, event_type)]
    if not stamps:
        return event_type is _SUBMIT and order.ts_init < now
    return bool(stamps[-1] < now)


def _empty_book(instrument: Instrument) -> OrderBook:
    return OrderBook(instrument_id=instrument.id, book_type=BookType.L2_MBP)


# Release passes with zero latency: the release itself, then what strategies send in reply to
# its fills (a stop from the fill), then replies to those.
_RELEASE_PASSES = 3
_NEXT_BAR_LATENCY = LatencyModel(base_latency_nanos=1)
_RELEASE_LATENCY = LatencyModel(base_latency_nanos=0)


class NextOpenRelease:
    """Releases each bar's next-open orders before any venue matches the bar.

    One per gap-aware fill model, so one per run: every venue's ``NextBarExecutionModule``
    registers its exchange here and calls :meth:`release` as its bars start. The first call
    at a timestamp does the work for every venue, because Nautilus drains every venue's queue
    after each data point and the first bar's drain would otherwise release the rest.

    For a venue with a next-open order in flight it lowers the latency to zero and: processes
    the queued commands in the order sent (cancels included; next-open orders fill at the
    open, priced by the fill model; other orders see the previous close, as before; a cancel
    is honoured only if it was requested before this bar opened); quotes each waiting
    instrument at its open with the liquidity of the bar's open tick (matching engine only,
    unseen by strategies), which matches resting orders there as the bar's open would; then
    processes what strategies
    sent in reply, so a stop placed from the fill rests before the bar's high, low and close
    are matched (one already through the open is rejected, as Nautilus does). A next-open
    order sent in reply is rejected by the fill model (it was sent after this open), and so is
    a reply market order on an instrument of the venue that was not opened (its book still
    holds the previous close). While a venue releases, :meth:`releasing` is true; the margin
    gate refuses price-sensitive market entries sent then (they would trade at an open it
    cannot see). The latency goes back to 1 ns before strategies see the bar.
    """

    def __init__(self, fill_model: GapAwareFillModel) -> None:
        self._fill_model = fill_model
        self._exchanges: dict[str, Any] = {}
        self._released_ts: int | None = None
        self._releasing: str | None = None  # venue whose opening release is running
        self._opened: set[str] | None = None  # its opened instruments, in the reply phase

    def register(self, exchange: Any) -> None:
        """Register a gap-aware venue's ``SimulatedExchange``."""
        self._exchanges[str(exchange.id)] = exchange

    def releasing(self, venue: Any) -> bool:
        """True while ``venue``'s opening release runs (orders sent now see a new open)."""
        return self._releasing is not None and self._releasing == str(venue)

    def unopened(self, instrument_id: Any) -> bool:
        """In the reply phase of its venue's release, but this instrument was not opened."""
        return (
            self._opened is not None
            and self.releasing(instrument_id.venue)
            and str(instrument_id) not in self._opened
        )

    def cancel(self, order: Order) -> None:
        """Cancel ``order`` at its venue's matching engine (its submit is being processed)."""
        exchange = self._exchanges.get(str(order.instrument_id.venue))
        if exchange is not None:
            exchange.get_matching_engine(order.instrument_id).cancel_order(order)

    def release(self, ts: int) -> None:
        """Open the bars at ``ts`` for waiting next-open orders and release them (once)."""
        if ts == self._released_ts:
            return
        self._released_ts = ts
        for exchange in self._exchanges.values():
            waiting = self._waiting_instruments(exchange, ts)
            if not waiting:
                continue
            exchange.set_latency_model(_RELEASE_LATENCY)
            self._releasing = str(exchange.id)
            try:
                # Commands first, in the order sent (a cancel before the open can match its
                # order); next-open fills are priced at the open by the fill model.
                exchange.process(ts)
                # Open only the waiting instruments, with the liquidity of the bar's open tick;
                # a reply on any other instrument of the venue gets no liquidity (fill model).
                for instrument_id in waiting:
                    self._quote_open(exchange, instrument_id, ts)
                self._opened = {str(i) for i in waiting}
                # Then what strategies sent in reply, against the opened books.
                for _ in range(_RELEASE_PASSES - 1):
                    exchange.process(ts)
            finally:
                self._releasing = None
                self._opened = None
                exchange.set_latency_model(_NEXT_BAR_LATENCY)

    def _waiting_instruments(self, exchange: Any, ts: int) -> list[Any]:
        """Instruments with a next-open order in flight and a bar at ``ts``."""
        waiting: dict[str, Any] = {}
        for order in exchange.cache.orders_inflight(venue=exchange.id):
            if order.is_closed or not is_next_open(order):
                continue
            if self._fill_model.open_at(order.instrument_id, ts) is not None:
                waiting[str(order.instrument_id)] = order.instrument_id
        return list(waiting.values())

    def _quote_open(self, exchange: Any, instrument_id: Any, ts: int) -> None:
        """Move the instrument's book to its open (matching engine only, unseen by strategies)."""
        instrument = exchange.cache.instrument(instrument_id)
        open_ = self._fill_model.open_at(instrument_id, ts)
        if instrument is None or open_ is None:
            return
        price = Price(float(open_), instrument.price_precision)
        tick = self._fill_model.tick_size(instrument_id, ts)
        lot = instrument.size_increment.as_decimal()
        size = Quantity(
            float(max(tick, lot)) if tick is not None else 1.0, instrument.size_precision
        )
        quote = QuoteTick(instrument.id, price, price, size, size, ts, ts)
        exchange.get_matching_engine(instrument_id).process_quote_tick(quote)


class NextBarExecutionModule(SimulationModule):
    """Release the venue's in-flight commands at the start of each bar.

    Paired with a 1 ns ``LatencyModel`` (see ``gap_aware_venue_options``): commands sent
    while bar T is handled stay in flight past T, and ``pre_process`` (called by the
    exchange before it matches bar T+1) processes them, stamped with T+1's time. Limit, stop
    and cancel commands then see T's close. A bar that releases next-open orders goes through
    ``NextOpenRelease`` first. A stop already through the market on arrival is rejected, as
    Nautilus does by default.

    A next-open order cancelled before release is in flight with its cancel, submit first,
    and a market order matches on arrival. ``GapAwareFillModel`` therefore cancels it at its
    venue when its submit arrives and gives it no liquidity. The queued cancel then finds
    nothing to cancel (``OrderCancelRejected``, "not found"), and Nautilus logs one "no fills
    from book" error for the submit; the order stays ``CANCELED`` with no fill.
    """

    def __init__(self, fill_model: GapAwareFillModel) -> None:
        super().__init__(SimulationModuleConfig())
        self._release = fill_model.release

    def pre_process(self, data: Data) -> None:
        """Process every command due by this bar before its prices are matched."""
        self._release.register(self.exchange)
        if isinstance(data, Bar):
            self._release.release(data.ts_init)
        self.exchange.process(data.ts_init)

    def process(self, ts_now: int) -> None:
        """Nothing to do after commands are processed."""

    def log_diagnostics(self, logger: Logger) -> None:
        """No diagnostics."""

    def reset(self) -> None:
        """Stateless."""


def gap_aware_venue_options(fill_model: FillModel) -> dict[str, Any]:
    """Extra ``add_venue`` arguments for ``fill_model``: next-bar execution if gap-aware.

    Any other fill model gets none, so its venue is set up exactly as before.
    """
    if not isinstance(fill_model, GapAwareFillModel):
        return {}
    return {
        "latency_model": LatencyModel(base_latency_nanos=1),
        "modules": [NextBarExecutionModule(fill_model)],
    }


def bind_fill_model(fill_model: FillModel, engine: BacktestEngine, bars: Sequence[Bar]) -> None:
    """Register the engine clock and ``bars`` with a gap-aware model; no-op for others.

    Raises:
        ValueError: Two instruments in the run have bars at different timestamps. Nautilus
            processes every venue after each data point, so any bar releases in-flight
            commands; an MOO exit would be released on another instrument's bar (even on
            another venue) and filled at a stale price.
    """
    if isinstance(fill_model, GapAwareFillModel):
        check_bar_alignment(bars)
        fill_model.register_clock(engine.kernel.clock)
        fill_model.register_bars(bars)


def check_bar_alignment(bars: Sequence[Bar]) -> None:
    """Every instrument in the run must have bars at the same ``ts_init`` timestamps."""
    series: dict[str, set[int]] = defaultdict(set)
    for bar in bars:
        series[str(bar.bar_type.instrument_id)].add(bar.ts_init)
    if len({frozenset(ts) for ts in series.values()}) > 1:
        raise ValueError(
            "fill_model gap_aware needs every instrument in the run to have bars at the same "
            f"timestamps ({', '.join(sorted(series))} differ); use the default fill model"
        )
