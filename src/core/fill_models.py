"""Custom fill models for realistic backtest execution.

``GapAwareFillModel`` corrects three artifacts of the Nautilus ``SimulatedExchange``
when matching against L1 daily-bar data (verified against nautilus_trader 1.221):

1. **Stop-market gap fills** — the engine fills a triggered stop-market order at
   its trigger price even when the bar *opens* beyond it (an overnight gap),
   overstating stop protection and understating tail losses. This model fills
   such stops at the bar's open; stops reached intrabar still fill at the
   trigger (the standard modeling assumption).
2. **Next-open market orders** — ``TimeInForce.AT_THE_OPEN`` market orders are not
   supported by the simulated exchange, and a market order submitted from
   ``on_bar(T)`` is matched in the same bar, at T's close. A fill model can only
   reprice that fill, not move it to a later bar (one it withholds is rejected).

   So a gap-aware venue also gets **next-bar execution** (``gap_aware_venue_options``):
   a 1 ns ``LatencyModel`` keeps every command sent while bar T is handled in flight,
   and ``NextBarExecutionModule`` releases them at the start of bar T+1, before the
   matching engine sees T+1's prices. A market order tagged ``NEXT_OPEN_TAG`` or the older
   ``MOO_EXIT_TAG`` then fills at the open of the bar it executes on (T+1), and the fill,
   the position change and any realised P&L all carry T+1's timestamp.

   Limit, stop and cancel commands are released while the book still holds T's close, and
   nothing has traded since (a limit marketable at T+1's open fills there, see 3). An
   *untagged* market order on a gap-aware venue fills at T's close but is stamped on T+1.
   Orders sent from a fill callback at T+1 (a stop placed from the fill) are in flight like any
   other command and reach the venue at the start of T+2. A next-open order signalled on the
   final bar has no next bar and does not fill. Nor does an untagged one sent as the run stops
   (``on_stop``), unless it is tagged ``RUN_END_TAG``: the module then fills it at the last
   close, stamped with the last bar's time, as a default venue does. Nautilus processes every
   venue after each data point, so every instrument in a gap-aware run must have bars at the
   same timestamps (``bind_fill_model`` checks).

3. **Limit gap fills** — the engine fills a resting limit the market moved through at its limit
   price even when the bar *opens* beyond it (a take-profit gapped through), a price the bar
   never traded. This model fills a limit already marketable at the open there, in full and
   snapped to the tick, whether it was resting or arrives with the bar (so at that open rather
   than at the previous close). One passive at the open still fills at its limit price, as does
   one that only became active later in the bar (the target of an entry triggered intrabar).
   One a timer sent while the bar traded postdates that open: it fills at the bar's worst
   price, bounded by its limit. One whose cancel or modify is queued behind it rests until that
   command is processed, and one a timer released between bars rests until the next bar (an
   IOC/FOK one is cancelled): the previous close is not its price. A cancel or modify a timer
   sent after the open is too late for a limit that traded there: the module fills it first.

**Opting in with ``NEXT_OPEN``** (``src/core/next_open.py``) adds, for those orders only:

- the fill is snapped to the instrument's ``price_increment`` (``snap_against``; the engine
  only rounds to ``price_precision``), an exact half tick against the order;
- a cancel requested before the order's bar opened is honoured (it is in flight behind the
  submit, and a market order matches on arrival, so the model cancels it at its venue);
- with no bar at the clock (a timer between bars drained the queue), or when it was sent
  after its bar opened, it gets no liquidity and is rejected, never filled at a stale price;
  a cancel requested in such a drain is honoured;
- a **limit** order tagged ``NEXT_OPEN`` (a target placed from the fill) is matched only
  against prices of a bar it was live for: while its instrument's book still holds an
  earlier bar (its arrival, whichever venue or timer drained the queue) it gets no liquidity
  and rests, unless it is marketable at its bar's open; an IOC/FOK one is always cancelled. Nautilus
  logs one "no fills from book" error each time. The limit child of a ``NEXT_OPEN`` entry (a
  bracket's target) is treated the same: its entry filled at that open, so no earlier price can
  fill it. Other untagged limits arriving with a bar and not marketable at its open keep the
  venue's behaviour (matched on arrival against the previous close).

An order tagged only ``MOO_EXIT`` follows exactly the earlier path (repriced to the open,
precision-only), so existing strategies fill exactly as before.

``bind_fill_model`` registers what the model needs before the run (the orchestrator
calls it): the engine clock (to know which bar is being matched) and the bar series
(to look up bar opens). Without them it degrades to the default engine fill logic.
All other order types (stop-limit, if-touched, trailing) pass through untouched.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Any, Iterable, Sequence

from nautilus_trader.backtest.config import SimulationModuleConfig
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.backtest.models import FillModel, LatencyModel
from nautilus_trader.backtest.modules import SimulationModule
from nautilus_trader.common.component import Clock, Logger
from nautilus_trader.core.data import Data
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import Bar, BookOrder
from nautilus_trader.model.enums import (
    BookType,
    LiquiditySide,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from nautilus_trader.model.events import (
    OrderCancelRejected,
    OrderModifyRejected,
    OrderPendingCancel,
    OrderPendingUpdate,
    OrderSubmitted,
    OrderUpdated,
)
from nautilus_trader.model.identifiers import ClientOrderId
from nautilus_trader.model.instruments import Equity, FuturesContract, Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import Order

from src.core.position_sizing import is_crypto, is_fx_pair
from src.services.bar_timestamps import (
    CME_CLOSE,
    FX_CLOSE,
    US_EQUITY_CLOSE,
    UTC_DAY_CLOSE,
    DailyClose,
    at_session_close,
    bar_step,
)

# Strategies tag market orders (entries or exits) with this to fill at the next bar's open.
NEXT_OPEN_TAG = "NEXT_OPEN"
# The original exit-only name; an accepted alias of NEXT_OPEN_TAG.
MOO_EXIT_TAG = "MOO_EXIT"
NEXT_OPEN_TAGS = frozenset({NEXT_OPEN_TAG, MOO_EXIT_TAG})
# A market order with this tag, sent on the run's last bar or in ``on_stop``, fills at its close.
RUN_END_TAG = "RUN_END"

# Effectively infinite book depth so the simulated level always fills in full.
_UNLIMITED_SIZE = 1_000_000_000


def is_next_open(order: Order) -> bool:
    """True for a market order tagged to fill at the next bar's open (either tag)."""
    return order.order_type == OrderType.MARKET and bool(
        NEXT_OPEN_TAGS.intersection(getattr(order, "tags", None) or ())
    )


