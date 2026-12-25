"""``NEXT_OPEN`` parents of order lists against a real BacktestEngine: the entry bar is protected.

A stop sent from ``on_order_filled`` only reaches the venue on the bar after the fill
(``test_next_open_entries.py``). Orders sent **with** the entry as its one-triggers-other
children do not have that gap: the list is released together as bar N+1 starts, the parent
fills at N+1's open, and its children work against N+1's own prices.

Two shapes, each on the production gap-aware venue: ``OrderFactory.bracket`` (entry, stop-loss
and take-profit) and a linked pair (entry and stop-loss only). Requires --forked.
"""

from __future__ import annotations

import pandas as pd
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.backtest.models import MakerTakerFeeModel
from nautilus_trader.config import LoggingConfig, StrategyConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import (
    ContingencyType,
    OrderSide,
    OrderStatus,
    OrderType,
    TriggerType,
)
from nautilus_trader.model.events import OrderAccepted, OrderFilled
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import MarketOrder, OrderList, StopMarketOrder
from nautilus_trader.trading.strategy import Strategy

from src.core.backtest_venue import add_backtest_venue
from src.core.fill_models import NEXT_OPEN_TAG, GapAwareFillModel, bind_fill_model, is_next_open
from tests.integration.core.test_next_open_entries import _instrument

pytestmark = pytest.mark.integration

SIGNAL = 1  # the signal bar's index (N); the entry fills on bar 2 (N+1)
SHAPES = ("bracket", "entry_and_stop")
Ohlc = tuple[float, float, float, float]


class ListProbeConfig(StrategyConfig, frozen=True):
    bar_type: str
    shape: str
    side: str
    stop: str
    target: str


class OrderListProbe(Strategy):
    """Sends one order list, its entry tagged ``NEXT_OPEN``, on the signal bar's close."""

    def __init__(self, config: ListProbeConfig, instrument: Instrument) -> None:
        super().__init__(config)
        self.instrument = instrument
        self.bars_seen = 0

    def on_start(self) -> None:
        self.subscribe_bars(BarType.from_str(self.config.bar_type))

    def on_bar(self, bar: Bar) -> None:
        if self.bars_seen == SIGNAL:
            build = self._bracket if self.config.shape == "bracket" else self._entry_and_stop
            self.submit_order_list(build())
        self.bars_seen += 1

    def _bracket(self) -> OrderList:
        return self.order_factory.bracket(
            instrument_id=self.instrument.id,
            order_side=OrderSide[self.config.side],
            quantity=Quantity.from_int(100),
            sl_trigger_price=Price.from_str(self.config.stop),
            tp_price=Price.from_str(self.config.target),
            entry_tags=[NEXT_OPEN_TAG],
        )

    def _entry_and_stop(self) -> OrderList:
        """What ``bracket`` builds, without the take-profit it always adds."""
        side = OrderSide[self.config.side]
        list_id = self.order_factory.generate_order_list_id()
        entry_id = self.order_factory.generate_client_order_id()
        stop_id = self.order_factory.generate_client_order_id()
        common = dict(
            trader_id=self.trader_id,
            strategy_id=self.id,
            instrument_id=self.instrument.id,
            quantity=Quantity.from_int(100),
            ts_init=self.clock.timestamp_ns(),
            order_list_id=list_id,
        )
        entry = MarketOrder(
            client_order_id=entry_id,
            order_side=side,
            init_id=UUID4(),
            contingency_type=ContingencyType.OTO,
            linked_order_ids=[stop_id],
            tags=[NEXT_OPEN_TAG],
            **common,
        )
        stop = StopMarketOrder(
            client_order_id=stop_id,
            order_side=OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY,
            trigger_price=Price.from_str(self.config.stop),
            trigger_type=TriggerType.DEFAULT,
            init_id=UUID4(),
            reduce_only=True,
            parent_order_id=entry_id,
            **common,
        )
        return OrderList(list_id, [entry, stop])


def _bars(instrument: Instrument, series: list[Ohlc]) -> list[Bar]:
    """Weekday daily bars from (open, high, low, close), stamped at 21:00 UTC (the close)."""
    bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
    days = pd.bdate_range("2024-01-01 21:00", periods=len(series), tz="UTC")
    return [
        Bar(
            bar_type,
            *(Price.from_str(f"{price:.2f}") for price in ohlc),
            Quantity.from_int(1_000_000),
            int(day.value),
            int(day.value),
        )
        for day, ohlc in zip(days, series)
    ]


#: Per side: the first two bars (N closes at 100), protective levels around that close, and
#: N+1 (gapped away from N's close, inside the levels) in each of its possible outcomes.
QUIET_START: list[Ohlc] = [(99, 99.5, 98.5, 99), (99, 100.5, 98.5, 100)]
SIDES = {
    "BUY": dict(
        stop="96.00",
        target="108.00",
        quiet=(102, 103, 101, 102.5),
        hits_stop=(102, 103, 95, 99),
        hits_target=(102, 109, 101, 105),
        opens_through_stop=(94, 95, 93, 94.5),
        next_hits_stop=(101, 102, 95, 99),
    ),
    "SELL": dict(
        stop="104.00",
        target="92.00",
        quiet=(98, 99, 97, 97.5),
        hits_stop=(98, 105, 97, 101),
        hits_target=(98, 99, 91, 95),
        opens_through_stop=(106, 107, 105, 105.5),
        next_hits_stop=(99, 105, 98, 101),
    ),
}


