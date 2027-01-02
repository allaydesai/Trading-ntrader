"""How a gap-aware venue fills LIMIT and ``RUN_END`` orders, on a real BacktestEngine.

Nautilus fills a resting limit the market moved through at its limit price, even when the bar
*opened* beyond it: a price that bar never traded. On a gap-aware venue it fills at the open.
A limit that is passive at the open, or that only reached the venue during the bar (the
take-profit of an entry triggered intrabar), keeps its limit price.

Orders sent on the run's last bar have no next bar: a live market order tagged ``RUN_END``
fills at that bar's close, and nothing else does. Requires --forked.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import pandas as pd
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.backtest.models import FillModel, MakerTakerFeeModel
from nautilus_trader.config import LoggingConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import (
    ContingencyType,
    LiquiditySide,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
    TriggerType,
)
from nautilus_trader.model.events import OrderCanceled, OrderFilled
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import LimitOrder, Order, OrderList, StopMarketOrder
from nautilus_trader.trading.strategy import Strategy

from src.core.backtest_venue import add_backtest_venue
from src.core.fill_models import NEXT_OPEN_TAG, RUN_END_TAG, GapAwareFillModel, bind_fill_model
from tests.integration.core.test_next_open_entries import _instrument

pytestmark = pytest.mark.integration

Ohlc = tuple[float, float, float, float]
Action = Callable[["Script"], None]

QTY = Quantity.from_int(100)
SIGNAL = 1  # orders are sent on this bar's close and reach the venue with the next bar


class Script(Strategy):
    """Runs ``action`` on the signal bar's close."""

    def __init__(self, bar_type: BarType, instrument: Instrument, action: Action) -> None:
        super().__init__()
        self.bar_type, self.instrument, self.action = bar_type, instrument, action
        self.bars_seen = 0

    def on_start(self) -> None:
        self.subscribe_bars(self.bar_type)

    def on_bar(self, bar: Bar) -> None:
        if self.bars_seen == SIGNAL:
            self.action(self)
        self.bars_seen += 1

    def limit(
        self, side: OrderSide, price: str, tif=TimeInForce.GTC, tags=None, expire_hours: int = 0
    ) -> Order:
        expiry = self.clock.utc_now() + pd.Timedelta(hours=expire_hours) if expire_hours else None
        order = self.order_factory.limit(
            self.instrument.id,
            side,
            QTY,
            Price.from_str(price),
            time_in_force=tif,
            expire_time=expiry,
            tags=tags,
        )
        self.submit_order(order)
        return order

    def after(self, hours: float, action: Action, name: str = "later") -> None:
        """Run ``action`` from a time alert ``hours`` after now."""
        self.clock.set_time_alert(
            name, self.clock.utc_now() + pd.Timedelta(hours=hours), lambda _event: action(self)
        )

    def bracket(self, side: OrderSide, stop: str, target: str, **options) -> Order:
        """Sends the bracket; returns its target."""
        orders = self.order_factory.bracket(
            instrument_id=self.instrument.id,
            order_side=side,
            quantity=QTY,
            sl_trigger_price=Price.from_str(stop),
            tp_price=Price.from_str(target),
            **options,
        )
        self.submit_order_list(orders)
        return orders.orders[2]


def _bars(
    instrument: Instrument,
    series: list[Ohlc],
    volume: int | list[int],
    last_early: int = 0,
    close: str = "21:00",
) -> list[Bar]:
    """Weekday daily bars from (open, high, low, close), stamped at ``close`` UTC.

    The last one is stamped ``last_early`` hours before that, as across a clock change.
    ``volume`` is every bar's, or a list with each bar's own.
    """
    volumes = volume if isinstance(volume, list) else [volume] * len(series)
    bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
    days = pd.bdate_range(f"2024-01-01 {close}", periods=len(series), tz="UTC", normalize=False)
    days = [*days[:-1], days[-1] - pd.Timedelta(hours=last_early)]
    return [
        Bar(
            bar_type,
            *(Price.from_str(f"{price:.2f}") for price in ohlc),
            Quantity.from_int(traded),
            int(day.value),
            int(day.value),
        )
        for day, ohlc, traded in zip(days, series, volumes, strict=True)
    ]


