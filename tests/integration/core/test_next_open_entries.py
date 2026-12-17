"""Next-bar-open entries against a real BacktestEngine (no look-ahead).

A probe strategy sends one ``next_open_market_order`` entry on a chosen bar (N) and, once it
fills, derives a stop and a target from the fill price with ``bracket_from_fill``. The venue is
the production backtest venue (``add_backtest_venue``) with ``GapAwareFillModel``, exactly as
a config's ``backtest.fill_model: gap_aware`` builds it.

Each series makes bar N+1 open away from bar N's close (a gap), so a fill at N's close, or at
any bar but N+1, is visible. Runs under ``--forked`` (Nautilus C extensions corrupt state
across fork()).
"""

from __future__ import annotations

from decimal import Decimal

import pandas as pd
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.backtest.models import FillModel, MakerTakerFeeModel
from nautilus_trader.config import LoggingConfig, StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType
from nautilus_trader.model.events import OrderFilled, OrderRejected
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.trading.strategy import Strategy

from src.core.backtest_venue import add_backtest_venue
from src.core.fill_models import GapAwareFillModel, bind_fill_model, is_next_open
from src.core.next_open import (
    Bracket,
    bracket_from_fill,
    filled_after_signal,
    next_open_market_order,
)

DAY = pd.Timedelta(days=1)
CLOSE_STAMP = pd.Timedelta(hours=21)  # daily bars stamped at their close (UTC)


class ProbeConfig(StrategyConfig, frozen=True):
    """One next-open entry on bar ``signal_index`` of the subscribed series."""

    bar_type: str
    signal_index: int
    side: str = "BUY"
    cancel: bool = False
    stop_distance: str = "2.03"
    target_distance: str = "4.00"


class NextOpenProbe(Strategy):
    """Sends a next-open entry on one bar; places a stop and target from its fill."""

    def __init__(self, config: ProbeConfig, instrument: Instrument) -> None:
        super().__init__(config)
        self.instrument = instrument
        self.bars_seen = 0
        self.signal_bar: Bar | None = None
        self.entry_fill: OrderFilled | None = None
        self.after_signal: bool | None = None
        self.bracket: Bracket | None = None

    def on_start(self) -> None:
        self.subscribe_bars(BarType.from_str(self.config.bar_type))

    def on_bar(self, bar: Bar) -> None:
        if self.bars_seen == self.config.signal_index:
            self.signal_bar = bar
            order = next_open_market_order(
                self.order_factory,
                self.instrument.id,
                OrderSide[self.config.side],
                Quantity.from_int(100),
            )
            self.submit_order(order)
            if self.config.cancel:  # the signal is withdrawn before the next bar opens
                self.cancel_order(order)
        self.bars_seen += 1

    def on_order_filled(self, event: OrderFilled) -> None:
        order = self.cache.order(event.client_order_id)
        if not is_next_open(order):
            return
        self.entry_fill = event
        self.after_signal = filled_after_signal(order, event)
        self.bracket = bracket_from_fill(
            self.instrument,
            order.side,
            event.last_px,
            Decimal(self.config.stop_distance),
            Decimal(self.config.target_distance),
        )
        exit_side = OrderSide.SELL if order.side == OrderSide.BUY else OrderSide.BUY
        stop = self.order_factory.stop_market(
            self.instrument.id, exit_side, order.quantity, self.bracket.stop
        )
        self.submit_order(stop, position_id=event.position_id)


def _instrument(increment: str = "0.01") -> Instrument:
    """A NASDAQ test equity whose tick is ``increment``."""
    base = TestInstrumentProvider.equity(symbol="AAPL", venue="NASDAQ")
    tick = Price.from_str(increment)
    return type(base)(
        instrument_id=base.id,
        raw_symbol=base.raw_symbol,
        currency=base.quote_currency,
        price_precision=tick.precision,
        price_increment=tick,
        lot_size=base.lot_size,
        ts_event=0,
        ts_init=0,
    )


