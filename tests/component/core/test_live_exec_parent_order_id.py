"""A moved stop still names its entry after a restart (nautilus 1.231).

The real IB execution client sends the change; only ``place_order``, the last step
before the socket, is recorded.
"""

from types import SimpleNamespace

import pytest
from ibapi.order import Order as IBOrder
from ibapi.order_state import OrderState
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import ModifyOrder
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import VenueOrderId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from src.core import live_node_builder
from src.core.live_exec_parent_order_id import OPEN_ORDER_ATTRIBUTE, install_parent_order_id
from tests.component.core.test_live_bracket_submission import NVDA, STRATEGY, TRADER
from tests.component.core.test_live_broker_state_adapter import (
    ACCOUNT,
    NVDA_CON_ID,
    _contract,
    _stack,
)

pytestmark = pytest.mark.component

ENTRY_NUMBER, STOP_NUMBER, TARGET_NUMBER = 101, 102, 103


class _Restarted:
    """A session that finds a filled entry in its cache and two working exits at IBKR."""

    def __init__(self, *, patched: bool, by_number: bool = False) -> None:
        self.exec = _stack().exec_client
        self.ib, self.cache = self.exec._client, self.exec._cache
        self.exec.instrument_provider.contract_details[NVDA.id] = SimpleNamespace(
            priceMagnifier=1, contract=_contract("NVDA", NVDA_CON_ID)
        )
        self.sent: list = []
        self.ib.place_order = self.sent.append
        if patched:
            install_parent_order_id(self.ib, self.cache)
        bracket = OrderFactory(trader_id=TRADER, strategy_id=STRATEGY, clock=TestClock()).bracket(
            instrument_id=NVDA.id,
            order_side=OrderSide.BUY,
            quantity=Quantity.from_int(10),
            sl_trigger_price=Price.from_str("90.00"),
            tp_price=Price.from_str("120.00"),
            tp_post_only=False,
        )
        self.entry, self.stop, self.target = bracket.orders
        for number, order in enumerate(bracket.orders, start=ENTRY_NUMBER):
            held = str(number) if by_number else f"PERM-{number + 9000}"
            self._accept(order, VenueOrderId(held))
        self.entry.apply(
            TestEventStubs.order_filled(
                self.entry, NVDA, venue_order_id=self.entry.venue_order_id, last_px=Price(100, 2)
            )
        )
        self.cache.update_order(self.entry)

    def _accept(self, order, venue_order_id: VenueOrderId) -> None:
        self.cache.add_order(order)
        order.apply(TestEventStubs.order_submitted(order))
        order.apply(TestEventStubs.order_accepted(order, venue_order_id=venue_order_id))
        self.cache.update_order(order)

    async def reports(
        self, order, number: int, *, parent: int = ENTRY_NUMBER, client_id: int | None = None
    ) -> None:
        """IBKR's ``openOrder``, as the adapter's reader dispatches it."""
        row = IBOrder()
        row.orderId, row.permId, row.parentId = number, number + 9000, parent
        row.clientId = self.ib._client_id if client_id is None else client_id
        row.account, row.orderRef = ACCOUNT, f"{order.client_order_id.value}:1"
        await self.ib.process_open_order(
            order_id=number,
            contract=_contract("NVDA", NVDA_CON_ID),
            order=row,
            order_state=OrderState(),
        )

    async def move_stop(self) -> IBOrder:
        await self.exec._modify_order(
            ModifyOrder(
                trader_id=TRADER,
                strategy_id=STRATEGY,
                instrument_id=NVDA.id,
                client_order_id=self.stop.client_order_id,
                venue_order_id=self.stop.venue_order_id,
                quantity=None,
                price=None,
                trigger_price=Price.from_str("95.00"),
                command_id=UUID4(),
                ts_init=0,
            )
        )
        return self.sent[-1]


class TestTheUpstreamDefect:
    async def test_the_stock_adapter_sends_the_moved_stop_without_its_entry(self):
        """The canary: when the number is sent, the module can go."""
        session = _Restarted(patched=False)
        await session.reports(session.stop, STOP_NUMBER)

        sent = await session.move_stop()

        assert (sent.orderId, sent.auxPrice, sent.parentId) == (STOP_NUMBER, 95.0, 0)


class TestThePatch:
    async def test_the_moved_stop_names_its_entry(self):
        session = _Restarted(patched=True)
        await session.reports(session.stop, STOP_NUMBER)
        await session.reports(session.target, TARGET_NUMBER)

        sent = await session.move_stop()

        assert (sent.orderId, sent.auxPrice) == (STOP_NUMBER, 95.0)
        assert sent.parentId == ENTRY_NUMBER

    async def test_the_other_exit_is_enough_to_learn_it(self):
        session = _Restarted(patched=True)
        await session.reports(session.stop, STOP_NUMBER, parent=0)
        await session.reports(session.target, TARGET_NUMBER)

        assert (await session.move_stop()).parentId == ENTRY_NUMBER

    @pytest.mark.parametrize("by_number", [False, True], ids=["permanent id", "number"])
    async def test_another_order_with_the_exits_reference_teaches_nothing(self, by_number):
        """A reused reference finds the exit in the cache; the order's own id says it is not."""
        session = _Restarted(patched=True, by_number=by_number)
        await session.reports(session.target, 555, parent=554)
        assert VenueOrderId("554") not in session.ib._order_id_to_order_ref

        await session.reports(session.stop, STOP_NUMBER)
        assert (await session.move_stop()).parentId == ENTRY_NUMBER

    async def test_a_number_counts_only_with_the_client_that_gave_it(self):
        session = _Restarted(patched=True, by_number=True)

        await session.reports(session.stop, STOP_NUMBER, parent=554, client_id=99)

        assert VenueOrderId("554") not in session.ib._order_id_to_order_ref

    async def test_an_order_without_a_parent_or_unknown_here_notes_nothing(self):
        session = _Restarted(patched=True)
        stranger = SimpleNamespace(client_order_id=SimpleNamespace(value="O-OTHER"))
        await session.reports(session.entry, 50, parent=49)
        await session.reports(stranger, 60, parent=59)

        known = {key.value for key in session.ib._order_id_to_order_ref}
        assert known == {"50", "PERM-9050", "60", "PERM-9060"}

    def test_a_client_without_the_method_is_loud_at_build_time(self):
        with pytest.raises(AttributeError, match=OPEN_ORDER_ATTRIBUTE):
            install_parent_order_id(SimpleNamespace(), None)

    def test_the_exec_factory_installs_it_with_the_nodes_cache(self, monkeypatch):
        exec_client = SimpleNamespace(_client=SimpleNamespace())
        stock = live_node_builder._StockIBExecClientFactory
        monkeypatch.setattr(stock, "create", staticmethod(lambda **kwargs: exec_client))
        installed: list = []
        for name in vars(live_node_builder):
            if name.startswith("install_"):
                monkeypatch.setattr(live_node_builder, name, lambda *args: None)
        monkeypatch.setattr(
            live_node_builder, "install_parent_order_id", lambda *args: installed.append(args)
        )
        cache = SimpleNamespace(set_specific_venue=lambda venue: None)

        live_node_builder.InteractiveBrokersLiveExecClientFactory.create(cache=cache)

        assert installed == [(exec_client._client, cache)]