class Outcome:
    """The finished run: its bars, and its orders by type."""

    def __init__(self, engine: BacktestEngine, bars: list[Bar]) -> None:
        self.engine, self.bars = engine, bars
        self.next_bar = bars[SIGNAL + 1] if len(bars) > SIGNAL + 1 else bars[SIGNAL]

    def order(self, order_type: OrderType, child: bool = False) -> Order:
        (found,) = [
            o
            for o in self.engine.cache.orders()
            if o.order_type == order_type and (o.parent_order_id is not None) == child
        ]
        return found

    @property
    def entry(self) -> Order:
        return self.order(OrderType.MARKET)

    @property
    def target(self) -> Order:
        return self.order(OrderType.LIMIT, child=True)

    @property
    def resting(self) -> Order:
        return self.order(OrderType.LIMIT)

    def fill(self, order: Order) -> OrderFilled:
        """The order's only fill, checked to be a price its bar traded."""
        (event,) = [e for e in order.events if isinstance(e, OrderFilled)]
        (bar,) = [b for b in self.bars if b.ts_init == event.ts_event]
        assert bar.low <= event.last_px <= bar.high
        assert event.last_qty == QTY
        return event


@pytest.fixture
def run():
    """Run one action over a quiet start (closing at ``close``) plus the given bars."""
    engines: list[BacktestEngine] = []

    def go(
        close: float,
        nexts: list[Ohlc],
        action: Action,
        fill_model: FillModel | None = None,
        volume: int | list[int] = 1_000_000,
        increment: str = "0.01",
        last_early: int = 0,
        stamp: str = "21:00",
        other: bool = False,
    ) -> Outcome:
        instrument = _instrument(increment)
        quiet = (close, close + 0.5, close - 0.5, close)
        bars = _bars(instrument, [quiet, quiet, *nexts], volume, last_early, stamp)
        engine = BacktestEngine(
            BacktestEngineConfig(
                trader_id=TraderId("GAPLIMIT-001"), logging=LoggingConfig(bypass_logging=True)
            )
        )
        engines.append(engine)
        instruments, data = [instrument], bars
        if other:  # a quiet instrument on the same venue, its bars processed after each of these
            instruments.append(_instrument(symbol="MSFT"))
            data = bars + _bars(instruments[1], [quiet] * len(bars), volume, last_early, stamp)
        model = fill_model or GapAwareFillModel()
        bind_fill_model(model, engine, data)
        add_backtest_venue(
            engine,
            instrument.id.venue,
            instruments,
            starting_balance=1_000_000,
            fill_model=model,
            equity_fee_model=MakerTakerFeeModel(),
        )
        for traded in instruments:
            engine.add_instrument(traded)
            engine.add_data([b for b in data if b.bar_type.instrument_id == traded.id])
        engine.add_strategy(Script(bars[0].bar_type, instrument, action))
        engine.run()
        return Outcome(engine, bars)

    yield go
    for engine in engines:
        engine.dispose()


# Next bars around the example prices: 250 open, [249, 252] and [248, 251] ranges.
UP: Ohlc = (250, 252, 249, 251)
DOWN: Ohlc = (250, 251, 248, 249)


def _long(**options) -> Action:
    options = {"entry_tags": [NEXT_OPEN_TAG], **options}
    return lambda s: s.bracket(OrderSide.BUY, "200.00", "243.50", **options)


def _short(**options) -> Action:
    options = {"entry_tags": [NEXT_OPEN_TAG], **options}
    return lambda s: s.bracket(OrderSide.SELL, "300.00", "256.50", **options)


