"""How a gap-aware venue fills ``RUN_END`` orders, on a real BacktestEngine.

Orders sent on the run's last bar have no next bar: a live market order tagged ``RUN_END``
fills at that bar's close, and nothing else does. Requires --forked.
"""

from __future__ import annotations

from collections.abc import Callable

import pandas as pd
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.backtest.models import FillModel, MakerTakerFeeModel
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import Order
from nautilus_trader.trading.strategy import Strategy

from src.core.backtest_venue import add_backtest_venue
from src.core.fill_models import RUN_END_TAG, GapAwareFillModel, bind_fill_model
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

    def limit(self, side: OrderSide, price: str, tif: TimeInForce = TimeInForce.GTC) -> None:
        order = self.order_factory.limit(
            self.instrument.id, side, QTY, Price.from_str(price), time_in_force=tif
        )
        self.submit_order(order)

    def bracket(self, side: OrderSide, stop: str, target: str, **options) -> None:
        self.submit_order_list(
            self.order_factory.bracket(
                instrument_id=self.instrument.id,
                order_side=side,
                quantity=QTY,
                sl_trigger_price=Price.from_str(stop),
                tp_price=Price.from_str(target),
                **options,
            )
        )


def _bars(instrument: Instrument, series: list[Ohlc], volume: int) -> list[Bar]:
    """Weekday daily bars from (open, high, low, close), stamped at 21:00 UTC (the close)."""
    bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
    days = pd.bdate_range("2024-01-01 21:00", periods=len(series), tz="UTC")
    return [
        Bar(
            bar_type,
            *(Price.from_str(f"{price:.2f}") for price in ohlc),
            Quantity.from_int(volume),
            int(day.value),
            int(day.value),
        )
        for day, ohlc in zip(days, series)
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
        volume: int = 1_000_000,
        increment: str = "0.01",
    ) -> Outcome:
        instrument = _instrument(increment)
        quiet = (close, close + 0.5, close - 0.5, close)
        bars = _bars(instrument, [quiet, quiet, *nexts], volume)
        engine = BacktestEngine(
            BacktestEngineConfig(
                trader_id=TraderId("GAPLIMIT-001"), logging=LoggingConfig(bypass_logging=True)
            )
        )
        engines.append(engine)
        model = fill_model or GapAwareFillModel()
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
        engine.add_strategy(Script(bars[0].bar_type, instrument, action))
        engine.run()
        return Outcome(engine, bars)

    yield go
    for engine in engines:
        engine.dispose()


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
