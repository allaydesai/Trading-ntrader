"""What the default fill model does with a bracket's exits, on a real BacktestEngine.

Both behaviours changed with nautilus 1.231, and both decide a run's money. A stop the
market gaps through fills at the price it gapped to; up to 1.221 it filled at its trigger, a
price the bar never traded. An exit filled in part leaves the other exit working for what
is still held; up to 1.221 it was cancelled, which left the rest unprotected.
Requires --forked.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.orders import Order

from src.core.fill_model import make_fill_model
from tests.integration.core.test_gap_aware_fills import QTY, Ohlc, Outcome
from tests.integration.core.test_gap_aware_fills import run as run  # noqa: F401  # fixture

pytestmark = pytest.mark.integration

#: Filling 100 shares takes the four prices of a bar 40 shares at a time.
THIN = 160
LIQUID = 1_000_000


def _bracket(side: OrderSide, stop: str, target: str):
    return lambda s: s.bracket(side, stop, target, tp_post_only=False)


@pytest.mark.parametrize(
    "side, stop, target, gapped",
    [
        (OrderSide.BUY, "235.00", "300.00", (230, 232, 228, 231)),
        (OrderSide.SELL, "245.00", "200.00", (250, 252, 248, 249)),
    ],
    ids=["sell-stop", "buy-stop"],
)
def test_a_stop_gapped_through_fills_at_the_open(run, side, stop, target, gapped: Ohlc):  # noqa: F811
    out = run(240, [gapped], _bracket(side, stop, target), fill_model=make_fill_model(seed=42))

    entry, exit_ = out.fill(out.entry), out.fill(out.order(OrderType.STOP_MARKET, child=True))
    assert entry.last_px.as_decimal() == Decimal("240.00")
    assert exit_.last_px == out.next_bar.open
    (position,) = out.engine.cache.positions_closed()
    fees = entry.commission.as_decimal() + exit_.commission.as_decimal()
    assert position.realized_pnl.as_decimal() == Decimal(-10 * 100) - fees


#: A bar that only touches the target, then one that runs through the stop.
TWO_BARS = pytest.mark.parametrize(
    "side, stop, target, touch, back",
    [
        (OrderSide.BUY, "235.00", "245.00", (241, 245, 240, 241), (236, 237, 233, 234)),
        (OrderSide.SELL, "245.00", "235.00", (239, 240, 235, 239), (244, 247, 243, 246)),
    ],
    ids=["long", "short"],
)


def _exits(out: Outcome) -> tuple[Order, Order]:
    return out.order(OrderType.STOP_MARKET, child=True), out.target


@TWO_BARS
def test_a_target_filled_in_part_leaves_the_stop_for_the_rest(run, side, stop, target, touch, back):  # noqa: F811
    action, quiet = _bracket(side, stop, target), [LIQUID, LIQUID]
    model = make_fill_model(seed=42)

    guard, partly = _exits(run(240, [touch], action, model, volume=[*quiet, THIN]))
    rest = QTY - partly.filled_qty
    assert 0 < rest < QTY
    assert guard.is_open, "what is still held has lost its stop"
    assert guard.leaves_qty == rest

    model = make_fill_model(seed=42)
    out = run(240, [touch, back], action, model, volume=[*quiet, THIN, LIQUID])
    guard, partly = _exits(out)
    assert (guard.status, guard.filled_qty) == (OrderStatus.FILLED, rest)
    assert partly.status == OrderStatus.CANCELED
    (position,) = out.engine.cache.positions_closed()
    assert out.engine.cache.positions_open() == []
    assert position.peak_qty == QTY


@TWO_BARS
def test_a_stop_filled_in_part_ends_flat(run, side, stop, target, touch, back):  # noqa: F811
    model = make_fill_model(seed=42)

    volume = [LIQUID, LIQUID, THIN]
    out = run(240, [back], _bracket(side, stop, target), model, volume=volume)

    guard, unused = _exits(out)
    assert len([e for e in guard.events if isinstance(e, OrderFilled)]) > 1
    assert (guard.status, guard.filled_qty) == (OrderStatus.FILLED, QTY)
    assert (unused.status, unused.filled_qty) == (OrderStatus.CANCELED, 0)
    assert out.engine.cache.positions_open() == []


@TWO_BARS
def test_upstream_drops_the_stop_when_both_exits_fill_in_part(run, side, stop, target, touch, back):  # noqa: F811
    """A nautilus 1.231 defect, pinned so that its fix is noticed (see
    ``docs/agent/nautilus.md``): the engine resizes the target to what the stop still has to
    fill without adding what the target already filled, and the stop is cancelled with it."""
    model = make_fill_model(seed=42)

    volume = [LIQUID, LIQUID, THIN, THIN]
    out = run(240, [touch, back], _bracket(side, stop, target), model, volume=volume)

    guard, _target = _exits(out)
    assert guard.status == OrderStatus.CANCELED
    (held,) = out.engine.cache.positions_open()
    assert 0 < held.quantity < QTY
