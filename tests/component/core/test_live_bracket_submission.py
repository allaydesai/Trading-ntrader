"""What IBKR receives when a live strategy submits a bracket (nautilus 1.221).

The real IB execution client translates and sends the list; only ``place_order``, the
last step before the socket, is recorded.

1.220 also put the two exits in an explicit OCA group. IBKR then refused every change to
the stop ("OCA group revision is not allowed", nautilus #2978), so 1.221 stopped. The
``parentId`` link is what makes the exits cancel each other: IBKR puts the children of one
parent in an OCA group itself. That half happens at the broker, so it is not proven here.
"""

import asyncio
from types import SimpleNamespace

import pytest
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import SubmitOrderList
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import StrategyId, TraderId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from tests.component.core.test_live_broker_state_adapter import NVDA_CON_ID, _contract, _stack

pytestmark = pytest.mark.component

NVDA = TestInstrumentProvider.equity(symbol="NVDA", venue="NASDAQ")
TRADER, STRATEGY = TraderId("PAPER-a1b2c3d4"), StrategyId("SMACrossover-000")


async def _submitted_bracket() -> list:
    """The IB orders a long bracket becomes, in the order they are sent."""
    client = _stack().exec_client
    client.instrument_provider.contract_details[NVDA.id] = SimpleNamespace(
        priceMagnifier=1, contract=_contract("NVDA", NVDA_CON_ID)
    )
    sent: list = []
    client._client.place_order = sent.append
    client._client.next_order_id = iter(range(101, 200)).__next__
    bracket = OrderFactory(trader_id=TRADER, strategy_id=STRATEGY, clock=TestClock()).bracket(
        instrument_id=NVDA.id,
        order_side=OrderSide.BUY,
        quantity=Quantity.from_int(10),
        sl_trigger_price=Price.from_str("90.00"),
        tp_price=Price.from_str("120.00"),
        tp_post_only=False,  # the adapter refuses the factory's default, post-only
    )
    for order in bracket.orders:
        client._cache.add_order(order)
    await client._submit_order_list(
        SubmitOrderList(
            trader_id=TRADER,
            strategy_id=STRATEGY,
            order_list=bracket,
            command_id=UUID4(),
            ts_init=0,
        )
    )
    await asyncio.sleep(0)
    return sent


async def test_both_exits_hang_off_the_entry():
    """The link IBKR reads: both exits stay inactive until the entry fills, and a fill
    of one cancels the other. Without it a stop could outlive its position."""
    entry, *exits = await _submitted_bracket()

    assert (entry.action, entry.parentId) == ("BUY", 0)
    assert [(order.action, order.parentId) for order in exits] == [("SELL", entry.orderId)] * 2
    assert {order.orderType for order in exits} == {"STP", "LMT"}
    assert {int(order.totalQuantity) for order in (entry, *exits)} == {10}


async def test_only_the_last_order_transmits_so_the_entry_never_goes_alone():
    assert [order.transmit for order in await _submitted_bracket()] == [False, False, True]


async def test_no_explicit_oca_group_is_sent():
    """Fails if an upgrade brings the group back: check that a stop can still be modified."""
    assert [order.ocaGroup for order in await _submitted_bracket()] == ["", "", ""]