@pytest.mark.parametrize(
    "close, bar, action",
    [
        (240, UP, _long()),
        (260, DOWN, _short()),
        # The signal bar already closed beyond the target: matched on arrival, before the open.
        # (The factory's default post-only target is rejected there, as Nautilus always does.)
        (245, UP, _long(tp_post_only=False)),
        (255, DOWN, _short(tp_post_only=False)),
    ],
    ids=["long", "short", "long-close-beyond-target", "short-close-beyond-target"],
)
def test_a_bracket_gapped_through_its_target_is_in_and_out_at_the_open(run, close, bar, action):
    out = run(close, [bar, bar], action)

    assert out.fill(out.entry).last_px == out.next_bar.open
    taken = out.fill(out.target)
    assert taken.last_px == out.next_bar.open
    assert taken.ts_event == out.next_bar.ts_init
    assert out.order(OrderType.STOP_MARKET, child=True).status == OrderStatus.CANCELED
    (position,) = out.engine.cache.positions()
    assert position.is_closed
    assert position.realized_return == 0


@pytest.mark.parametrize(
    "close, bar, action",
    [
        (245, (240, 242, 239, 241), _long(tp_post_only=False)),
        (255, (260, 261, 258, 259), _short(tp_post_only=False)),
    ],
    ids=["long", "short"],
)
def test_a_target_the_signal_bar_closed_beyond_waits_for_the_entry_bars_prices(
    run, close, bar, action
):
    """The entry fills at N+1's open, so its target cannot fill at N's earlier close."""
    out = run(close, [bar], action)

    assert out.fill(out.entry).last_px == out.next_bar.open
    assert out.target.status == OrderStatus.ACCEPTED
    assert out.target.filled_qty == 0


@pytest.mark.parametrize(
    "close, bar, side, price",
    [(240, UP, OrderSide.SELL, "243.50"), (260, DOWN, OrderSide.BUY, "256.50")],
    ids=["sell", "buy"],
)
@pytest.mark.parametrize("quiet_bars", [0, 2], ids=["next-bar", "rested-two-bars"])
def test_a_resting_limit_gapped_through_fills_at_the_open(run, close, bar, side, price, quiet_bars):
    quiet = (close, close + 0.5, close - 0.5, close)
    out = run(close, [*[quiet] * quiet_bars, bar], lambda s: s.limit(side, price))

    fill = out.fill(out.resting)
    assert fill.last_px == out.bars[-1].open
    assert fill.ts_event == out.bars[-1].ts_init


@pytest.mark.parametrize(
    "close, bar, side, price",
    [(240, UP, OrderSide.SELL, "251.50"), (260, DOWN, OrderSide.BUY, "248.50")],
    ids=["sell", "buy"],
)
def test_a_limit_passive_at_the_open_fills_at_its_price(run, close, bar, side, price):
    out = run(close, [bar], lambda s: s.limit(side, price))

    assert out.fill(out.resting).last_px == Price.from_str(price)


@pytest.mark.parametrize(
    "close, bar, side, price",
    [(240, UP, OrderSide.SELL, "250.00"), (260, DOWN, OrderSide.BUY, "250.00")],
    ids=["sell", "buy"],
)
def test_a_limit_exactly_at_the_open_fills_there(run, close, bar, side, price):
    out = run(close, [bar], lambda s: s.limit(side, price))

    assert out.fill(out.resting).last_px == Price.from_str(price)


@pytest.mark.parametrize(
    "close, bar, side, entry, stop, target",
    [
        (104, (105, 106, 98, 104), OrderSide.BUY, "99.00", "90.00", "103.00"),
        (96, (95, 102, 94, 96), OrderSide.SELL, "101.00", "110.00", "97.00"),
        (104, (105, 106, 98, 105), OrderSide.BUY, "99.00", "90.00", "103.00"),
    ],
    ids=["long", "short", "long-closing-at-the-open"],
)
def test_a_target_activated_during_the_bar_does_not_fill_at_its_earlier_open(
    run, close, bar, side, entry, stop, target
):
    """A limit entry is touched after the open; its target, marketable at that open, was not
    live then. It fills at its own price when the bar trades back through it."""
    out = run(
        close,
        [bar],
        lambda s: s.bracket(
            side, stop, target, entry_order_type=OrderType.LIMIT, entry_price=Price.from_str(entry)
        ),
    )

    assert out.fill(out.resting).last_px == Price.from_str(entry)
    assert out.fill(out.target).last_px == Price.from_str(target)


