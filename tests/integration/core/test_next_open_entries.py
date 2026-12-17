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
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from nautilus_trader.model.events import OrderFilled, OrderRejected
from nautilus_trader.model.identifiers import InstrumentId, TraderId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.trading.strategy import Strategy

from src.core.backtest_venue import add_backtest_venue
from src.core.fill_model import make_fill_model
from src.core.fill_models import (
    MOO_EXIT_TAG,
    NEXT_OPEN_TAG,
    GapAwareFillModel,
    bind_fill_model,
    is_next_open,
)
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
    timer_after_ns: int = 0  # >0: a time alert this long after the signal, before N+1
    limit_price: str = ""  # a resting buy limit placed the bar before, cancelled on the signal
    chain: bool = False  # on the entry fill, also send another next-open order
    reply_instrument: str = ""  # on the entry fill, also buy this instrument at market
    stale_stop: str = ""  # on the signal bar, a sell stop already above the market
    second_cancelled_on_fill: bool = False  # two entries; the first's fill cancels the second
    legacy: bool = False  # tag the entry with the older MOO_EXIT alias only
    place_target: bool = False  # also place a limit target from the fill (tagged NEXT_OPEN)
    untagged_target: bool = False  # ... without the tag (the venue's existing behaviour)
    target_tif: str = "GTC"
    cancel_from_timer: bool = False  # cancel the entry from a time alert between bars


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
        if self.config.limit_price and self.bars_seen == self.config.signal_index - 1:
            self.resting = self.order_factory.limit(
                self.instrument.id,
                OrderSide.BUY,
                Quantity.from_int(100),
                Price.from_str(self.config.limit_price),
            )
            self.submit_order(self.resting)
        if self.config.limit_price and self.bars_seen == self.config.signal_index:
            self.cancel_order(self.resting)  # replaced by the next-open entry below
        if self.bars_seen == self.config.signal_index:
            self.signal_bar = bar
            order = (
                self.order_factory.market(
                    self.instrument.id,
                    OrderSide[self.config.side],
                    Quantity.from_int(100),
                    tags=[MOO_EXIT_TAG],
                )
                if self.config.legacy
                else next_open_market_order(
                    self.order_factory,
                    self.instrument.id,
                    OrderSide[self.config.side],
                    Quantity.from_int(100),
                )
            )
            self.submit_order(order)
            if self.config.second_cancelled_on_fill:
                self.second = next_open_market_order(
                    self.order_factory,
                    self.instrument.id,
                    OrderSide[self.config.side],
                    Quantity.from_int(100),
                )
                self.submit_order(self.second)
            if self.config.cancel:  # the signal is withdrawn before the next bar opens
                self.cancel_order(order)
            if self.config.stale_stop:
                self.stale = self.order_factory.stop_market(
                    self.instrument.id,
                    OrderSide.SELL,
                    Quantity.from_int(100),
                    Price.from_str(self.config.stale_stop),
                )
                self.submit_order(self.stale)
            if self.config.timer_after_ns:
                alert = bar.ts_init + self.config.timer_after_ns
                callback = (
                    (lambda _event: self.cancel_order(order))
                    if self.config.cancel_from_timer
                    else (lambda _event: None)
                )
                self.clock.set_time_alert_ns("between-bars", alert, callback)
        self.bars_seen += 1

    def on_order_filled(self, event: OrderFilled) -> None:
        order = self.cache.order(event.client_order_id)
        if not is_next_open(order) or self.entry_fill is not None:
            return
        self.entry_fill = event
        if self.config.second_cancelled_on_fill:  # after seeing the open: too late to cancel
            self.cancel_order(self.second)
        if self.config.chain:  # sent after seeing the open: must not fill at that same open
            self.chained = next_open_market_order(
                self.order_factory, self.instrument.id, order.side, Quantity.from_int(100)
            )
            self.submit_order(self.chained)
        if self.config.reply_instrument:  # an ordinary reply on another instrument
            self.reply = self.order_factory.market(
                InstrumentId.from_str(self.config.reply_instrument),
                OrderSide.BUY,
                Quantity.from_int(100),
            )
            self.submit_order(self.reply)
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
        if self.config.place_target and self.bracket.target is not None:
            self.target = self.order_factory.limit(
                self.instrument.id,
                exit_side,
                order.quantity,
                self.bracket.target,
                time_in_force=TimeInForce[self.config.target_tif],
                tags=None if self.config.untagged_target else [NEXT_OPEN_TAG],
            )
            self.submit_order(self.target, position_id=event.position_id)


