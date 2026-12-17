"""Component tests for the next-bar-open entry helpers (``src/core/next_open.py``).

A strategy opts in by sending ``next_open_market_order`` entries on a gap-aware venue; the
venue fills them at the next bar's open (``src/core/fill_models.py``). These tests cover the
strategy-side pieces without running the engine: the tagged order, stops and targets derived
from the fill price on the instrument's tick, and the check that the fill really came after
the signal bar.
"""

from decimal import Decimal
from types import SimpleNamespace

import pytest
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.model.enums import OrderSide, OrderType, TimeInForce
from nautilus_trader.model.identifiers import StrategyId, TraderId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from src.core.fill_models import NEXT_OPEN_TAG, is_next_open
from src.core.next_open import (
    Bracket,
    bracket_from_fill,
    filled_after_signal,
    next_open_market_order,
)

AAPL = TestInstrumentProvider.equity(symbol="AAPL", venue="NASDAQ")  # 0.01 tick


def _tick(increment: str):
    """AAPL with a coarser tick (precision follows the increment)."""
    tick = Price.from_str(increment)
    return type(AAPL)(
        instrument_id=AAPL.id,
        raw_symbol=AAPL.raw_symbol,
        currency=AAPL.quote_currency,
        price_precision=tick.precision,
        price_increment=tick,
        lot_size=AAPL.lot_size,
        ts_event=0,
        ts_init=0,
    )


def _factory(now_ns: int = 0) -> OrderFactory:
    clock = TestClock()
    clock.set_time(now_ns)
    return OrderFactory(TraderId("T-001"), StrategyId("S-001"), clock)


@pytest.mark.component
class TestNextOpenMarketOrder:
    def test_builds_a_market_order_tagged_next_open(self):
        order = next_open_market_order(_factory(), AAPL.id, OrderSide.BUY, Quantity.from_int(10))
        assert order.order_type == OrderType.MARKET
        assert order.side == OrderSide.BUY
        assert order.quantity == Quantity.from_int(10)
        assert order.tags == [NEXT_OPEN_TAG]
        assert is_next_open(order)

    @pytest.mark.parametrize("tif", [TimeInForce.AT_THE_OPEN, TimeInForce.AT_THE_CLOSE])
    def test_auction_time_in_force_is_refused(self, tif):
        # The simulated exchange skips auction market orders before any fill: they would
        # stay SUBMITTED forever. NEXT_OPEN is the tag that gives next-open execution.
        with pytest.raises(ValueError, match="time in force"):
            next_open_market_order(
                _factory(), AAPL.id, OrderSide.BUY, Quantity.from_int(1), time_in_force=tif
            )

    def test_keeps_the_callers_tags_and_options(self):
        order = next_open_market_order(
            _factory(),
            AAPL.id,
            OrderSide.SELL,
            Quantity.from_int(5),
            tags=["ENTRY"],
            time_in_force=TimeInForce.DAY,
        )
        assert order.tags == [NEXT_OPEN_TAG, "ENTRY"]
        assert order.time_in_force == TimeInForce.DAY

    def test_an_untagged_market_order_is_not_next_open(self):
        order = _factory().market(AAPL.id, OrderSide.BUY, Quantity.from_int(1))
        assert not is_next_open(order)


