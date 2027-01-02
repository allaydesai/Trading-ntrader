"""Close-stamped imported bars in a real BacktestEngine: no look-ahead, clean aggregation.

Every bar here comes from the importers' own parsers reading vendor-format files, so the
stamps are exactly what an ``import`` writes (``src/services/bar_timestamps.py``):

- intraday: a 1-minute bar is delivered when it closes, so a time alert at 09:45 New York
  has seen the 09:44 bar and never the 09:45 one, and Nautilus' internal 15-minute bars hold
  exactly the 1-minute bars inside their window;
- daily -> weekly: ``1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL`` holds Monday to Friday (Monday to
  Sunday for crypto) and a ``NEXT_OPEN`` entry on the weekly bar fills at the next Monday's
  open (``next_open_market_order``, PR #113).

Each case also runs the same rows stamped at their open (the stored layout of catalogs not yet
rebuilt) to show the look-ahead that the close stamp removes. Runs under ``--forked``.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig, StrategyConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import TraderId, Venue
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Money
from nautilus_trader.trading.strategy import Strategy

from src.services.crypto.coin_specs import get_coin_spec
from src.services.crypto.instrument_builder import build_crypto_pair
from src.services.firstrate.parsers.firstrate_crypto_parser import FirstRateCryptoParser
from src.services.firstrate.parsers.firstrate_csv_parser import FirstRateCsvParser
from tests.integration.core.test_next_open_entries import ProbeConfig, _instrument, _run

NY = "America/New_York"
MINUTE_NS = 60_000_000_000


def _ny_ns(text: str) -> int:
    return int(pd.Timestamp(text, tz=NY).value)


def _open_stamped(bars: list[Bar], back: int | None = None) -> list[Bar]:
    """The same bars stamped at their open, as catalogs imported before close stamps hold.

    ``back`` is close minus open (default: the spacing of the bars, an intraday step).
    """
    step = back if back is not None else bars[1].ts_init - bars[0].ts_init
    return [
        Bar(
            b.bar_type, b.open, b.high, b.low, b.close, b.volume, b.ts_init - step, b.ts_init - step
        )
        for b in bars
    ]


class RecorderConfig(StrategyConfig, frozen=True):
    """Record every bar of ``bar_types`` and, optionally, what was seen at an alert."""

    bar_types: tuple[str, ...]
    alert_ns: int = 0


class Recorder(Strategy):
    def __init__(self, config: RecorderConfig) -> None:
        super().__init__(config)
        self.seen: list[tuple[str, Bar, int]] = []  # (bar type, bar, clock when delivered)
        self.at_alert: list[Bar] = []

    def on_start(self) -> None:
        for bar_type in self.config.bar_types:
            self.subscribe_bars(BarType.from_str(bar_type))
        if self.config.alert_ns:
            self.clock.set_time_alert_ns("cutoff", self.config.alert_ns, self._on_alert)

    def _on_alert(self, _event) -> None:
        self.at_alert = [bar for _, bar, _ in self.seen]

    def on_bar(self, bar: Bar) -> None:
        self.seen.append((str(bar.bar_type), bar, self.clock.timestamp_ns()))

    def of(self, bar_type: str) -> list[Bar]:
        """Bars of ``bar_type``; an internal bar reports its type without the ``@`` source."""
        return [bar for kind, bar, _ in self.seen if kind == bar_type.split("@")[0]]


def _engine(instrument: Instrument, bars: list[Bar], config: RecorderConfig) -> Recorder:
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId("CLOSESTAMP-001"), logging=LoggingConfig(bypass_logging=True)
        )
    )
    engine.add_venue(
        venue=Venue(str(instrument.id.venue)),
        oms_type=OmsType.HEDGING,
        account_type=AccountType.CASH if "KRAKEN" in str(instrument.id) else AccountType.MARGIN,
        starting_balances=[Money(1_000_000, USD)],
    )
    engine.add_instrument(instrument)
    engine.add_data(bars)
    recorder = Recorder(config)
    engine.add_strategy(recorder)
    engine.run()
    engine.dispose()
    return recorder


def _session_rows(day: str, minutes: int) -> list[str]:
    """FirstRate 1-minute rows from 09:30 New York; bar ``i`` opens at ``100 + i``."""
    start = pd.Timestamp(f"{day} 09:30")
    rows = []
    for i in range(minutes):
        label = (start + pd.Timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        o = 100 + i
        rows.append(f"{label},{o}.00,{o}.75,{o - 1}.25,{o}.50,{1000 + i}")
    return rows


def _parse(tmp_path: Path, name: str, rows: list[str], bar_type: BarType, parser) -> list[Bar]:
    path = tmp_path / name
    path.write_text("\n".join(rows) + "\n")
    return parser.parse_file(path, bar_type.instrument_id, bar_type)


@pytest.fixture
def equity() -> Instrument:
    return _instrument()


@pytest.fixture
def minute_bars(tmp_path: Path, equity: Instrument) -> list[Bar]:
    bar_type = BarType.from_str(f"{equity.id}-1-MINUTE-LAST-EXTERNAL")
    rows = _session_rows("2024-03-13", 45)  # 09:30 .. 10:14 labels
    return _parse(tmp_path, "AAPL_1min.txt", rows, bar_type, FirstRateCsvParser())


@pytest.mark.integration
def test_imported_minute_bars_keep_their_ohlcv_and_are_stamped_at_the_close(minute_bars):
    first = minute_bars[0]
    assert first.ts_event == first.ts_init == _ny_ns("2024-03-13 09:31")
    assert (str(first.open), str(first.high), str(first.low), str(first.close)) == (
        "100.00",
        "100.75",
        "99.25",
        "100.50",
    )
    assert first.volume.as_double() == 1000


@pytest.mark.integration
def test_a_bar_is_delivered_when_it_closes_never_before(equity, minute_bars):
    bar_type = str(minute_bars[0].bar_type)
    recorder = _engine(equity, minute_bars, RecorderConfig(bar_types=(bar_type,)))
    for i, (_, bar, now) in enumerate(recorder.seen):
        opened = _ny_ns("2024-03-13 09:30") + i * MINUTE_NS
        assert bar.open.as_double() == 100 + i  # the bar opening at label i
        assert now == bar.ts_init == opened + MINUTE_NS  # seen at its close


@pytest.mark.integration
def test_a_09_45_cutoff_has_seen_the_09_44_bar_and_not_the_09_45_one(equity, minute_bars):
    """The 09:45 bar (open 115) is still trading at 09:45: a cutoff there must not see it."""
    bar_type = str(minute_bars[0].bar_type)
    alert = _ny_ns("2024-03-13 09:45")

    closed = _engine(equity, minute_bars, RecorderConfig((bar_type,), alert_ns=alert))
    assert closed.at_alert[-1].open.as_double() == 114  # the 09:44-09:45 bar, just closed
    assert len(closed.at_alert) == 15

    opened = _engine(
        equity, _open_stamped(minute_bars), RecorderConfig((bar_type,), alert_ns=alert)
    )
    assert opened.at_alert[-1].open.as_double() == 115  # look-ahead: the 09:45 bar's OHLCV


@pytest.mark.integration
def test_internal_15_minute_bars_hold_exactly_the_minutes_inside_them(equity, minute_bars):
    minute = str(minute_bars[0].bar_type)
    quarter = f"{equity.id}-15-MINUTE-LAST-INTERNAL@1-MINUTE-EXTERNAL"
    recorder = _engine(equity, minute_bars, RecorderConfig(bar_types=(minute, quarter)))

    quarters = recorder.of(quarter)
    assert [b.ts_init for b in quarters] == [
        _ny_ns("2024-03-13 09:45"),
        _ny_ns("2024-03-13 10:00"),
        _ny_ns("2024-03-13 10:15"),
    ]
    first = quarters[0]  # minutes 09:30..09:44: opens 100..114
    assert first.open.as_double() == 100
    assert first.high.as_double() == 114.75
    assert first.close.as_double() == 114.50
    assert first.volume.as_double() == sum(1000 + i for i in range(15))
    # The 15-minute bar arrives after the 1-minute bar that completes it, at the same instant.
    order = [(kind, bar.ts_init) for kind, bar, _ in recorder.seen]
    completes = order.index((minute, first.ts_init))
    assert order.index((quarter.split("@")[0], first.ts_init)) == completes + 1

    leaky = _engine(equity, _open_stamped(minute_bars), RecorderConfig((minute, quarter)))
    # Since nautilus 1.231 a first bar stamped exactly on a boundary closes a window of its own
    # (1.221 folded it into the next one), so the quarter ending 09:45 is the second bar.
    until_09_45 = leaky.of(quarter)[1]
    assert until_09_45.ts_init == first.ts_init
    assert until_09_45.close.as_double() == 115.50  # took the 09:45 bar's close


# --- daily -> weekly -------------------------------------------------------------------


def _weekday_rows(start: str, ohlc: list[tuple[float, float]]) -> list[str]:
    days = pd.bdate_range(start, periods=len(ohlc))
    return [
        f"{d:%Y-%m-%d},{o:.2f},{max(o, c) + 0.5:.2f},{min(o, c) - 0.5:.2f},{c:.2f},1000000"
        for d, (o, c) in zip(days, ohlc)
    ]


WEEK_1 = [(100, 100.5), (101, 101.5), (102, 102.5), (103, 103.5), (104, 104.5)]
WEEK_2 = [(120, 120.5), (121, 121.5), (122, 122.5), (123, 123.5), (124, 124.5)]


@pytest.mark.integration
def test_imported_daily_bars_close_at_16_00_new_york(tmp_path, equity):
    bar_type = BarType.from_str(f"{equity.id}-1-DAY-LAST-EXTERNAL")
    bars = _parse(
        tmp_path,
        "AAPL_1day.txt",
        _weekday_rows("2024-03-04", WEEK_1),
        bar_type,
        FirstRateCsvParser(),
    )
    assert [b.ts_init for b in bars] == [
        _ny_ns(f"2024-03-{day:02d} 16:00") for day in (4, 5, 6, 7, 8)
    ]


@pytest.mark.integration
def test_weekly_bars_from_imported_daily_bars_fill_next_open_on_the_following_monday(
    tmp_path, equity
):
    """Week 1 is Mon 4 to Fri 8 Mar 2024 (closes 104.50); Monday 11 Mar gaps open to 120.00."""
    bar_type = BarType.from_str(f"{equity.id}-1-DAY-LAST-EXTERNAL")
    rows = _weekday_rows("2024-03-04", WEEK_1 + WEEK_2 + [(125, 125.5)])
    bars = _parse(tmp_path, "AAPL_1day.txt", rows, bar_type, FirstRateCsvParser())
    weekly = f"{equity.id}-1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL"

    engine, probe = _run(equity, bars, ProbeConfig(bar_type=weekly, signal_index=0))

    assert probe.signal_bar is not None
    assert probe.signal_bar.open == bars[0].open  # Monday's open ...
    assert probe.signal_bar.close == bars[4].close  # ... to Friday's close: Mon-Fri
    # Emitted at the week boundary (Monday 00:00 UTC), before Monday's session opens.
    assert probe.signal_bar.ts_init == pd.Timestamp("2024-03-11", tz="UTC").value
    monday = bars[5]
    assert probe.entry_fill is not None
    assert probe.entry_fill.last_px == monday.open  # 120.00, not Friday's 104.50
    assert probe.entry_fill.ts_event == monday.ts_init == _ny_ns("2024-03-11 16:00")
    assert probe.after_signal is True
    engine.dispose()


def _crypto_rows(start: str, days: int) -> list[str]:
    """Daily UTC rows; day ``i`` opens at ``1000 + i``."""
    dates = pd.date_range(start, periods=days, freq="D")
    return [
        f"{d:%Y-%m-%d},{1000 + i}.0,{1000 + i}.5,{999 + i}.5,{1000 + i}.2,10.5"
        for i, d in enumerate(dates)
    ]


@pytest.mark.integration
def test_crypto_weeks_from_imported_daily_bars_run_monday_to_sunday(tmp_path):
    instrument = build_crypto_pair(get_coin_spec("BTC"))
    bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
    rows = _crypto_rows("2024-03-04", 15)  # Mon 4 Mar .. Mon 18 Mar
    bars = _parse(tmp_path, "BTC_full_1day.txt", rows, bar_type, FirstRateCryptoParser())
    # Sunday's close: the last microsecond of Sunday, just before the week boundary.
    assert bars[6].ts_init == pd.Timestamp("2024-03-11", tz="UTC").value - 1_000
    weekly = f"{instrument.id}-1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL"

    weeks = _engine(instrument, bars, RecorderConfig(bar_types=(weekly,))).of(weekly)
    assert weeks[0].open == bars[0].open  # Monday 4 Mar ...
    assert weeks[0].close == bars[6].close  # ... to Sunday 10 Mar
    assert weeks[1].open == bars[7].open  # the next week starts with Monday 11 Mar

    opened = _open_stamped(bars, back=86_400 * 10**9 - 1_000)  # opens at UTC midnight
    folded = _engine(instrument, opened, RecorderConfig(bar_types=(weekly,)))
    week = folded.of(weekly)[1]  # [0] is Monday 4 Mar alone, stamped on the boundary itself
    assert week.ts_init == weeks[0].ts_init
    assert week.close == bars[7].close  # open stamps pull Monday back