class Outcome:
    """The finished run's orders by role, and the bars it ran on."""

    def __init__(self, engine: BacktestEngine, bars: list[Bar]) -> None:
        self.engine = engine
        self.signal = bars[SIGNAL]
        self.entry_bar = bars[SIGNAL + 1] if len(bars) > SIGNAL + 1 else None
        orders = engine.cache.orders()
        (self.entry,) = [o for o in orders if is_next_open(o)]
        (self.stop,) = [o for o in orders if o.order_type == OrderType.STOP_MARKET]
        self.target = next((o for o in orders if o.order_type == OrderType.LIMIT), None)

    def fill(self, order) -> OrderFilled:
        (event,) = [e for e in order.events if isinstance(e, OrderFilled)]
        return event


@pytest.fixture
def run():
    """Run one order list over the quiet start plus the named N+1 (and later) bars."""
    engines: list[BacktestEngine] = []

    def go(shape: str, side: str, *names: str) -> Outcome:
        instrument, levels = _instrument(), SIDES[side]
        bars = _bars(instrument, [*QUIET_START, *(levels[name] for name in names)])
        engine = BacktestEngine(
            BacktestEngineConfig(
                trader_id=TraderId("NEXTOPEN-002"), logging=LoggingConfig(bypass_logging=True)
            )
        )
        engines.append(engine)
        model = GapAwareFillModel()
        bind_fill_model(model, engine, bars)
        add_backtest_venue(
            engine,
            instrument.id.venue,
            [instrument],
            starting_balance=1_000_000,
            fill_model=model,
            equity_fee_model=MakerTakerFeeModel(),
        )
        engine.add_instrument(instrument)
        engine.add_data(bars)
        config = ListProbeConfig(
            bar_type=str(bars[0].bar_type),
            shape=shape,
            side=side,
            stop=levels["stop"],
            target=levels["target"],
        )
        engine.add_strategy(OrderListProbe(config, instrument))
        engine.run()
        return Outcome(engine, bars)

    yield go
    for engine in engines:
        engine.dispose()


every_shape = pytest.mark.parametrize("shape", SHAPES)
every_side = pytest.mark.parametrize("side", list(SIDES))


@every_shape
@every_side
def test_the_parent_fills_at_the_next_open_with_its_children_working(run, shape, side):
    """Entry at N+1's open, not N's close; the children are live from N+1, not N+2."""
    out = run(shape, side, "quiet")

    fill = out.fill(out.entry)
    assert fill.last_px == out.entry_bar.open
    assert fill.last_px != out.signal.close
    assert fill.ts_event == out.entry_bar.ts_init
    (position,) = out.engine.cache.positions()
    assert position.is_open and position.ts_opened == out.entry_bar.ts_init
    children = [out.stop] if shape == "entry_and_stop" else [out.stop, out.target]
    for child in children:
        assert child.status == OrderStatus.ACCEPTED
        (accepted,) = [e for e in child.events if isinstance(e, OrderAccepted)]
        assert accepted.ts_event == out.entry_bar.ts_init
    assert (out.target is None) == (shape == "entry_and_stop")


@every_shape
@every_side
def test_the_stop_protects_the_entry_bar(run, shape, side):
    """N+1 trades through the stop after its open: the position closes on N+1, at the stop."""
    out = run(shape, side, "hits_stop", "quiet")

    assert out.fill(out.entry).last_px == out.entry_bar.open
    stopped = out.fill(out.stop)
    assert stopped.last_px == out.stop.trigger_price
    assert stopped.ts_event == out.entry_bar.ts_init
    (position,) = out.engine.cache.positions()
    assert position.is_closed and position.ts_closed == out.entry_bar.ts_init
    if out.target is not None:
        assert out.target.status == OrderStatus.CANCELED


@every_side
def test_the_target_can_fill_on_the_entry_bar(run, side):
    """N+1 trades through the take-profit: it fills on N+1 and cancels the stop."""
    out = run("bracket", side, "hits_target", "quiet")

    assert out.target is not None
    taken = out.fill(out.target)
    assert taken.last_px == out.target.price
    assert taken.ts_event == out.entry_bar.ts_init
    assert out.stop.status == OrderStatus.CANCELED
    (position,) = out.engine.cache.positions()
    assert position.is_closed


@every_shape
@every_side
def test_an_open_beyond_the_stop_exits_at_that_open(run, shape, side):
    """N+1 gaps past the stop (a level set from N's close): in and out at N+1's open.

    The stop is not rejected as already in the market, so the position is never left open
    without one, and it does not fill at its better, untraded trigger price.
    """
    out = run(shape, side, "opens_through_stop", "quiet")

    assert out.fill(out.entry).last_px == out.entry_bar.open
    stopped = out.fill(out.stop)
    assert stopped.last_px == out.entry_bar.open
    assert stopped.ts_event == out.entry_bar.ts_init
    (position,) = out.engine.cache.positions()
    assert position.is_closed


@every_shape
@every_side
def test_children_untouched_on_the_entry_bar_keep_working(run, shape, side):
    """N+1 reaches neither level; N+2 trades through the stop, which fills there."""
    out = run(shape, side, "quiet", "next_hits_stop")

    stopped = out.fill(out.stop)
    assert stopped.last_px == out.stop.trigger_price
    assert stopped.ts_event > out.entry_bar.ts_init


@every_shape
def test_a_list_sent_on_the_last_bar_opens_nothing(run, shape):
    """No N+1: the entry never fills, and no child fills without it."""
    out = run(shape, "BUY")

    assert out.engine.cache.positions() == []
    assert not any(isinstance(e, OrderFilled) for o in out.engine.cache.orders() for e in o.events)