def _daily_bars(
    instrument: Instrument, ohlc: list[tuple[float, float]], start: str = "2024-01-01"
) -> list[Bar]:
    """Weekday daily bars from (open, close) pairs, stamped at 21:00 UTC (the close)."""
    bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
    days = pd.bdate_range(start, periods=len(ohlc), tz="UTC")
    bars = []
    for day, (open_, close) in zip(days, ohlc):
        ts = int((day + CLOSE_STAMP).value)
        bars.append(
            Bar(
                bar_type=bar_type,
                open=Price.from_str(f"{open_:.2f}"),
                high=Price.from_str(f"{max(open_, close) + 0.5:.2f}"),
                low=Price.from_str(f"{min(open_, close) - 0.5:.2f}"),
                close=Price.from_str(f"{close:.2f}"),
                volume=Quantity.from_int(1_000_000),
                ts_event=ts,
                ts_init=ts,
            )
        )
    return bars


def _run(
    instrument: Instrument,
    bars: list[Bar],
    config: ProbeConfig,
    fill_model: FillModel | None = None,
) -> tuple[BacktestEngine, NextOpenProbe]:
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId("NEXTOPEN-001"), logging=LoggingConfig(bypass_logging=True)
        )
    )
    fill_model = fill_model or GapAwareFillModel()
    bind_fill_model(fill_model, engine, bars)
    add_backtest_venue(
        engine,
        instrument.id.venue,
        [instrument],
        starting_balance=1_000_000,
        fill_model=fill_model,
        equity_fee_model=MakerTakerFeeModel(),
    )
    engine.add_instrument(instrument)
    engine.add_data(bars)
    probe = NextOpenProbe(config, instrument)
    engine.add_strategy(probe)
    engine.run()
    rejected = [e for o in engine.cache.orders() for e in o.events if isinstance(e, OrderRejected)]
    assert rejected == []
    return engine, probe


def _entry(engine: BacktestEngine):
    (entry,) = [o for o in engine.cache.orders() if is_next_open(o)]
    return entry


# Bar 2 closes at 102.50; bar 3 gaps up to open at 110.00 and bar 4 opens at 104.00.
GAP_UP = [(100, 100.5), (101, 101.5), (102, 102.5), (110, 110.5), (104, 104.5), (105, 105.5)]
# Bar 2 closes at 102.50; bar 3 gaps down to open at 95.00.
GAP_DOWN = [(100, 100.5), (101, 101.5), (102, 102.5), (95, 95.5), (104, 104.5), (105, 105.5)]


def _daily_config(instrument: Instrument, **kwargs) -> ProbeConfig:
    return ProbeConfig(bar_type=f"{instrument.id}-1-DAY-LAST-EXTERNAL", **kwargs)


@pytest.mark.integration
@pytest.mark.parametrize(
    "series, side, expected_stop",
    [(GAP_UP, "BUY", "107.97"), (GAP_DOWN, "SELL", "97.03")],
    ids=["long-gap-up", "short-gap-down"],
)
def test_signal_on_bar_n_fills_at_bar_n_plus_1_open(series, side, expected_stop):
    """The entry fills at N+1's open, wherever it gapped to, never at N's close."""
    instrument = _instrument()
    bars = _daily_bars(instrument, series)
    engine, probe = _run(instrument, bars, _daily_config(instrument, signal_index=2, side=side))

    signal, next_bar = bars[2], bars[3]
    assert probe.signal_bar is not None and probe.signal_bar.ts_init == signal.ts_init
    fill = probe.entry_fill
    assert fill is not None
    assert fill.last_px == next_bar.open
    assert fill.last_px != signal.close
    assert fill.ts_event == next_bar.ts_init  # executed on N+1, not stamped back onto N
    assert probe.after_signal is True

    position = engine.cache.position(fill.position_id)
    assert position.avg_px_open == next_bar.open.as_double()
    assert position.ts_opened == next_bar.ts_init

    # The stop is placed from the fill (N+1's open), not from the signal close.
    assert probe.bracket is not None
    assert probe.bracket.stop == Price.from_str(expected_stop)
    (stop,) = [o for o in engine.cache.orders() if o.order_type == OrderType.STOP_MARKET]
    assert stop.trigger_price == Price.from_str(expected_stop)
    engine.dispose()


