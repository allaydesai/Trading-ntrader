"""Timer-sent ``NEXT_OPEN`` entries on close-stamped bars never fill at an earlier open.

Bars are stamped at their close (``src/services/bar_timestamps.py``), so the engine reaches a
bar at its close while its open lies earlier. An entry sent from a time alert while that bar
is trading (after its open, before its close) must not fill at its open, a price from before
the order existed; it is rejected (no fill, no position). An entry sent before the bar opened,
from ``on_bar`` at the previous close or from a timer before the session, fills at the open.

Bars come from the importers' parsers. Venue: the production gap-aware backtest venue. Runs
under ``--forked``.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.backtest.models import MakerTakerFeeModel
from nautilus_trader.config import LoggingConfig, StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderFilled, OrderRejected
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy

from src.core.backtest_venue import add_backtest_venue
from src.core.fill_models import GapAwareFillModel, bind_fill_model
from src.core.next_open import next_open_market_order
from src.services.firstrate.parsers.firstrate_csv_parser import FirstRateCsvParser
from tests.integration.core.test_next_open_entries import _instrument

NY = "America/New_York"


def _ny_ns(text: str) -> int:
    return int(pd.Timestamp(text, tz=NY).value)


class TimerEntryConfig(StrategyConfig, frozen=True):
    """On bar ``arm_index``, set an alert at ``alert_ns`` that sends one NEXT_OPEN buy."""

    bar_type: str
    arm_index: int
    alert_ns: int


class TimerEntry(Strategy):
    def __init__(self, config: TimerEntryConfig, instrument: Instrument) -> None:
        super().__init__(config)
        self.instrument = instrument
        self.bars_seen = 0
        self.fills: list[OrderFilled] = []
        self.rejections: list[OrderRejected] = []
        self.positions: list = []

    def on_start(self) -> None:
        self.subscribe_bars(BarType.from_str(self.config.bar_type))

    def on_bar(self, bar: Bar) -> None:
        if self.bars_seen == self.config.arm_index:
            self.clock.set_time_alert_ns("entry", self.config.alert_ns, self._enter)
        self.bars_seen += 1

    def _enter(self, _event) -> None:
        order = next_open_market_order(
            self.order_factory, self.instrument.id, OrderSide.BUY, Quantity.from_int(100)
        )
        self.submit_order(order)

    def on_order_filled(self, event: OrderFilled) -> None:
        self.fills.append(event)

    def on_order_rejected(self, event: OrderRejected) -> None:
        self.rejections.append(event)


def _run(instrument: Instrument, bars: list[Bar], config: TimerEntryConfig) -> TimerEntry:
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId("TIMERENTRY-001"), logging=LoggingConfig(bypass_logging=True)
        )
    )
    fill_model = GapAwareFillModel()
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
    strategy = TimerEntry(config, instrument)
    engine.add_strategy(strategy)
    engine.run()
    strategy.positions = list(engine.cache.positions())
    engine.dispose()
    return strategy


def _parse(tmp_path: Path, rows: list[str], bar_type: BarType) -> list[Bar]:
    path = tmp_path / "AAPL.txt"
    path.write_text("\n".join(rows) + "\n")
    return FirstRateCsvParser().parse_file(path, bar_type.instrument_id, bar_type)


@pytest.fixture
def equity() -> Instrument:
    return _instrument()


@pytest.fixture
def daily(tmp_path, equity) -> list[Bar]:
    """Mon 4 .. Fri 8 Mar 2024; each day opens 10 above the previous close (a gap)."""
    days = pd.bdate_range("2024-03-04", periods=5)
    rows = [
        f"{d:%Y-%m-%d},{100 + 10 * i}.00,{101 + 10 * i}.00,{99 + 10 * i}.00,{100 + 10 * i}.50,1000"
        for i, d in enumerate(days)
    ]
    bar_type = BarType.from_str(f"{equity.id}-1-DAY-LAST-EXTERNAL")
    return _parse(tmp_path, rows, bar_type)


@pytest.mark.integration
def test_a_noon_timer_entry_never_fills_at_that_mornings_open(equity, daily):
    """Sent Wed 12:00 New York, while Wednesday trades: Wednesday's 09:30 open is gone."""
    config = TimerEntryConfig(
        bar_type=str(daily[0].bar_type), arm_index=1, alert_ns=_ny_ns("2024-03-06 12:00")
    )
    strategy = _run(equity, daily, config)

    assert all(f.last_px != daily[2].open for f in strategy.fills)  # never Wednesday's open
    assert strategy.fills == []  # rejected at Wednesday's close, not filled later
    assert len(strategy.rejections) == 1
    assert strategy.positions == []


@pytest.mark.integration
def test_a_timer_entry_before_the_session_fills_at_its_open(equity, daily):
    """Sent Wed 08:00 New York, before the 09:30 open: fills at Wednesday's open."""
    config = TimerEntryConfig(
        bar_type=str(daily[0].bar_type), arm_index=1, alert_ns=_ny_ns("2024-03-06 08:00")
    )
    strategy = _run(equity, daily, config)

    [fill] = strategy.fills
    assert fill.last_px == daily[2].open
    assert fill.ts_event == daily[2].ts_init == _ny_ns("2024-03-06 16:00")