def opts_in(order: Order) -> bool:
    """A market order tagged ``NEXT_OPEN``: gets the opt-in behaviour (``MOO_EXIT`` alone not)."""
    return order.order_type == OrderType.MARKET and NEXT_OPEN_TAG in (
        getattr(order, "tags", None) or ()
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


class _WithholdingFillModel(FillModel):
    """A fill model that can offer an order nothing."""

    _no_liquidity = False  # the order last asked about was withheld

    def _withhold(self, instrument: Instrument, order: Order) -> OrderBook:
        """The book ``order`` does not fill from."""
        self._no_liquidity = True
        if order.order_type == OrderType.MARKET:
            return _NoLiquidityBook(instrument.id, BookType.L2_MBP)
        return _empty_book(instrument)

    def is_slipped(self) -> bool:
        """The engine's slippage draw; none for a withheld order, which fills nothing.

        A draw there would shift every later one of a seeded run.
        """
        return False if self._no_liquidity else super().is_slipped()


class GapAwareFillModel(_WithholdingFillModel):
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
        self._bar_leads: dict[str, list[int | None]] = {}  # close - open; None: daily
        self._exchanges: dict[str, Any] = {}  # venue -> SimulatedExchange
        self._started: dict[str, Bar] = {}  # instrument -> its bar being matched
        self._resting: dict[str, set[ClientOrderId]] = {}  # instrument -> working at that open
        self._bars: dict[tuple[str, int], Bar] = {}  # (instrument, stamp) -> that open's bar
        # instrument -> its limits withheld on arrival until its next bar
        self._waiting: dict[str, set[ClientOrderId]] = defaultdict(set)
        self._priced: dict[ClientOrderId, Price] = {}  # limits the module fills, and where

    def register_clock(self, clock: Clock) -> None:
        """Register the engine clock (``engine.kernel.clock``) used for bar lookup."""
        self._clock = clock

    def register_bars(self, bars: Sequence[Bar]) -> None:
        """Register the bar series so bar opens can be looked up at fill time."""
        opens_by_ts: dict[str, dict[int, tuple[Decimal, int | None]]] = defaultdict(dict)
        for key, ts_list in self._bar_ts.items():
            opens_by_ts[key] = dict(zip(ts_list, zip(self._bar_opens[key], self._bar_leads[key])))
        for bar in bars:
            key = str(bar.bar_type.instrument_id)
            # Keyed by ts_init: the engine sets its clock to each bar's ts_init (the bar's
            # close). Exact (Decimal): a float can move an exact half tick across the tie.
            # Bars of two timeframes closing together (a 16:00 daily close, the 15:59 minute
            # bar): the finer one is the bar orders execute on, so it keeps the stamp.
            entry = (bar.open.as_decimal(), _open_lead(bar))
            held = opens_by_ts[key].get(bar.ts_init)
            if held is None or _finer(entry[1], held[1]):
                opens_by_ts[key][bar.ts_init] = entry
                self._bars[key, bar.ts_init] = bar
        for key, by_ts in opens_by_ts.items():
            ordered = sorted(by_ts.items())
            self._bar_ts[key] = [ts for ts, _ in ordered]
            self._bar_opens[key] = [open_ for _, (open_, _) in ordered]
            self._bar_leads[key] = [lead for _, (_, lead) in ordered]

    def get_orderbook_for_fill_simulation(
        self,
        instrument: Instrument,
        order: Order,
        best_bid: Price,
        best_ask: Price,
    ) -> OrderBook | None:
        """Return a one-level book at the corrected price, or None for default logic.

        A ``LIMIT`` order already marketable at the open of the bar at the clock fills at that
        open (``_gapped_limit_price``); any other limit keeps the default logic.

        For a ``NEXT_OPEN`` order a book with no liquidity goes to one already closed, to one
        whose cancel was requested before its bar opened (cancelled at its venue here, so the
        run sees ``OrderCanceled``), and to one released with no bar at the clock or sent
        after its bar opened: the engine rejects it rather than fill it at a stale price. An
        order tagged only ``MOO_EXIT`` sent after the bar at the clock opened (a mixed-timeframe
        run releasing it on a coarser bar) is not repriced to that open: the default fill.
        """
        self._no_liquidity = False
        if self._clock is None:
            return None
        now = self._clock.timestamp_ns()
        market = best_bid if order.side == OrderSide.SELL else best_ask
        limit_price = _gapped_limit_price(self, order, now, instrument, market)
        if limit_price is not None:
            return _level_book(instrument, order.side, limit_price)
        if _withheld(self, order, now, instrument):
            return self._withhold(instrument, order)
        if _stale_open(self, order, now, instrument):
            return None
        fill_price = self._fill_price_for(order)
        if fill_price is None:
            return None
        return self._single_level_book(instrument, order.side, fill_price, snap=opts_in(order))

    def start_bar(self, bar: Bar, working: Iterable[Order]) -> None:
        """``bar``'s prices are about to be matched (its queued commands are released).

        Its open is matched against the instrument's ``working`` orders; one activated later in
        the bar (the child of an entry triggered intrabar) was not there for it.
        """
        key = str(bar.bar_type.instrument_id)
        self._started[key] = bar
        self._resting[key] = {order.client_order_id for order in working}

    def register_exchange(self, exchange: Any) -> None:
        """Register a gap-aware venue's ``SimulatedExchange`` (``NextBarExecutionModule``)."""
        self._exchanges[str(exchange.id)] = exchange

    def _cancel_at_venue(self, order: Order) -> None:
        """Cancel ``order`` at its venue's matching engine (its submit is being processed)."""
        exchange = self._exchanges.get(str(order.instrument_id.venue))
        if exchange is not None:
            exchange.get_matching_engine(order.instrument_id).cancel_order(order)

    def _knows(self, order: Order) -> bool:
        """Bound to the engine clock and to bars for the order's instrument."""
        return self._clock is not None and bool(self._bar_ts.get(str(order.instrument_id)))

    def opened_by(self, instrument: Instrument, ts: int) -> int:
        """When the bar stamped ``ts`` (its close) opened, at the latest-known lower bound.

        Intraday: one step before its close. Daily, stamped at its session close (as the
        importers stamp it): its session length before (US equity 6h30m, CME 23h, FX 24h,
        crypto a UTC day). Any other daily stamp or instrument: a full day, the longest.
        """
        lead = _lead_at(self._bar_ts.get(str(instrument.id), []), self._bar_leads, instrument, ts)
        return ts - (lead if lead is not None else _daily_lead(instrument, ts))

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
        bar_open = self.open_at(order.instrument_id, self._clock.timestamp_ns())
        if bar_open is None:  # no bar at the clock: the default fill
            return None
        if order.order_type == OrderType.STOP_MARKET:
            return self._stop_fill_price(order.side, order.trigger_price.as_decimal(), bar_open)
        # Next-bar execution releases a next-open order as bar T+1 starts, so the clock reads
        # T+1: fill at its open.
        return bar_open if is_next_open(order) else None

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
        return _level_book(instrument, side, level_price)


_SUBMIT, _CANCEL = OrderSubmitted, OrderPendingCancel
_DAY_NS = 86_400_000_000_000


def _by(order: Order, event_type: type[Any], opened: int) -> bool:
    """The order's last ``event_type`` event (submit, cancel request) came by ``opened``.

    A ``NEXT_OPEN`` order fills, and is cancelled, only at an open that had not happened when
    the strategy sent the order or the cancel: at or before the bar's open, never while the bar
    traded (bars are stamped at their close, ``GapAwareFillModel.opened_by``). With no submit
    event the creation time stands in.
    """
    stamps = [e.ts_event for e in order.events if isinstance(e, event_type)]
    if not stamps:
        return event_type is _SUBMIT and order.ts_init <= opened
    return bool(stamps[-1] <= opened)


def _finer(lead: int | None, held: int | None) -> bool:
    """Whether a bar with close-minus-open ``lead`` is finer than ``held`` (daily: ``None``)."""
    return lead is not None and (held is None or lead < held)


def _open_lead(bar: Bar) -> int | None:
    """Close minus open of an intraday bar (its step); ``None`` for a daily or other bar."""
    spec = getattr(bar.bar_type, "spec", None)  # absent on test doubles: the session rule
    try:
        step = bar_step(str(spec)) if spec is not None else None
    except ValueError:
        return None
    return None if step is None else int(step.value)


def _lead_at(
    ts_list: Sequence[int], leads: dict[str, list[int | None]], instrument: Instrument, ts: int
) -> int | None:
    """The registered close-minus-open of ``instrument``'s bar stamped ``ts`` (intraday)."""
    i = bisect_left(ts_list, ts)
    return leads[str(instrument.id)][i] if i < len(ts_list) and ts_list[i] == ts else None


def _daily_rule(instrument: Instrument) -> DailyClose | None:
    """The importers' daily session rule for ``instrument``'s asset class, if it has one."""
    if is_crypto(instrument):
        return UTC_DAY_CLOSE
    if is_fx_pair(instrument):
        return FX_CLOSE
    if isinstance(instrument, FuturesContract):
        return CME_CLOSE
    if isinstance(instrument, Equity):
        return US_EQUITY_CLOSE
    return None


def _daily_lead(instrument: Instrument, ts: int) -> int:
    """Close minus open of a daily bar stamped ``ts`` (see ``opened_by``).

    The session length applies only to a bar stamped at its session close (how the importers
    stamp it). A US equity bar stamped one nanosecond before UTC midnight (the Nautilus IB
    adapter's daily ``ts_init``) opened no earlier than that UTC day's 00:00: its 09:30 New
    York open is later. Any other stamp takes a full day, the longest a daily bar runs (a CME
    or FX trade date opens the evening before, so UTC midnight is no bound for them).
    """
    rule = _daily_rule(instrument)
    if rule is not None and at_session_close(ts, rule):
        return int(rule.session.value)
    if rule is US_EQUITY_CLOSE and (ts + 1) % _DAY_NS == 0:
        return _DAY_NS - 1
    return _DAY_NS


def _stale_open(model: GapAwareFillModel, order: Order, now: int, instrument: Instrument) -> bool:
    """A next-open order sent after the bar at the clock opened: that open predates it."""
    if not is_next_open(order) or not model._knows(order):
        return False
    return not _by(order, _SUBMIT, model.opened_by(instrument, now))


def _before_its_bar(model: GapAwareFillModel, order: Order, now: int) -> bool:
    """The bar at the clock has not started for ``order``: its book holds an earlier bar."""
    bar = model._started.get(str(order.instrument_id))
    return bar is None or bar.ts_init < now


def _marketable(order: Order, price: Decimal) -> bool:
    """Whether a limit order can trade at ``price``."""
    limit = order.price.as_decimal()
    return bool(limit <= price if order.side == OrderSide.SELL else limit >= price)


def _gapped_limit_price(
    model: GapAwareFillModel, order: Order, now: int, instrument: Instrument, market: Price | None
) -> Price | None:
    """Where a limit already marketable at the open of the bar at the clock fills, else None.

    The engine would fill it at its limit price, or on arrival at the previous close: with a gap,
    prices this bar never traded. The price is snapped to the tick like a ``NEXT_OPEN`` fill, so a
    bracket gapped through its target enters and exits at one price (on an exact half tick, each
    leg rounds against itself), but never past the limit.
    (The venue's configured slippage applies on top, as to every fill.)
    """
    if order.order_type != OrderType.LIMIT:
        return None
    if order.client_order_id in model._priced:
        return model._priced.pop(order.client_order_id)
    bar_open = model.open_at(order.instrument_id, now)
    if bar_open is None or not _marketable(order, bar_open):
        return None
    traded = _price_when_marketable(model, order, now, instrument, bar_open, market)
    return None if traded is None else _bounded(order, traded, instrument)


def _bounded(order: Order, traded: Decimal, instrument: Instrument) -> Price:
    """``traded`` on the instrument's tick, but never past the limit of ``order``."""
    price = snap_against(traded, instrument.price_increment, order.side)
    return max(order.price, price) if order.side == OrderSide.SELL else min(order.price, price)


def _worst(order: Order, bar: Bar) -> Decimal:
    """The worst price ``bar`` traded for ``order``."""
    return (bar.low if order.side == OrderSide.SELL else bar.high).as_decimal()


def _expired(order: Order, opened: int) -> bool:
    """A GTD order whose time ran out by ``opened``: the engine expires it only after matching."""
    return 0 < getattr(order, "expire_time_ns", 0) <= opened


def _price_when_marketable(
    model: GapAwareFillModel,
    order: Order,
    now: int,
    instrument: Instrument,
    bar_open: Decimal,
    market: Price | None,
) -> Decimal | None:
    """The bar's price for a limit marketable at its open, by when the limit went live.

    - Sent (or last modified) by the open, arriving with the bar or resting: the open.
    - Resting, but sent while the bar traded (a timer): the open predates it and the price then
      is unknown, so the worst the bar traded.
    - Activated during the bar by its entry's fill: as above if it arrives marketable at the
      open (the entry triggered there); otherwise None: the engine fills it when touched.
    - Arriving with a bar that opened before it was sent (a timer, or a mixed-timeframe run
      releasing it on a coarser bar), or with its cancel or modify queued: None, it waits.
    - Arriving with the bar as a ``NEXT_OPEN``-tagged IOC/FOK: None, it is cancelled.
    - Expired before the open: None.
    """
    opened = model.opened_by(instrument, now)
    if _expired(order, opened):
        return None
    commands = _commands(order)
    in_time = commands.sent <= opened
    if _before_its_bar(model, order, now):
        waits = commands.queued_by(opened) or (_tagged_limit(order) and _immediate(order))
        return bar_open if in_time and not waits else None
    key = str(order.instrument_id)
    if order.client_order_id not in model._resting[key]:
        arriving = order.liquidity_side == LiquiditySide.TAKER  # resting ones match as makers
        if not arriving or market is None or market.as_decimal() != bar_open:
            return None
    return bar_open if in_time else _worst(order, model._bars[key, now])


@dataclass(frozen=True)
class _Commands:
    """An order's commands, from its events (its status is reset when the venue accepts it)."""

    sent: int  # the submit, or the last modify the venue applied: the order as it works now
    queued: tuple[int, ...]  # modifies and a cancel requested but not yet processed

    def queued_by(self, ts: int) -> bool:
        """A modify or cancel requested by ``ts`` is still in flight."""
        return any(requested <= ts for requested in self.queued)


def _commands(order: Order) -> _Commands:
    """When ``order``, as it works now, was sent, and what is in flight behind it."""
    sent, updates, cancels = order.ts_init, [], []
    for event in order.events:
        if isinstance(event, OrderSubmitted):
            sent = event.ts_event
        elif isinstance(event, OrderPendingUpdate):
            updates.append(event.ts_event)
        elif isinstance(event, OrderUpdated) and updates:  # without a request: the venue's own
            sent = updates.pop(0)
        elif isinstance(event, OrderModifyRejected) and updates:
            updates.pop(0)
        elif isinstance(event, OrderPendingCancel):
            cancels = [event.ts_event]
        elif isinstance(event, OrderCancelRejected):
            cancels = []
    return _Commands(sent, (*updates, *cancels))


def _limit_waits(model: GapAwareFillModel, order: Order, now: int, instrument: Instrument) -> bool:
    """Whether a limit arriving before its bar's prices rests instead of matching the book.

    It waits when a timer drained the queue with no bar at the clock (nothing trades until the
    next one), or when it was sent after the bar at the clock opened: neither the previous close
    nor that open is its price. It also waits for a cancel or modify queued behind it, unless
    requested after that open.
    """
    if order.order_type != OrderType.LIMIT or not _before_its_bar(model, order, now):
        return False
    if _tagged_limit(order) or _next_open_child(model, order):
        return True
    commands = _commands(order)
    if not model._knows(order):  # no bars registered: the default logic
        return commands.queued_by(now)
    if model.open_at(order.instrument_id, now) is None:
        return True
    opened = model.opened_by(instrument, now)
    return commands.sent > opened or commands.queued_by(opened)


def _withheld(model: GapAwareFillModel, order: Order, now: int, instrument: Instrument) -> bool:
    """Whether ``order`` gets no liquidity now, cancelling it where due.

    A ``NEXT_OPEN`` market order: already closed; its cancel requested before its bar opened
    or in a drain with no bar at the clock (cancelled at its venue here); no bar now; or sent
    after its bar opened. A ``NEXT_OPEN``-tagged limit (a target placed from the fill), or the
    limit child of a ``NEXT_OPEN`` entry (which filled at this bar's open), or any limit whose
    cancel or modify is queued behind it (the queued command then finds it resting), that a
    timer released between bars or sent while its bar was already trading (``_limit_waits``),
    while its instrument's current bar has not started (``start_bar``; the book still holds an
    earlier bar, whichever venue or timer drained the queue): it rests, or is cancelled if
    IOC/FOK, so it is matched only against prices of a bar it was live for. "Its bar opened"
    is the bar's real open, before its close stamp (``opened_by``): an entry a timer sends
    while the bar trades is rejected, never filled at that bar's earlier open. A limit whose
    GTD time ran out before the open gets none either: the engine expires it after matching.
    """
    if opts_in(order) and model._knows(order):
        if order.is_closed:
            return True
        no_open = model._fill_price_for(order) is None  # no bar now: not a real open
        opened = model.opened_by(instrument, now)
        if order.status == OrderStatus.PENDING_CANCEL and (no_open or _by(order, _CANCEL, opened)):
            model._cancel_at_venue(order)
            return True
        return no_open or not _by(order, _SUBMIT, opened)
    if _expired_limit(model, order, now, instrument):
        return True
    if _limit_waits(model, order, now, instrument):
        if _immediate(order):
            model._cancel_at_venue(order)
        else:
            model._waiting[str(order.instrument_id)].add(order.client_order_id)
        return True
    return False


def _expired_limit(
    model: GapAwareFillModel, order: Order, now: int, instrument: Instrument
) -> bool:
    """A limit whose GTD time ran out before the bar at the clock opened."""
    if order.order_type != OrderType.LIMIT or model.open_at(order.instrument_id, now) is None:
        return False
    return _expired(order, model.opened_by(instrument, now))


def _due_at_open(model: GapAwareFillModel, engine: Any, bar: Bar) -> list[tuple[Order, Price]]:
    """The limits at ``engine`` withheld on arrival that ``bar`` fills from its open, and where.

    They are filled before ``start_bar``, as if they had arrived with the bar: at its open, or at
    its worst price if sent after it. Nautilus would match them on its open tick, but it sends
    none when the bar opens at the last price. One since re-priced to where it no longer crosses
    the market is an ordinary resting limit again.
    """
    instrument, now = engine.instrument, bar.ts_init
    bar_open, opened = model.open_at(instrument.id, now), model.opened_by(instrument, now)
    waiting = model._waiting.pop(str(instrument.id), set())
    if bar_open is None:
        return []
    due = []
    for order in engine.get_open_orders():
        if order.client_order_id not in waiting or _expired(order, opened):
            continue
        if _marketable(order, bar_open) and _crosses(order, engine):
            in_time = _commands(order).sent <= opened
            executed = model._bars[str(instrument.id), now]
            traded = bar_open if in_time else _worst(order, executed)
            due.append((order, _bounded(order, traded, instrument)))
    return due


def _known_open(model: GapAwareFillModel, instrument: Instrument, last: int, ts: int) -> int | None:
    """When the bar stamped ``ts`` opened, if that is certain; ``last`` is the stamp before it.

    ``opened_by`` is the earliest it can have opened, so a fill from then on could use an open
    nobody knew yet. Certain: an intraday bar that follows its predecessor directly, and a daily
    bar stamped at its session close (never before ``last``: clocks change).
    """
    opened = model.opened_by(instrument, ts)
    if _lead_at(model._bar_ts[str(instrument.id)], model._bar_leads, instrument, ts) is not None:
        return opened if opened == last else None
    rule = _daily_rule(instrument)
    certain = rule is not None and at_session_close(ts, rule)
    return max(opened, last) if certain else None


def _due_before_late_commands(
    model: GapAwareFillModel, engine: Any, now: int
) -> list[tuple[Order, Price]]:
    """The limits at ``engine`` that filled at an open before their cancel or modify was sent.

    Between two bar stamps the next bar may already have opened (``_known_open``). A limit live
    and marketable at that open traded there, so a command a timer sent afterwards comes too
    late. The venue would process it before the bar's prices, so the limit is filled first.
    """
    instrument = engine.instrument
    stamps = model._bar_ts.get(str(instrument.id), [])
    i = bisect_left(stamps, now)
    if i in (0, len(stamps)) or stamps[i] == now:
        return []
    opened = _known_open(model, instrument, stamps[i - 1], stamps[i])
    bar_open = model.open_at(instrument.id, stamps[i])
    if opened is None or opened > now or bar_open is None:
        return []
    due = []
    for order in engine.get_open_orders():
        if order.order_type != OrderType.LIMIT or not _marketable(order, bar_open):
            continue
        commands = _commands(order)
        late = bool(commands.queued) and not commands.queued_by(opened)
        if late and commands.sent <= opened and not _expired(order, opened):
            touch = order.price.as_decimal() == bar_open and not _crosses(order, engine)
            if not touch or model.is_limit_filled():  # a resting limit just touched may not fill
                due.append((order, _bounded(order, bar_open, instrument)))
    return due


def _crosses(order: Order, engine: Any) -> bool:
    """Whether a limit is marketable at ``engine``'s last price (it takes; others make)."""
    selling = order.side == OrderSide.SELL
    market = engine.best_bid_price() if selling else engine.best_ask_price()
    return market is not None and _marketable(order, market.as_decimal())


def _due_at_run_end(model: GapAwareFillModel, order: Order, now: int) -> bool:
    """A ``RUN_END`` market order at (or past) its instrument's last bar: no later bar fills it.

    Only a live one (``SUBMITTED``): the in-flight orders the caller scans include those whose
    cancel is already requested. Any other order type waits for a bar, which never comes.
    """
    if order.order_type != OrderType.MARKET or order.status != OrderStatus.SUBMITTED:
        return False
    stamps = model._bar_ts.get(str(order.instrument_id))
    return stamps is not None and now >= stamps[-1] and RUN_END_TAG in (order.tags or ())


def _tagged_limit(order: Order) -> bool:
    """A limit order tagged ``NEXT_OPEN``: a target placed from a next-open fill."""
    return order.order_type == OrderType.LIMIT and NEXT_OPEN_TAG in (
        getattr(order, "tags", None) or ()
    )


def _immediate(order: Order) -> bool:
    """An IOC or FOK order: it cannot wait for a later price."""
    return order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK)