@pytest.mark.parametrize("tif", [TimeInForce.GTC, TimeInForce.IOC, TimeInForce.FOK])
def test_a_limit_already_marketable_when_sent_fills_in_full_at_the_open_of_a_thin_bar(run, tif):
    """Matched on arrival, against a book of one share: like a gapped stop, filled in full."""
    out = run(245, [UP], lambda s: s.limit(OrderSide.SELL, "243.50", tif), volume=4)

    assert out.fill(out.resting).last_px == out.next_bar.open


def test_a_resting_limit_fills_in_one_fill_at_the_open_of_a_thin_bar(run):
    out = run(240, [UP], lambda s: s.limit(OrderSide.SELL, "243.50"), volume=4)

    assert out.fill(out.resting).last_px == out.next_bar.open


def test_a_tagged_limit_fills_at_an_open_the_bar_never_trades_back_to(run):
    """N+1 opens at N's close (Nautilus then has no price change to match) and falls away."""

    out = run(
        245,
        [(245, 245, 240, 241)],
        lambda s: s.limit(OrderSide.SELL, "243.50", tags=[NEXT_OPEN_TAG]),
    )

    assert out.fill(out.resting).last_px == out.next_bar.open


@pytest.mark.parametrize("tags", [None, [NEXT_OPEN_TAG]], ids=["untagged", "tagged"])
@pytest.mark.parametrize("close", [240, 245], ids=["passive-at-close", "marketable-at-close"])
def test_a_limit_cancelled_on_its_signal_bar_does_not_fill(run, tags, close):
    """The cancel is queued behind the submit, which must not fill at the open first."""
    out = run(close, [UP], lambda s: s.cancel_order(s.limit(OrderSide.SELL, "243.50", tags=tags)))

    assert out.resting.status == OrderStatus.CANCELED
    assert out.resting.filled_qty == 0


@pytest.mark.parametrize("price, filled", [("260.00", False), ("244.00", True)])
def test_a_limit_repriced_on_its_signal_bar_is_matched_at_its_new_price(run, price, filled):
    def action(s: Script) -> None:
        s.modify_order(s.limit(OrderSide.SELL, "243.50"), price=Price.from_str(price))

    out = run(245, [UP], action)

    assert out.resting.price == Price.from_str(price)
    if filled:
        assert out.fill(out.resting).last_px == out.next_bar.open
    else:
        assert out.resting.status == OrderStatus.ACCEPTED


@pytest.mark.parametrize("tags", [None, [NEXT_OPEN_TAG]], ids=["untagged", "tagged"])
def test_a_queued_cancel_holds_when_a_timer_drains_the_queue_between_bars(run, tags):
    """The venue releases both commands an hour after the close, with no bar at the clock."""

    def action(s: Script) -> None:
        s.cancel_order(s.limit(OrderSide.SELL, "243.50", tags=tags))
        s.after(1, lambda _s: None)

    out = run(245, [UP], action)

    assert out.resting.status == OrderStatus.CANCELED
    assert out.resting.filled_qty == 0


@pytest.mark.parametrize(
    "close, bar, side, price",
    [(245, UP, OrderSide.SELL, "243.50"), (255, DOWN, OrderSide.BUY, "256.50")],
    ids=["sell", "buy"],
)
@pytest.mark.parametrize("alert", [False, True], ids=["no-alert", "alert"])
def test_an_unrelated_alert_between_bars_does_not_fill_a_limit_at_the_stale_close(
    run, close, bar, side, price, alert
):
    """The alert drains the queue an hour after the close: no market to match until the open."""

    def action(s: Script) -> None:
        s.limit(side, price)
        if alert:
            s.after(1, lambda _s: None)

    out = run(close, [bar], action)

    fill = out.fill(out.resting)
    assert fill.last_px == out.next_bar.open
    assert fill.ts_event == out.next_bar.ts_init
    assert fill.liquidity_side == LiquiditySide.TAKER