def _instrument(increment: str = "0.01", symbol: str = "AAPL", venue: str = "NASDAQ"):
    """A test equity whose tick is ``increment``."""
    base = TestInstrumentProvider.equity(symbol=symbol, venue=venue)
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
    p = instrument.price_precision
    bars = []
    for day, (open_, close) in zip(days, ohlc):
        ts = int((day + CLOSE_STAMP).value)
        bars.append(
            Bar(
                bar_type=bar_type,
                open=Price.from_str(f"{open_:.{p}f}"),
                high=Price.from_str(f"{max(open_, close) + 0.5:.{p}f}"),
                low=Price.from_str(f"{min(open_, close) - 0.5:.{p}f}"),
                close=Price.from_str(f"{close:.{p}f}"),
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
    allow_rejections: bool = False,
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
    if not allow_rejections:
        assert _rejections(engine) == []
    return engine, probe


def _rejections(engine: BacktestEngine) -> list[OrderRejected]:
    return [e for o in engine.cache.orders() for e in o.events if isinstance(e, OrderRejected)]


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


@pytest.mark.integration
def test_a_stop_placed_from_the_fill_activates_on_the_following_bar():
    """The stop from N+1's fill reaches the venue with N+2, not during N+1.

    N+1 opens at 110.00 (the fill) and dips to 107.00, below the 107.97 stop, but closes at
    110.50: the stop is not hit on N+1. N+2 gaps down to 104.00 and the stop fills there, at
    the open, with N+2's timestamp.
    """
    instrument = _instrument()
    series = [(100, 100.5), (101, 101.5), (102, 102.5), (110, 110.5), (104, 104.5)]
    bars = _daily_bars(instrument, series)
    dip = bars[3]
    bars[3] = Bar(
        dip.bar_type,
        dip.open,
        dip.high,
        Price.from_str("107.00"),
        dip.close,
        dip.volume,
        dip.ts_event,
        dip.ts_init,
    )
    engine, probe = _run(instrument, bars, _daily_config(instrument, signal_index=2))

    (stop,) = [o for o in engine.cache.orders() if o.order_type == OrderType.STOP_MARKET]
    assert stop.status == OrderStatus.FILLED
    assert stop.ts_last == bars[4].ts_init  # not on N+1, although N+1 traded through it
    assert stop.avg_px == 104.0  # gapped through at N+2's open
    engine.dispose()


@pytest.mark.integration
def test_a_stop_the_fill_bar_already_closed_through_is_rejected():
    """N+1 opens at 110.00 (the fill) and closes at 105.00, below the 107.97 stop.

    The stop arrives with N+2 already triggered and is rejected (Nautilus' default), so the
    long stays open: the strategy must handle ``OrderRejected``.
    """
    instrument = _instrument()
    series = [(100, 100.5), (101, 101.5), (102, 102.5), (110, 105), (104, 104.5)]
    bars = _daily_bars(instrument, series)
    engine, probe = _run(
        instrument, bars, _daily_config(instrument, signal_index=2), allow_rejections=True
    )

    (stop,) = [o for o in engine.cache.orders() if o.order_type == OrderType.STOP_MARKET]
    assert stop.status == OrderStatus.REJECTED
    assert len(engine.cache.positions_open()) == 1
    engine.dispose()


@pytest.mark.integration
def test_a_timer_between_bars_does_not_fill_the_entry_at_the_stale_close():
    """Nautilus drains every venue after a timer; there is no bar at that time to fill at.

    The entry must not fill at N's close (102.50) stamped later: it is rejected instead.
    """
    instrument = _instrument()
    bars = _daily_bars(instrument, GAP_UP)
    config = _daily_config(instrument, signal_index=2, timer_after_ns=3_600_000_000_000)
    engine, probe = _run(instrument, bars, config, allow_rejections=True)

    entry = _entry(engine)
    assert entry.status == OrderStatus.REJECTED
    assert probe.entry_fill is None
    assert engine.cache.positions() == []
    engine.dispose()


@pytest.mark.integration
def test_a_cancel_holds_when_another_venues_bar_is_processed_first():
    """Another venue's bar at N+1 drains every venue before this venue's bar starts."""
    first = _instrument(symbol="MSFT", venue="ARCA")
    traded = _instrument()
    first_bars = _daily_bars(first, GAP_UP)
    bars = _daily_bars(traded, GAP_UP)
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId("NEXTOPEN-002"), logging=LoggingConfig(bypass_logging=True)
        )
    )
    fill_model = GapAwareFillModel()
    bind_fill_model(fill_model, engine, first_bars + bars)
    for instrument in (first, traded):
        add_backtest_venue(
            engine,
            instrument.id.venue,
            [instrument],
            starting_balance=1_000_000,
            fill_model=fill_model,
            equity_fee_model=MakerTakerFeeModel(),
        )
        engine.add_instrument(instrument)
    engine.add_data(first_bars)  # the other venue's bars come first at each timestamp
    engine.add_data(bars)
    probe = NextOpenProbe(_daily_config(traded, signal_index=2, cancel=True), traded)
    engine.add_strategy(probe)
    engine.run()

    entry = _entry(engine)
    assert entry.status == OrderStatus.CANCELED
    assert probe.entry_fill is None
    assert engine.cache.positions() == []
    engine.dispose()