@pytest.mark.component
class TestBracketFromFill:
    """Stop and target from the fill price, on the tick, each snapped toward the fill."""

    def test_long_on_a_coarse_tick(self):
        bracket = bracket_from_fill(
            _tick("0.05"), OrderSide.BUY, Price.from_str("110.00"), Decimal("2.03"), 4
        )
        # 107.97 snaps up to 108.00 (toward the fill); 114.00 is on the tick.
        assert bracket == Bracket(stop=Price.from_str("108.00"), target=Price.from_str("114.00"))

    def test_short_mirrors_the_long(self):
        bracket = bracket_from_fill(
            _tick("0.05"), OrderSide.SELL, Price.from_str("110.00"), Decimal("2.03"), 4.02
        )
        # 112.03 snaps down to 112.00; 105.98 snaps up to 106.00 (both toward the fill).
        assert bracket == Bracket(stop=Price.from_str("112.00"), target=Price.from_str("106.00"))

    def test_target_is_optional(self):
        bracket = bracket_from_fill(AAPL, OrderSide.BUY, Price.from_str("50.10"), Decimal("1.5"))
        assert bracket == Bracket(stop=Price.from_str("48.60"), target=None)

    def test_accepts_a_float_fill_price(self):
        bracket = bracket_from_fill(AAPL, OrderSide.BUY, 50.1, 1.5)
        assert bracket.stop == Price.from_str("48.60")

    @pytest.mark.parametrize("stop, target", [(0, None), (-1, None), (1, 0), (1, -2)])
    def test_distances_must_be_positive(self, stop, target):
        with pytest.raises(ValueError, match="positive"):
            bracket_from_fill(AAPL, OrderSide.BUY, Price.from_str("50.00"), stop, target)

    def test_a_distance_under_one_tick_is_refused(self):
        # A 0.01 stop on a 0.05 tick would snap onto the fill price itself.
        with pytest.raises(ValueError, match="under one tick"):
            bracket_from_fill(_tick("0.05"), OrderSide.BUY, Price.from_str("110.00"), 0.01)
        with pytest.raises(ValueError, match="under one tick"):
            bracket_from_fill(_tick("0.05"), OrderSide.SELL, Price.from_str("110.00"), 1, 0.04)

    def test_an_exit_never_lands_on_the_wrong_side_of_an_off_tick_fill(self):
        # A long filled off-tick at 101.02 (the default-model fallback): a 0.01 stop would
        # snap up to 101.05, above the entry. Refused rather than returned.
        with pytest.raises(ValueError, match="under one tick"):
            bracket_from_fill(_tick("0.05"), OrderSide.BUY, Price.from_str("101.02"), 0.01)
        with pytest.raises(ValueError, match="under one tick"):
            bracket_from_fill(_tick("0.05"), OrderSide.SELL, Price.from_str("101.02"), 1, 0.01)

    def test_an_off_tick_fill_with_room_gives_exits_on_the_correct_side(self):
        bracket = bracket_from_fill(
            _tick("0.05"), OrderSide.BUY, Price.from_str("101.02"), Decimal("0.5"), 1
        )
        assert bracket == Bracket(stop=Price.from_str("100.55"), target=Price.from_str("102.00"))

    def test_entry_side_must_be_buy_or_sell(self):
        with pytest.raises(ValueError, match="side"):
            bracket_from_fill(AAPL, OrderSide.NO_ORDER_SIDE, Price.from_str("50.00"), 1)


@pytest.mark.component
class TestFilledAfterSignal:
    """A next-open fill carries a later timestamp than the order created on the signal bar.

    On a venue without next-bar execution (the default fill model) the order fills on the
    signal bar itself, at its close: the strategy can detect that misconfiguration.
    """

    def test_a_fill_on_a_later_bar(self):
        order = next_open_market_order(_factory(100), AAPL.id, OrderSide.BUY, Quantity.from_int(1))
        assert filled_after_signal(order, SimpleNamespace(ts_event=200))

    def test_the_submit_time_counts_not_the_creation_time(self):
        # Built at 100, submitted on a later signal bar at 300, filled at 300 (its close, on
        # the default model): that is the signal bar, whatever the creation time.
        order = next_open_market_order(_factory(100), AAPL.id, OrderSide.BUY, Quantity.from_int(1))
        order.apply(TestEventStubs.order_submitted(order, ts_event=300))
        assert not filled_after_signal(order, SimpleNamespace(ts_event=300))
        assert filled_after_signal(order, SimpleNamespace(ts_event=400))

    def test_a_fill_on_the_signal_bar(self):
        order = next_open_market_order(_factory(100), AAPL.id, OrderSide.BUY, Quantity.from_int(1))
        assert not filled_after_signal(order, SimpleNamespace(ts_event=100))