def _next_open_child(model: GapAwareFillModel, order: Order) -> bool:
    """A limit sent in one list with a ``NEXT_OPEN`` entry, as its child (a bracket's target)."""
    if order.order_type != OrderType.LIMIT or getattr(order, "parent_order_id", None) is None:
        return False
    exchange = model._exchanges.get(str(order.instrument_id.venue))
    parent = exchange.cache.order(order.parent_order_id) if exchange is not None else None
    return parent is not None and opts_in(parent)


class _NoLiquidityBook(OrderBook):
    """What a withheld *market* order is offered: one fill of nothing.

    An empty book no longer withholds it: since nautilus_trader 1.221 the matching engine
    falls back to the venue's own book when the simulated one yields no fills
    (``determine_market_fills_with_simulation``), which is the stale price being refused. It
    still rejects an order whose only fill has zero quantity ("no market"), or leaves alone one
    already cancelled. Limits have no such fallback and keep the empty book.
    """

    def simulate_fills(
        self, order: Order, price_prec: int, size_prec: int, is_aggressive: bool
    ) -> list[tuple[Price, Quantity]]:
        """One zero-quantity fill, whatever is asked."""
        return [(Price(0, price_prec), Quantity(0, size_prec))]


def _empty_book(instrument: Instrument) -> OrderBook:
    return OrderBook(instrument_id=instrument.id, book_type=BookType.L2_MBP)