@pytest.mark.integration
def test_a_padded_tick_fills_at_the_instruments_precision():
    """A 0.010 tick (precision 3): the snapped fill must keep 3 decimals or the run aborts."""
    instrument = _instrument("0.010")
    series = [(100, 100.5), (101, 101.5), (101.5, 102.0), (101.033, 103.0), (104, 104.5)]
    bars = _daily_bars(instrument, series)
    engine, probe = _run(instrument, bars, _daily_config(instrument, signal_index=2))

    assert probe.entry_fill is not None
    assert probe.entry_fill.last_px == Price.from_str("101.030")
    assert probe.bracket is not None and probe.bracket.stop.precision == 3
    engine.dispose()


@pytest.mark.integration
@pytest.mark.parametrize("seed", [42, 139])
def test_the_production_fill_model_fills_at_the_open_before_its_slippage(seed):
    """``make_fill_model`` (as a YAML run builds it) may add its one tick of slippage.

    The open is the reference price; slippage, when drawn, is one tick against the order.
    """
    instrument = _instrument()
    bars = _daily_bars(instrument, GAP_UP)
    fill_model = make_fill_model(seed, kind="gap_aware")
    engine, probe = _run(
        instrument, bars, _daily_config(instrument, signal_index=2), fill_model=fill_model
    )

    assert probe.entry_fill is not None
    assert probe.entry_fill.last_px in (Price.from_str("110.00"), Price.from_str("110.01"))
    assert probe.entry_fill.ts_event == bars[3].ts_init
    engine.dispose()


@pytest.mark.integration
def test_a_cancelled_resting_limit_is_not_matched_by_the_next_open():
    """Commands before prices: the queued cancel lands before the book moves to the open.

    A buy limit at 99 rests from bar 1; on bar 2 the strategy cancels it and sends a next-open
    entry instead. Bar 3 opens at 95: only the entry may fill.
    """
    instrument = _instrument()
    series = [(100, 100.5), (101, 101.5), (102, 102.5), (95, 96), (97, 97.5)]
    bars = _daily_bars(instrument, series)
    engine, probe = _run(
        instrument, bars, _daily_config(instrument, signal_index=2, limit_price="99.00")
    )

    assert probe.resting.status == OrderStatus.CANCELED
    assert probe.entry_fill is not None and probe.entry_fill.last_px == Price.from_str("95.00")
    position = engine.cache.position(probe.entry_fill.position_id)
    assert position.quantity == Quantity.from_int(100)
    engine.dispose()


@pytest.mark.integration
def test_a_queued_stop_already_through_the_previous_close_is_rejected_not_filled():
    """Ordinary gap-aware behaviour is unchanged: no fill outside the next bar's range.

    A sell stop at 105 sent while the market is at 102.50 is already triggered. It must be
    rejected as before, not filled at 105 when the next bar opens at 110 and trades 109.5-111.
    """
    instrument = _instrument()
    bars = _daily_bars(instrument, GAP_UP)
    engine, probe = _run(
        instrument,
        bars,
        _daily_config(instrument, signal_index=2, stale_stop="105.00"),
        allow_rejections=True,
    )

    assert probe.stale.status == OrderStatus.REJECTED
    assert probe.stale.filled_qty == Quantity.from_int(0)
    engine.dispose()


