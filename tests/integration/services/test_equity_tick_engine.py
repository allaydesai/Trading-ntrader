"""Equities tick in cents while their bars carry more decimals, through a real engine.

``build_equity`` pads the one-cent tick to the bars' precision (``0.0100`` on QQQ's 4-dp
1-minute bars). This proves Nautilus accepts those bars, fills a market order at the bar's
own sub-cent price, and fills a limit order placed on the cent grid. Run with ``--forked``.
"""

from decimal import Decimal

import pandas as pd
import pytest
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.config import BacktestEngineConfig, LoggingConfig, StrategyConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.trading.strategy import Strategy

from src.services.firstrate.backtest_loader import build_equity

pytestmark = pytest.mark.integration

BAR_TYPE = "QQQ.NASDAQ-1-MINUTE-LAST-EXTERNAL"
# Off the cent grid, as FirstRate 1-minute bars are.
CLOSES = ["402.1234", "402.5678", "403.0011", "403.4567", "403.9999"]


class _Config(StrategyConfig, frozen=True):
    bar_type: str


class _BuyThenLimitSell(Strategy):
    """Market-buy 10 shares on bar 1; on bar 2 rest a cent-grid limit sell below the market."""

    def __init__(self, config: _Config) -> None:
        super().__init__(config)
        self._seen = 0
        self.limit_price: Price | None = None

    def on_start(self) -> None:
        self.subscribe_bars(BarType.from_str(self.config.bar_type))

    def on_bar(self, bar: Bar) -> None:
        self._seen += 1
        instrument_id = bar.bar_type.instrument_id
        if self._seen == 1:
            order = self.order_factory.market(instrument_id, OrderSide.BUY, Quantity.from_int(10))
            self.submit_order(order)
        elif self._seen == 2:
            instrument = self.cache.instrument(instrument_id)
            self.limit_price = instrument.make_price(Decimal("402.55"))
            order = self.order_factory.limit(
                instrument_id, OrderSide.SELL, Quantity.from_int(10), self.limit_price
            )
            self.submit_order(order)


def _bars() -> list[Bar]:
    bar_type = BarType.from_str(BAR_TYPE)
    start = pd.Timestamp("2024-03-04 15:00", tz="UTC").value
    bars = []
    for i, close in enumerate(CLOSES):
        px = Price.from_str(close)
        ts = start + i * 60_000_000_000
        bars.append(Bar(bar_type, px, px, px, px, Quantity.from_int(1000), ts, ts))
    return bars


def test_sub_cent_bars_load_and_fill_on_a_cent_tick():
    bars = _bars()
    equity = build_equity("QQQ.NASDAQ", "QQQ", bars=bars)
    assert equity.price_increment == Price.from_str("0.0100")
    assert equity.price_precision == 4

    engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR")))
    try:
        engine.add_venue(
            venue=Venue("NASDAQ"),
            oms_type=OmsType.NETTING,
            account_type=AccountType.CASH,
            base_currency=USD,
            starting_balances=[Money(1_000_000, USD)],
        )
        engine.add_instrument(equity)
        engine.add_data(bars)
        strategy = _BuyThenLimitSell(_Config(bar_type=BAR_TYPE))
        engine.add_strategy(strategy)
        engine.run()

        assert strategy.limit_price == Price.from_str("402.5500")
        fills = engine.trader.generate_order_fills_report()
        assert len(fills) == 2, "both orders should fill"
        positions = engine.trader.generate_positions_report()
        assert len(positions) == 1
        # The market order fills at the bar's own 4-dp price; the tick does not round it.
        assert Decimal(str(positions.iloc[0]["avg_px_open"])) == Decimal("402.1234")
        assert Decimal(str(positions.iloc[0]["avg_px_close"])) >= Decimal("402.55")
    finally:
        engine.dispose()


class _SubDollarConfig(StrategyConfig, frozen=True):
    bar_type: str
    limit: str


class _SubDollarLimitBuy(Strategy):
    """Rest a buy limit on the 0.0001 grid on bar 1."""

    def __init__(self, config: _SubDollarConfig) -> None:
        super().__init__(config)
        self._done = False

    def on_start(self) -> None:
        self.subscribe_bars(BarType.from_str(self.config.bar_type))

    def on_bar(self, bar: Bar) -> None:
        if self._done:
            return
        self._done = True
        instrument = self.cache.instrument(bar.bar_type.instrument_id)
        price = instrument.make_price(Decimal(self.config.limit))
        order = self.order_factory.limit(
            bar.bar_type.instrument_id, OrderSide.BUY, Quantity.from_int(100), price
        )
        self.submit_order(order)


def test_sub_dollar_window_fills_a_limit_on_the_fine_grid():
    bar_type = BarType.from_str("TQQQ.NASDAQ-1-DAY-LAST-EXTERNAL")
    start = pd.Timestamp("2010-03-01 21:00", tz="UTC").value
    rows = [("0.4600", "0.4700", "0.4550", "0.4567"), ("0.4560", "0.4580", "0.4400", "0.4450")]
    bars = [
        Bar(bar_type, *(Price.from_str(p) for p in row), Quantity.from_int(10_000), ts, ts)
        for row, ts in ((r, start + i * 86_400_000_000_000) for i, r in enumerate(rows))
    ]
    equity = build_equity("TQQQ.NASDAQ", "TQQQ", bars=bars)
    assert equity.price_increment == Price.from_str("0.0001")

    engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR")))
    try:
        engine.add_venue(
            venue=Venue("NASDAQ"),
            oms_type=OmsType.NETTING,
            account_type=AccountType.CASH,
            base_currency=USD,
            starting_balances=[Money(1_000_000, USD)],
        )
        engine.add_instrument(equity)
        engine.add_data(bars)
        engine.add_strategy(
            _SubDollarLimitBuy(_SubDollarConfig(bar_type=str(bar_type), limit="0.4475"))
        )
        engine.run()

        fills = engine.trader.generate_order_fills_report()
        assert len(fills) == 1
        assert Decimal(str(fills.iloc[0]["avg_px"])) == Decimal("0.4475")
    finally:
        engine.dispose()