def _level_book(instrument: Instrument, side: OrderSide, price: Price) -> OrderBook:
    """A book that fills any ``side`` order in full at ``price``."""
    book = _empty_book(instrument)
    level = BookOrder(
        side=OrderSide.BUY if side == OrderSide.SELL else OrderSide.SELL,
        price=price,
        size=Quantity(_UNLIMITED_SIZE, instrument.size_precision),
        order_id=1,
    )
    book.add(level, 0, 0)
    return book


class NextBarExecutionModule(SimulationModule):
    """Release the venue's in-flight commands at the start of each bar.

    Paired with a 1 ns ``LatencyModel`` (see ``gap_aware_venue_options``): commands sent
    while bar T is handled stay in flight past T, and ``pre_process`` (called by the
    exchange before it matches bar T+1) processes them while the book still holds T's
    close, stamped with T+1's time. A stop already through the market on arrival is
    rejected, as Nautilus does by default.

    A ``NEXT_OPEN`` order cancelled before release is in flight with its cancel, submit
    first, and a market order matches on arrival. ``GapAwareFillModel`` therefore cancels it
    at its venue (registered here) when its submit arrives and gives it no liquidity. The
    queued cancel then finds nothing to cancel (``OrderCancelRejected``, "not found"); the
    order stays ``CANCELED`` with no fill.

    After the run's last bar there is no next one to wait for, so ``process`` fills an order
    tagged ``RUN_END_TAG`` there and then: at that bar's close, with its timestamp. The clock
    does not move (a later stamp would fall on the next FX trade date) and no other in-flight
    command is released.
    """

    def __init__(self, fill_model: GapAwareFillModel) -> None:
        super().__init__(SimulationModuleConfig())
        self._fill_model = fill_model

    def pre_process(self, data: Data) -> None:
        """Process every command due by this bar before its prices are matched."""
        self._fill_model.register_exchange(self.exchange)
        self.exchange.process(data.ts_init)
        if isinstance(data, Bar):  # from here on, this instrument trades at this bar's prices
            engine = self.exchange.get_matching_engine(data.bar_type.instrument_id)
            self._fill(engine, _due_at_open(self._fill_model, engine, data))
            self._fill_model.start_bar(data, engine.get_open_orders())

    def _fill_before_late_commands(self, now: int) -> None:
        for instrument_id in self.exchange.instruments:
            engine = self.exchange.get_matching_engine(instrument_id)
            self._fill(engine, _due_before_late_commands(self._fill_model, engine, now))

    def _fill(self, engine: Any, due: Sequence[tuple[Order, Price]]) -> None:
        """Fill each limit at its price."""
        for order, price in due:
            if not order.is_open:  # an earlier fill here cancelled it
                continue
            side = LiquiditySide.TAKER if _crosses(order, engine) else LiquiditySide.MAKER
            if order.liquidity_side != side:  # settable only through an (empty) fill
                engine.apply_fills(order, [], side)
            self._fill_model._priced[order.client_order_id] = price
            engine.fill_limit_order(order)
            self._fill_model._priced.pop(order.client_order_id, None)

    def process(self, ts_now: int) -> None:
        """Fill what the drain just done cannot leave to the next bar.

        Limits whose cancel or modify a timer sent after the open that filled them, and, at the
        run's last bar, the orders tagged ``RUN_END_TAG``: no later bar would.
        """
        self._fill_before_late_commands(ts_now)
        for order in self.exchange.cache.orders_inflight(venue=self.exchange.id):
            if _due_at_run_end(self._fill_model, order, ts_now):
                engine = self.exchange.get_matching_engine(order.instrument_id)
                engine.process_order(order, self.exchange.exec_client.account_id)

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