@pytest.fixture
def half_hours(tmp_path, equity) -> list[Bar]:
    """Six 30-minute bars from 09:30 New York; bar ``i`` opens at ``100 + 10 * i``."""
    start = pd.Timestamp("2024-03-06 09:30")
    rows = []
    for i in range(6):
        label = (start + pd.Timedelta(minutes=30 * i)).strftime("%Y-%m-%d %H:%M:%S")
        o = 100 + 10 * i
        rows.append(f"{label},{o}.00,{o + 1}.00,{o - 1}.00,{o}.50,1000")
    bar_type = BarType.from_str(f"{equity.id}-30-MINUTE-LAST-EXTERNAL")
    return _parse(tmp_path, rows, bar_type)


@pytest.mark.integration
def test_an_intraday_timer_entry_inside_a_bar_is_rejected(equity, half_hours):
    """Sent 10:10, inside the 10:00-10:30 bar: its 10:00 open (110) is not available."""
    config = TimerEntryConfig(
        bar_type=str(half_hours[0].bar_type), arm_index=0, alert_ns=_ny_ns("2024-03-06 10:10")
    )
    strategy = _run(equity, half_hours, config)

    assert strategy.fills == []
    assert len(strategy.rejections) == 1


@pytest.mark.integration
def test_an_intraday_timer_entry_at_a_bar_open_fills_at_that_open(equity, half_hours):
    """Sent at 10:00 exactly, after the 09:30 bar closed: fills at the 10:00 bar's open."""
    config = TimerEntryConfig(
        bar_type=str(half_hours[0].bar_type), arm_index=0, alert_ns=_ny_ns("2024-03-06 10:00")
    )
    strategy = _run(equity, half_hours, config)

    [fill] = strategy.fills
    assert fill.last_px == half_hours[1].open  # 110.00
    assert fill.ts_event == half_hours[1].ts_init == _ny_ns("2024-03-06 10:30")


# --- IBKR-fetched daily bars: stamped one nanosecond before UTC midnight -----------------

IB_DAY_END = pd.Timedelta(days=1) - pd.Timedelta(1, unit="ns")


def _ib_daily(equity: Instrument, ohlc: list[tuple[float, float]], start: str) -> list[Bar]:
    """Weekday daily bars stamped like the Nautilus IB adapter: ``D 23:59:59.999999999`` UTC."""
    from nautilus_trader.model.objects import Price

    bar_type = BarType.from_str(f"{equity.id}-1-DAY-LAST-EXTERNAL")
    bars = []
    for day, (o, c) in zip(pd.bdate_range(start, periods=len(ohlc), tz="UTC"), ohlc):
        ts = int((day + IB_DAY_END).value)
        bars.append(
            Bar(
                bar_type,
                Price.from_str(f"{o:.2f}"),
                Price.from_str(f"{max(o, c) + 0.5:.2f}"),
                Price.from_str(f"{min(o, c) - 0.5:.2f}"),
                Price.from_str(f"{c:.2f}"),
                Quantity.from_int(1000),
                ts,
                ts,
            )
        )
    return bars


IB_WEEK_1 = [(100, 100.5), (101, 101.5), (102, 102.5), (103, 103.5), (104, 104.5)]
IB_WEEK_2 = [(120, 120.5), (121, 121.5), (122, 122.5)]


@pytest.mark.integration
def test_a_weekly_entry_on_ibkr_daily_bars_fills_at_mondays_open(equity):
    """Week 1 is Mon 4 - Fri 8 Mar 2024; the weekly bar fires Mon 11 Mar 00:00 UTC, before
    Monday's session: its NEXT_OPEN entry fills at Monday's open (120.00), as on main."""
    from tests.integration.core.test_next_open_entries import ProbeConfig
    from tests.integration.core.test_next_open_entries import _run as run_probe

    bars = _ib_daily(equity, IB_WEEK_1 + IB_WEEK_2, "2024-03-04")
    weekly = f"{equity.id}-1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL"
    engine, probe = run_probe(equity, bars, ProbeConfig(bar_type=weekly, signal_index=0))

    assert probe.signal_bar is not None and probe.signal_bar.close == bars[4].close
    monday = bars[5]
    assert probe.entry_fill is not None
    assert probe.entry_fill.last_px == monday.open
    assert probe.entry_fill.ts_event == monday.ts_init
    engine.dispose()


@pytest.mark.integration
def test_a_midday_timer_entry_on_ibkr_daily_bars_is_still_rejected(equity):
    """Sent Wed 6 Mar 12:00 New York, while Wednesday trades: never Wednesday's 09:30 open."""
    bars = _ib_daily(equity, IB_WEEK_1, "2024-03-04")
    config = TimerEntryConfig(
        bar_type=str(bars[0].bar_type), arm_index=1, alert_ns=_ny_ns("2024-03-06 12:00")
    )
    strategy = _run(equity, bars, config)

    assert strategy.fills == []
    assert len(strategy.rejections) == 1
