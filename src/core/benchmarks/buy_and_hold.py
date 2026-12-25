"""Buy-and-hold benchmark.

The research loop never reads a strategy's result in isolation: it is compared
with buying the same instrument on the same window and holding it. The
benchmark is a Nautilus strategy run through the same orchestrator, engine,
fill model, commission model and metric code as the strategy it is measured
against.

**Backtest-only by construction.** The position is closed in ``on_stop``: at
the end of a backtest the engine stops the trader and then processes the venues
once more, so the exit fills at the last price and the gain lands in the
account balance the metrics read (they count realised P&L only). A gap-aware
venue holds orders for the next bar, and here there is none, so its orders carry
``RUN_END_TAG``: the exit fills at the last price there too. Closing everything on
stop is exactly what a live strategy must never do, so this class lives outside
``src/core/strategies/`` and is **not** registered in ``StrategyRegistry`` —
``live create`` cannot select it, and the live-path guards that scan the
strategies folder do not need an exemption. It is run by module path (see
``src.core.benchmarks.BENCHMARKS``).
"""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model import Bar, BarType, InstrumentId
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.trading.strategy import Strategy
from pydantic import BaseModel, Field

from src.core.crypto_costs import count_order_below_minimum, track_orders_below_minimum
from src.core.fill_models import RUN_END_TAG
from src.core.fx_rates import fx_units
from src.core.position_sizing import (
    crypto_units,
    instrument_multiplier,
    is_crypto,
    is_fx_pair,
    units_for_notional,
)


class BuyAndHoldConfig(StrategyConfig, kw_only=True, frozen=True):  # type: ignore[misc]
    """Configuration for the buy-and-hold benchmark."""

    instrument_id: InstrumentId
    bar_type: BarType
    allocation_pct: Decimal = Decimal("100")


class BuyAndHoldParameters(BaseModel):
    """User-settable parameters of the buy-and-hold benchmark."""

    allocation_pct: Decimal = Field(
        default=Decimal("100"),
        gt=0,
        le=100,
        description="Percent of starting cash invested on the first bar",
    )


class BuyAndHold(Strategy):
    """Buy ``allocation_pct`` of the cash on the first bar (whole shares; coins fractionally)."""

    def __init__(self, config: BuyAndHoldConfig) -> None:
        """Initialize the benchmark."""
        super().__init__(config)
        self.instrument_id = self.config.instrument_id
        self.bar_type = self.config.bar_type
        self._bought = False

    def on_start(self) -> None:
        """Look up the instrument and subscribe to bars."""
        self.instrument = self.cache.instrument(self.instrument_id)
        if self.instrument is None:
            self.log.error(f"Instrument not found: {self.instrument_id}")
            self.stop()
            return
        if is_crypto(self.instrument):  # the saved run reports its drop count (crypto M5)
            track_orders_below_minimum(self.cache, self.instrument_id)
        self.subscribe_bars(self.bar_type)

    def on_bar(self, bar: Bar) -> None:
        """Buy once, on the first bar."""
        if self._bought or bar.bar_type != self.bar_type:
            return
        self._bought = True
        quantity = self._entry_quantity(Decimal(str(bar.close)))
        if quantity <= 0:
            self.log.warning("Allocation buys less than one share (or minimum order); holding cash")
            if is_crypto(self.instrument):  # saved with the run (crypto M5)
                count_order_below_minimum(self.cache, self.instrument_id)
            return
        order = self.order_factory.market(
            instrument_id=self.instrument_id,
            order_side=OrderSide.BUY,
            quantity=self.instrument.make_qty(quantity),
            tags=[RUN_END_TAG],  # matters only when the first bar is also the last
        )
        self.submit_order(order)

    def on_stop(self) -> None:
        """Close the position so the result is realised in the account balance."""
        self.close_all_positions(self.instrument_id, tags=[RUN_END_TAG])

    def _entry_quantity(self, price: Decimal) -> Decimal:
        account = self.portfolio.account(self.instrument_id.venue)
        # An FX venue's account is single-currency USD (FX M3): its cash is never in JPY.
        currency = account.base_currency or self.instrument.quote_currency
        cash = account.balance_total(currency).as_decimal()
        budget = cash * self.config.allocation_pct / Decimal(100)
        if is_fx_pair(self.instrument):  # base units worth the USD budget (FX M4)
            return fx_units(budget, price, self.instrument, self.cache)
        if is_crypto(self.instrument):  # fractional coins, floored; 0 under the minimum (C13)
            return crypto_units(budget, price, self.instrument)
        # Exposure, not cash: a futures contract costs price x multiplier (ES 50), so
        # $1M buys 2 ES contracts, not 140. Shares have multiplier 1 (unchanged).
        units = units_for_notional(budget, price, instrument_multiplier(self.instrument))
        return units.to_integral_value(rounding=ROUND_FLOOR)