@pytest.mark.parametrize("tags", [None, [NEXT_OPEN_TAG]], ids=["untagged", "tagged"])
@pytest.mark.parametrize("price", ["243.50", "245.00"], ids=["beyond-the-open", "at-the-open"])
@pytest.mark.parametrize("alert", [False, True], ids=["no-alert", "alert"])
def test_an_alert_does_not_cost_a_limit_an_open_equal_to_the_last_close(run, tags, price, alert):
    """Nautilus matches nothing at an unchanged open, and this bar only falls away from it."""

    def action(s: Script) -> None:
        s.limit(OrderSide.SELL, price, tags=tags)
        if alert:
            s.after(1, lambda _s: None)

    out = run(245, [(245, 245, 240, 241)], action)

    assert out.fill(out.resting).last_px == out.next_bar.open


@pytest.mark.parametrize("alert", [False, True], ids=["no-alert", "alert"])
def test_an_alert_does_not_change_a_limit_entry_whose_bar_opens_beyond_its_stop(run, alert):
    def action(s: Script) -> None:
        price = Price.from_str("246.00")
        options = {"entry_order_type": OrderType.LIMIT, "entry_price": price}
        s.bracket(OrderSide.BUY, "242.00", "255.00", **options)
        if alert:
            s.after(1, lambda _s: None)

    out = run(245, [(240, 243, 239, 241)], action)

    assert out.fill(out.resting).last_px == out.next_bar.open
    stop = out.order(OrderType.STOP_MARKET, child=True)
    assert out.fill(stop).last_px == out.next_bar.open
    assert out.target.status == OrderStatus.CANCELED


def test_a_limit_an_alert_released_early_rests_when_the_bar_opens_short_of_it(run):
    def action(s: Script) -> None:
        s.limit(OrderSide.SELL, "243.50")
        s.after(1, lambda _s: None)

    out = run(245, [(240, 242, 239, 241), (241, 244, 240, 242)], action)

    fill = out.fill(out.resting)
    assert fill.last_px == Price.from_str("243.50")
    assert fill.ts_event == out.bars[-1].ts_init


@pytest.mark.parametrize("tif", [TimeInForce.IOC, TimeInForce.FOK])
def test_an_immediate_limit_an_alert_releases_between_bars_is_cancelled(run, tif):
    """It cannot rest until the open, and the last close is not its price."""

    def action(s: Script) -> None:
        s.limit(OrderSide.SELL, "243.50", tif)
        s.after(1, lambda _s: None)

    out = run(245, [UP], action)

    assert out.resting.status == OrderStatus.CANCELED
    assert out.resting.filled_qty == 0


@pytest.mark.parametrize(
    "close, bar, side, price",
    [(116, (118, 119, 117, 118), OrderSide.SELL, "114.00"),
     (112, (110, 111, 109, 110), OrderSide.BUY, "114.00")],
    ids=["sell", "buy"],
)  # fmt: skip
@pytest.mark.parametrize("tif", [TimeInForce.IOC, TimeInForce.FOK])
def test_a_tagged_immediate_target_gapped_through_is_cancelled_on_arrival(
    run, close, bar, side, price, tif
):
    """An IOC/FOK target arrives before its bar's prices and cannot wait for them."""
    out = run(close, [bar], lambda s: s.limit(side, price, tif, tags=[NEXT_OPEN_TAG]))

    assert out.resting.status == OrderStatus.CANCELED
    assert out.resting.filled_qty == 0
    assert sum(isinstance(e, OrderCanceled) for e in out.resting.events) == 1


def test_a_limit_repriced_then_cancelled_on_its_signal_bar_does_not_fill(run):
    """The modify is applied first and is still marketable; the cancel behind it holds."""

    def action(s: Script) -> None:
        order = s.limit(OrderSide.SELL, "243.50")
        s.modify_order(order, price=Price.from_str("244.00"))
        s.cancel_order(order)

    out = run(245, [UP], action)

    assert out.resting.status == OrderStatus.CANCELED
    assert out.resting.filled_qty == 0