@pytest.mark.integration
def test_a_reply_on_another_instrument_waits_for_the_next_bar():
    """A fill callback on A (at N+1's open) that buys B at market reaches the venue with N+2.

    It fills there like any untagged market order on a gap-aware venue, at the book's price:
    B's N+1 close (120.50), stamped N+2. Never at B's N close (102.50), and never during N+1.
    """
    traded = _instrument()
    other = _instrument(symbol="MSFT")
    other_series = [(100, 100.5), (101, 101.5), (102, 102.5), (120, 120.5), (121, 121.5)]
    bars = _daily_bars(traded, GAP_UP[:5])
    other_bars = _daily_bars(other, other_series)
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId("NEXTOPEN-003"), logging=LoggingConfig(bypass_logging=True)
        )
    )
    fill_model = GapAwareFillModel()
    bind_fill_model(fill_model, engine, bars + other_bars)
    add_backtest_venue(
        engine,
        traded.id.venue,
        [traded, other],
        starting_balance=1_000_000,
        fill_model=fill_model,
        equity_fee_model=MakerTakerFeeModel(),
    )
    engine.add_instrument(traded)
    engine.add_instrument(other)
    engine.add_data(bars)
    engine.add_data(other_bars)
    config = _daily_config(traded, signal_index=2, reply_instrument=str(other.id))
    probe = NextOpenProbe(config, traded)
    engine.add_strategy(probe)
    engine.run()

    assert probe.entry_fill is not None
    assert probe.reply.status == OrderStatus.FILLED
    assert probe.reply.avg_px == 120.5
    assert probe.reply.ts_last == other_bars[4].ts_init
    engine.dispose()


@pytest.mark.integration
def test_a_cancel_sent_after_seeing_the_open_does_not_withdraw_a_queued_entry():
    """Two entries queued for N+1; the first's fill callback (at N+1's open) cancels the second.

    A market-on-open order cannot be cancelled after the open: the second fills at the open
    too, and the late cancel is rejected.
    """
    instrument = _instrument()
    bars = _daily_bars(instrument, GAP_UP)
    engine, probe = _run(
        instrument, bars, _daily_config(instrument, signal_index=2, second_cancelled_on_fill=True)
    )

    assert probe.entry_fill is not None
    assert probe.second.status == OrderStatus.FILLED
    assert probe.second.avg_px == 110.0
    engine.dispose()


@pytest.mark.integration
def test_the_legacy_alias_keeps_its_previous_behaviour():
    """An order tagged only MOO_EXIT behaves exactly as before this change.

    It fills at the next open without tick snapping (101.03 on a 0.05 tick), and a cancel on
    its signal bar does not withdraw it (the opt-in cancel rule is for NEXT_OPEN only).
    """
    instrument = _instrument("0.05")
    series = [(100, 100.5), (101, 101.5), (101.5, 102.0), (101.03, 103.0), (104, 104.5)]
    bars = _daily_bars(instrument, series)
    engine, probe = _run(
        instrument, bars, _daily_config(instrument, signal_index=2, legacy=True, cancel=True)
    )

    entry = _entry(engine)
    assert entry.tags == [MOO_EXIT_TAG]
    assert entry.status == OrderStatus.FILLED
    assert probe.entry_fill is not None
    assert probe.entry_fill.last_px == Price.from_str("101.03")
    engine.dispose()


@pytest.mark.integration
def test_a_target_from_the_fill_is_matched_against_the_following_bar():
    """A limit target placed from N+1's fill activates on N+2, against N+2's prices.

    Long at 110.00 (N+1's open), target 114.00. N+1 closes at 116.00, through the target, and
    N+2 gaps down to 112.00 and never trades above 112.50: the target must not fill at N+1's
    stale close (116.00), nor at all on N+2. It is still working afterwards.
    """
    instrument = _instrument()
    series = [(100, 100.5), (101, 101.5), (102, 102.5), (110, 116), (112, 112), (111, 111)]
    bars = _daily_bars(instrument, series)
    engine, probe = _run(
        instrument,
        bars,
        _daily_config(instrument, signal_index=2, place_target=True, stop_distance="20"),
    )

    assert probe.entry_fill is not None and probe.entry_fill.last_px == Price.from_str("110.00")
    assert probe.target.price == Price.from_str("114.00")
    assert probe.target.filled_qty == Quantity.from_int(0)
    assert probe.target.status == OrderStatus.ACCEPTED
    engine.dispose()


