"""Does the engine apply the fill model's ``prob_slippage`` to bar-driven market orders?

Task 1.3 of the random-entry baseline: the baseline must charge the same one-tick slippage
draw as the engine, or none if the engine charges none. A strategy submits a market order on
every bar of a default (not gap-aware) venue built with ``make_fill_model(seed)``, as every
backtest's venue is, and every fill is compared with its bar's close.

Observed (nautilus_trader 1.220): yes. About 1 % of fills land one tick worse than the close,
always against the order. ``CostSpec.slippage_prob`` is set to match.

Integration tier and ``--forked``: a real ``BacktestEngine`` run.
"""

import pandas as pd
import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig, StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import InstrumentId, TraderId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.trading.strategy import Strategy

from src.core.backtest_venue import add_backtest_venue
from src.core.baselines.costs import ENGINE_SLIPPAGE_PROB, CostSpec
from src.core.fee_models import IBKRCommissionModel
from src.core.fill_model import make_fill_model
from src.core.fill_models import bind_fill_model

pytestmark = pytest.mark.integration

ORDERS = 400


class _FlipConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType


class _Flip(Strategy):
    """Buys on even bars and sells on odd ones: one market order per bar."""

    def __init__(self, config: _FlipConfig) -> None:
        super().__init__(config)
        self._count = 0

    def on_start(self) -> None:
        self.subscribe_bars(self.config.bar_type)

    def on_bar(self, bar: Bar) -> None:
        side = OrderSide.BUY if self._count % 2 == 0 else OrderSide.SELL
        self._count += 1
        order = self.order_factory.market(self.config.instrument_id, side, Quantity.from_int(100))
        self.submit_order(order)


def _bars(bar_type: BarType) -> list[Bar]:
    start = pd.Timestamp("2020-01-01", tz="UTC")
    bars = []
    for i in range(ORDERS):
        close = 100 + (i % 7)
        ts = int((start + pd.Timedelta(days=i)).value)
        bars.append(
            Bar(
                bar_type,
                Price.from_str(f"{close - 0.5:.2f}"),
                Price.from_str(f"{close + 1:.2f}"),
                Price.from_str(f"{close - 1.5:.2f}"),
                Price.from_str(f"{close:.2f}"),
                Quantity.from_int(10_000_000),
                ts,
                ts,
            )
        )
    return bars


def test_bar_driven_market_orders_slip_one_tick_against_the_order_about_one_percent():
    instrument = TestInstrumentProvider.equity("SPY", "XNAS")
    bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
    bars = _bars(bar_type)
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id=TraderId("SLIP-001"), logging=LoggingConfig(bypass_logging=True)
        )
    )
    fill_model = make_fill_model(7)
    bind_fill_model(fill_model, engine, bars)
    add_backtest_venue(
        engine,
        instrument.id.venue,
        [instrument],
        starting_balance=10_000_000,
        fill_model=fill_model,
        equity_fee_model=IBKRCommissionModel(),
    )
    engine.add_instrument(instrument)
    engine.add_data(bars)
    engine.add_strategy(_Flip(_FlipConfig(instrument_id=instrument.id, bar_type=bar_type)))
    engine.run()

    close_at = {bar.ts_init: bar.close.as_double() for bar in bars}
    moves = []
    for order in engine.cache.orders():
        for event in order.events:
            if isinstance(event, OrderFilled):
                move = round(event.last_px.as_double() - close_at[event.ts_event], 2)
                moves.append(move if order.side == OrderSide.BUY else -move)
    engine.dispose()

    assert len(moves) == ORDERS
    assert set(moves) <= {0.0, 0.01}  # at the close, or one tick against the order
    slipped = moves.count(0.01) / len(moves)
    assert 0 < slipped < 0.04
    assert CostSpec().slippage_prob == ENGINE_SLIPPAGE_PROB == 0.01