def test_a_modify_not_yet_at_the_venue_does_not_cost_a_resting_limit_the_open(run):
    """An entry's fill callback, at the open, asks to modify the limit: that is for N+2."""

    def action(s: Script) -> None:
        resting = s.limit(OrderSide.SELL, "243.50")
        entry = s.order_factory.market(s.instrument.id, OrderSide.BUY, QTY, tags=[NEXT_OPEN_TAG])
        s.on_order_filled = lambda event: (
            s.modify_order(resting, price=Price.from_str("244.00"))
            if event.client_order_id == entry.client_order_id
            else None
        )
        s.submit_order(entry)

    out = run(240, [UP], action)

    assert out.fill(out.resting).last_px == out.next_bar.open


def test_a_target_cancelled_with_its_bracket_still_queued_does_not_fill(run):
    def action(s: Script) -> None:
        options = {"entry_tags": [NEXT_OPEN_TAG], "tp_post_only": False}
        s.cancel_order(s.bracket(OrderSide.BUY, "200.00", "243.50", **options))

    out = run(245, [UP], action)

    assert out.fill(out.entry).last_px == out.next_bar.open
    assert out.target.status == OrderStatus.CANCELED


@pytest.mark.parametrize(
    "close, bar, side, price, expected",
    [
        (240, UP, OrderSide.SELL, "243.50", "249.00"),
        (240, UP, OrderSide.SELL, "249.50", "249.50"),
        (245, UP, OrderSide.SELL, "243.50", "249.00"),  # also marketable at the last close
        (260, DOWN, OrderSide.BUY, "256.50", "251.00"),
        (260, DOWN, OrderSide.BUY, "250.50", "250.50"),
    ],
)
def test_a_limit_sent_while_the_bar_trades_never_fills_at_its_earlier_open(
    run, close, bar, side, price, expected
):
    """A timer sends it after the 09:30 open. The price then is unknown, so it fills at the
    worst price the bar traded, bounded by its limit: neither the open nor out of range."""
    out = run(close, [bar], lambda s: s.after(22, lambda s: s.limit(side, price)))

    assert out.fill(out.resting).last_px == Price.from_str(expected)


def _stop_entry(s: Script, trigger: str, target: str) -> OrderList:
    """A buy-stop entry and its sell target (``OrderFactory.bracket`` builds no stop entries)."""
    entry_id = s.order_factory.generate_client_order_id()
    target_id = s.order_factory.generate_client_order_id()
    list_id = s.order_factory.generate_order_list_id()
    common = dict(
        trader_id=s.trader_id,
        strategy_id=s.id,
        instrument_id=s.instrument.id,
        quantity=QTY,
        ts_init=s.clock.timestamp_ns(),
        order_list_id=list_id,
    )
    entry = StopMarketOrder(
        client_order_id=entry_id,
        order_side=OrderSide.BUY,
        trigger_price=Price.from_str(f"{trigger}.00"),
        trigger_type=TriggerType.DEFAULT,
        init_id=UUID4(),
        contingency_type=ContingencyType.OTO,
        linked_order_ids=[target_id],
        **common,
    )
    exit_ = LimitOrder(
        client_order_id=target_id,
        order_side=OrderSide.SELL,
        price=Price.from_str(f"{target}.00"),
        init_id=UUID4(),
        reduce_only=True,
        parent_order_id=entry_id,
        **common,
    )
    return OrderList(list_id, [entry, exit_])


@pytest.mark.parametrize("volume", [4, 1_000_000], ids=["thin", "liquid"])
def test_a_stop_entry_gapped_through_its_target_is_in_and_out_at_the_open(run, volume):
    """The entry triggers at the open, so its target arrives at that price, not later."""
    out = run(240, [UP], lambda s: s.submit_order_list(_stop_entry(s, "245", "248")), volume=volume)

    assert out.fill(out.order(OrderType.STOP_MARKET)).last_px == out.next_bar.open
    assert out.fill(out.target).last_px == out.next_bar.open
    assert out.engine.cache.positions_open() == []