@pytest.mark.integration
def test_a_target_from_the_fill_fills_when_the_following_bar_reaches_it():
    """Same entry and target; N+2 opens at 113.00 and trades to 115.50: the target fills on
    N+2 (at its limit or better), with N+2's timestamp."""
    instrument = _instrument()
    series = [(100, 100.5), (101, 101.5), (102, 102.5), (110, 116), (113, 115), (111, 111)]
    bars = _daily_bars(instrument, series)
    engine, probe = _run(
        instrument,
        bars,
        _daily_config(instrument, signal_index=2, place_target=True, stop_distance="20"),
    )

    assert probe.target.status == OrderStatus.FILLED
    assert probe.target.avg_px >= 114.0
    assert probe.target.ts_last == bars[4].ts_init
    engine.dispose()


@pytest.mark.integration
def test_a_cancel_from_a_timer_between_bars_ends_the_entry_cancelled():
    """A time alert between N and N+1 cancels the entry and drains the queue: CANCELED."""
    instrument = _instrument()
    bars = _daily_bars(instrument, GAP_UP)
    config = _daily_config(
        instrument, signal_index=2, timer_after_ns=3_600_000_000_000, cancel_from_timer=True
    )
    engine, probe = _run(instrument, bars, config, allow_rejections=True)

    entry = _entry(engine)
    assert entry.status == OrderStatus.CANCELED
    assert probe.entry_fill is None
    assert engine.cache.positions() == []
    engine.dispose()


TARGET_GAP_AWAY = [(100, 100.5), (101, 101.5), (102, 102.5), (110, 116), (112, 112), (111, 111)]


@pytest.mark.integration
def test_an_untagged_target_keeps_the_venues_existing_behaviour():
    """Only limits tagged NEXT_OPEN are deferred; an untagged one is matched on arrival as
    before (against the fill bar's close, 116.00), so unrelated limits are unaffected."""
    instrument = _instrument()
    bars = _daily_bars(instrument, TARGET_GAP_AWAY)
    config = _daily_config(
        instrument, signal_index=2, place_target=True, untagged_target=True, stop_distance="20"
    )
    engine, probe = _run(instrument, bars, config)

    assert probe.target.status == OrderStatus.FILLED
    assert probe.target.avg_px == 116.0
    engine.dispose()


@pytest.mark.integration
def test_an_ioc_target_that_misses_its_activation_is_cancelled():
    """An IOC target cannot wait for the next bar's prices: it is cancelled, never filled late."""
    instrument = _instrument()
    bars = _daily_bars(instrument, TARGET_GAP_AWAY)
    config = _daily_config(
        instrument, signal_index=2, place_target=True, target_tif="IOC", stop_distance="20"
    )
    engine, probe = _run(instrument, bars, config)

    assert probe.target.status == OrderStatus.CANCELED
    assert probe.target.filled_qty == Quantity.from_int(0)
    engine.dispose()


@pytest.mark.integration
def test_a_target_is_not_filled_stale_when_another_venue_drains_the_queue():
    """Another venue's N+2 bar comes first and drains every queue: the tagged target on this
    venue must still wait for this instrument's N+2 prices (gap away: no fill)."""
    first = _instrument(symbol="MSFT", venue="ARCA")
    traded = _instrument()
    first_bars = _daily_bars(first, TARGET_GAP_AWAY)
    bars = _daily_bars(traded, TARGET_GAP_AWAY)
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId("NEXTOPEN-004"), logging=LoggingConfig(bypass_logging=True)
        )
    )
    fill_model = GapAwareFillModel()
    bind_fill_model(fill_model, engine, first_bars + bars)
    for instrument in (first, traded):
        add_backtest_venue(
            engine,
            instrument.id.venue,
            [instrument],
            starting_balance=1_000_000,
            fill_model=fill_model,
            equity_fee_model=MakerTakerFeeModel(),
        )
        engine.add_instrument(instrument)
    engine.add_data(first_bars)  # the other venue's bars come first at each timestamp
    engine.add_data(bars)
    config = _daily_config(traded, signal_index=2, place_target=True, stop_distance="20")
    probe = NextOpenProbe(config, traded)
    engine.add_strategy(probe)
    engine.run()

    assert probe.target.filled_qty == Quantity.from_int(0)
    assert probe.target.status == OrderStatus.ACCEPTED
    engine.dispose()