@pytest.mark.integration
def test_the_default_fill_model_fills_on_the_signal_bar_and_the_helper_says_so():
    """Without next-bar execution the same order fills at N's close: the opt-in matters."""
    instrument = _instrument()
    bars = _daily_bars(instrument, GAP_UP)
    _engine, probe = _run(
        instrument, bars, _daily_config(instrument, signal_index=2), fill_model=FillModel()
    )

    assert probe.entry_fill is not None
    assert probe.entry_fill.last_px == bars[2].close
    assert probe.after_signal is False
    _engine.dispose()


@pytest.mark.integration
def test_an_entry_on_the_last_bar_never_fills():
    """No next bar: the entry stays unfilled and no position opens."""
    instrument = _instrument()
    bars = _daily_bars(instrument, GAP_UP)
    engine, probe = _run(instrument, bars, _daily_config(instrument, signal_index=len(bars) - 1))

    entry = _entry(engine)
    assert entry.status == OrderStatus.SUBMITTED
    assert entry.filled_qty == Quantity.from_int(0)
    assert probe.entry_fill is None
    assert engine.cache.positions() == []
    engine.dispose()


@pytest.mark.integration
def test_a_signal_cancelled_on_its_bar_does_not_fill():
    """The cancel reaches the venue with the order and cancels it before N+1 is matched."""
    instrument = _instrument()
    bars = _daily_bars(instrument, GAP_UP)
    engine, probe = _run(instrument, bars, _daily_config(instrument, signal_index=2, cancel=True))

    entry = _entry(engine)
    assert entry.status == OrderStatus.CANCELED
    assert entry.filled_qty == Quantity.from_int(0)
    assert probe.entry_fill is None
    assert engine.cache.positions() == []
    engine.dispose()


@pytest.mark.integration
def test_an_off_tick_open_fills_on_the_instruments_tick():
    """A 0.05-tick instrument whose next bar opens at 101.03 fills at 101.05, not 101.03."""
    instrument = _instrument("0.05")
    series = [(100, 100.5), (101, 101.5), (101.5, 102.0), (101.03, 103.0), (104, 104.5)]
    bars = _daily_bars(instrument, series)
    engine, probe = _run(instrument, bars, _daily_config(instrument, signal_index=2))

    assert probe.entry_fill is not None
    assert probe.entry_fill.last_px == Price.from_str("101.05")
    # 101.05 - 2.03 = 99.02 snaps up (toward the fill) to 99.05; 105.05 is on the tick.
    assert probe.bracket == Bracket(stop=Price.from_str("99.05"), target=Price.from_str("105.05"))
    engine.dispose()


@pytest.mark.integration
def test_weekly_bars_resampled_from_daily_fill_at_the_next_daily_open():
    """A signal on a weekly bar aggregated from daily bars fills at the next day's open.

    Week 1 is Mon 1 Jan to Fri 5 Jan 2024 and closes at 104.50; Monday 8 Jan gaps to open at
    120.00. The entry must fill at that open with Monday's timestamp, not at Friday's close.
    """
    instrument = _instrument()
    week_1 = [(100, 100.5), (101, 101.5), (102, 102.5), (103, 103.5), (104, 104.5)]
    week_2 = [(120, 120.5), (121, 121.5), (122, 122.5), (123, 123.5), (124, 124.5)]
    week_3 = [(125, 125.5)]
    bars = _daily_bars(instrument, week_1 + week_2 + week_3)
    weekly = f"{instrument.id}-1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL"
    engine, probe = _run(instrument, bars, ProbeConfig(bar_type=weekly, signal_index=0))

    assert probe.signal_bar is not None
    assert probe.signal_bar.close == bars[4].close  # the week holds Mon-Fri, not next Monday
    monday = bars[5]
    assert probe.entry_fill is not None
    assert probe.entry_fill.last_px == monday.open
    assert probe.entry_fill.ts_event == monday.ts_init
    assert probe.after_signal is True
    engine.dispose()