@pytest.mark.parametrize(
    "close, others",
    [(245, []), (240, [1]), (245, [1]), (245, [1, 23]), (240, [23])],
    ids=["queued", "resting", "waiting", "waiting-drained-twice", "arriving-drained-twice"],
)
@pytest.mark.parametrize("command", ["cancel", "modify"])
def test_a_command_sent_after_the_open_does_not_undo_a_fill_at_it(run, close, others, command):
    """The bar opened at 09:30, beyond the limit; at 14:00 a timer cancels or re-prices it."""

    def action(s: Script) -> None:
        order = s.limit(OrderSide.SELL, "243.50")
        late = {
            "cancel": lambda _s: s.cancel_order(order),
            "modify": lambda _s: s.modify_order(order, price=Price.from_str("260.00")),
        }
        s.after(22, late[command])
        for hours in others:
            s.after(hours, lambda _s: None, name=f"other-{hours}")

    out = run(close, [UP], action)

    (fill,) = [e for e in out.resting.events if isinstance(e, OrderFilled)]
    assert fill.last_px == out.next_bar.open
    assert fill.last_qty == QTY
    assert out.resting.status == OrderStatus.FILLED


def test_a_cancel_sent_before_the_open_still_holds_when_a_timer_drains_after_it(run):
    def action(s: Script) -> None:
        order = s.limit(OrderSide.SELL, "243.50")
        s.after(1, lambda _s: s.cancel_order(order))
        s.after(22, lambda _s: None, name="other")

    out = run(245, [UP], action)

    assert out.resting.status == OrderStatus.CANCELED
    assert out.resting.filled_qty == 0


def test_a_cancel_sent_on_the_last_bar_holds_when_the_next_is_stamped_early(run):
    """Bars 23 hours apart: a full-day session starts before the bar the cancel was sent on."""

    def action(s: Script) -> None:
        order = s.limit(OrderSide.SELL, "243.50")
        s.after(24, lambda _s: s.cancel_order(order))

    out = run(240, [(240, 240.5, 239.5, 240), UP], action, last_early=1)

    assert out.resting.status == OrderStatus.CANCELED
    assert out.resting.filled_qty == 0


def test_a_premarket_cancel_holds_when_the_bars_stamp_does_not_say_when_it_opened(run):
    """IBKR stamps daily bars just before UTC midnight. At 08:00 New York the open is unknown."""

    def action(s: Script) -> None:
        order = s.limit(OrderSide.SELL, "243.50")
        s.after(13, lambda _s: s.cancel_order(order))

    out = run(240, [UP], action, stamp="23:59:59.999999999")

    assert out.resting.status == OrderStatus.CANCELED
    assert out.resting.filled_qty == 0


def test_a_target_cancelled_as_its_bar_ends_is_not_filled_at_that_bars_open(run):
    """The next instrument's bar, at the same stamp, must not replay this one's open."""

    def action(s: Script) -> None:
        options = {"entry_order_type": OrderType.LIMIT, "entry_price": Price.from_str("99.00")}
        target = s.bracket(OrderSide.BUY, "90.00", "103.00", **options)
        s.on_order_accepted = lambda event: (
            s.cancel_order(target) if event.client_order_id == target.client_order_id else None
        )

    out = run(104, [(105, 106, 98, 100), (100, 101, 99, 100)], action, other=True)

    assert out.fill(out.resting).last_px == Price.from_str("99.00")
    assert out.target.status == OrderStatus.CANCELED
    assert out.target.filled_qty == 0


def test_a_target_sent_after_the_open_does_not_fill_at_it_with_its_entry(run):
    out = run(
        240,
        [UP],
        lambda s: s.after(22, lambda s: s.submit_order_list(_stop_entry(s, "245", "248"))),
    )

    assert out.fill(out.target).last_px == out.next_bar.low


@pytest.mark.parametrize("close", [240, 245], ids=["passive-at-close", "marketable-at-close"])
@pytest.mark.parametrize("alert", [False, True], ids=["no-alert", "alert"])
def test_a_limit_expired_before_the_open_does_not_fill_at_it(run, close, alert):
    def action(s: Script) -> None:
        s.limit(OrderSide.SELL, "243.50", TimeInForce.GTD, expire_hours=3)
        if alert:
            s.after(1, lambda _s: None)

    out = run(close, [UP], action)

    assert out.resting.status == OrderStatus.EXPIRED
    assert out.resting.filled_qty == 0


def test_a_limit_repriced_to_a_touch_of_the_open_rests_as_a_maker(run):
    """Once re-priced it no longer crosses the last close: the touch probability decides."""

    def action(s: Script) -> None:
        s.modify_order(s.limit(OrderSide.SELL, "243.50"), price=Price.from_str("250.00"))

    out = run(
        245,
        [(250, 250, 249, 249)],
        action,
        fill_model=GapAwareFillModel(prob_fill_on_limit=0.0),
    )

    assert out.resting.status == OrderStatus.ACCEPTED
    assert out.resting.filled_qty == 0


@pytest.mark.parametrize("bar", [(250, 250, 240, 241), (250, 250, 250, 250)], ids=["falls", "flat"])
def test_a_limit_sent_after_an_open_equal_to_the_last_close_fills_at_its_price(run, bar):
    """Nautilus sends no tick for that open, the only price of the bar that reaches the limit."""
    out = run(250, [bar], lambda s: s.after(22, lambda s: s.limit(OrderSide.SELL, "249.50")))

    worst = max(Price.from_str("249.50"), out.next_bar.low)
    assert out.fill(out.resting).last_px == worst


def test_an_off_tick_open_fills_on_the_tick_like_the_entry(run):
    out = run(240, [(250.03, 252, 249, 251)], _long(), increment="0.05")

    assert out.fill(out.entry).last_px == Price.from_str("250.05")
    assert out.fill(out.target).last_px == Price.from_str("250.05")


def test_the_default_fill_model_is_unchanged(run):
    """Only a gap-aware venue corrects this: the default still books the limit price."""
    out = run(240, [UP], lambda s: s.limit(OrderSide.SELL, "243.50"), fill_model=FillModel())

    (fill,) = [e for e in out.resting.events if isinstance(e, OrderFilled)]
    assert fill.last_px.as_decimal() == Decimal("243.50")


def _run_end_market(s: Script) -> Order:
    order = s.order_factory.market(s.instrument.id, OrderSide.BUY, QTY, tags=[RUN_END_TAG])
    s.submit_order(order)
    return order


def _run_end_limit(s: Script) -> None:
    """Marketable at the last close (100), so only the run-end path could fill it."""
    s.submit_order(
        s.order_factory.limit(
            s.instrument.id, OrderSide.BUY, QTY, Price.from_str("101.00"), tags=[RUN_END_TAG]
        )
    )


def test_a_run_end_market_order_fills_at_the_last_close(run):
    out = run(100, [], _run_end_market)

    fill = out.fill(out.order(OrderType.MARKET))
    assert fill.last_px == out.bars[SIGNAL].close
    assert fill.ts_event == out.bars[SIGNAL].ts_init


def test_a_run_end_market_order_cancelled_on_its_bar_does_not_fill(run):
    out = run(100, [], lambda s: s.cancel_order(_run_end_market(s)))

    order = out.order(OrderType.MARKET)
    assert order.filled_qty == 0
    assert order.status == OrderStatus.PENDING_CANCEL
    assert out.engine.cache.positions() == []


def test_a_run_end_limit_order_does_not_fill_at_the_last_close(run):
    out = run(100, [], _run_end_limit)

    order = out.order(OrderType.LIMIT)
    assert order.filled_qty == 0
    assert order.status == OrderStatus.SUBMITTED
    assert out.engine.cache.positions() == []
