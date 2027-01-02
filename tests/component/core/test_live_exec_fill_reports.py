"""The IB adapter's startup fill reports are switched off (nautilus 1.221 upgrade).

1.221 implements ``generate_fill_reports``, and the request behind it replays the
day's executions through the adapter's **live** fill handler too. Up to 1.221 the
engine let such a replay move a real position; 1.231 refuses it.

Three groups, the ``test_live_exec_position_reports`` shape: the *canary* pins the
half that is left against the real adapter client, and fails by name when an
upgrade fixes it, beside the half that is fixed; the *proofs* drive the patch; the
*wiring* pins that the node builder's factory installs it.
"""

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest
from ibapi.commission_report import CommissionReport
from ibapi.contract import Contract
from ibapi.execution import Execution
from ibapi.order import Order as IBOrder
from nautilus_trader.adapters.interactive_brokers.client import InteractiveBrokersClient
from nautilus_trader.adapters.interactive_brokers.execution import (
    InteractiveBrokersExecutionClient as IBExecClient,
)
from nautilus_trader.adapters.interactive_brokers.factories import (
    InteractiveBrokersLiveExecClientFactory as StockFactory,
)
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import (
    ClientOrderId,
    PositionId,
    TradeId,
    TraderId,
    VenueOrderId,
)
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from src.core import live_node_builder
from src.core.live_exec_fill_reports import (
    REPORTS_ATTRIBUTE,
    install_fill_report_suppression,
    install_order_fill_price,
)
from tests.component.core.test_live_broker_state_adapter import NVDA_CON_ID, _contract
from tests.component.core.test_live_exec_unresolved_holdings import _session as _adapter_session
from tests.component.core.test_live_startup_reconcile_engine import (
    ACCOUNT,
    NVDA,
    STRATEGY,
    TRADER,
    _Harness,
)

pytestmark = pytest.mark.component

RAW_ACCOUNT = "DU0000000"
DELETABLE = "src/core/live_exec_fill_reports.py and its call site may be deletable"


def _replay_one_execution(client: InteractiveBrokersClient, req_id: int) -> None:
    """IB's answer to ``reqExecutions``: an execution, then its commission."""
    execution = Execution()
    execution.execId, execution.acctNumber = "T-1", RAW_ACCOUNT
    execution.orderRef = "O-1:7"
    commission = CommissionReport()
    commission.execId = "T-1"

    async def _answer() -> None:
        await client.process_exec_details(req_id=req_id, contract=Contract(), execution=execution)
        await client.process_commission_report(commission_report=commission)

    client._loop.run_until_complete(_answer())


class TestTheUpstreamDefect:
    def test_a_requested_execution_also_reaches_the_live_fill_handler(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)  # the client's request registry makes a Future on it
        clock = LiveClock()
        client = InteractiveBrokersClient(
            loop=loop,
            msgbus=MessageBus(trader_id=TraderId("PAPER-a1b2c3d4"), clock=clock),
            cache=Cache(),
            clock=clock,
        )
        handled: list[dict] = []
        try:
            client.subscribe_event(
                f"execDetails-{RAW_ACCOUNT}", lambda **kwargs: handled.append(kwargs)
            )
            client._requests.add(
                req_id=5, name=f"Executions-{RAW_ACCOUNT}", handle=print, cancel=print
            )

            _replay_one_execution(client, req_id=5)
        finally:
            loop.close()
            asyncio.set_event_loop(None)

        assert [h["order_ref"] for h in handled] == ["O-1"], (
            f"a requested execution no longer reaches the live handler: {DELETABLE}"
        )

    def test_a_replayed_trade_from_an_earlier_cycle_is_refused(self):
        """Buy, sell, buy: the position holds only its third trade. Up to 1.221 the
        repeated second one was applied to it, and a held +22 read flat."""
        harness = _Harness()
        try:
            fills = [
                _trade(harness, n, side)
                for n, side in enumerate((OrderSide.BUY, OrderSide.SELL, OrderSide.BUY))
            ]
            assert harness.net(NVDA) == Decimal(22)

            harness.engine._handle_event(fills[1])

            assert harness.net(NVDA) == Decimal(22)
        finally:
            harness.close()


def _trade(harness: _Harness, number: int, side: OrderSide):
    position_id = PositionId(f"{NVDA.id}-{STRATEGY}")
    order = TestExecStubs.market_order(
        instrument=NVDA,
        order_side=side,
        quantity=Quantity.from_int(22),
        trader_id=TRADER,
        strategy_id=STRATEGY,
        client_order_id=ClientOrderId(f"O-{number}"),
    )
    harness.cache.add_order(order, position_id)
    harness.engine._handle_event(TestEventStubs.order_submitted(order, account_id=ACCOUNT))
    harness.engine._handle_event(TestEventStubs.order_accepted(order, account_id=ACCOUNT))
    fill = TestEventStubs.order_filled(
        order,
        NVDA,
        account_id=ACCOUNT,
        trade_id=TradeId(f"T-{number}"),
        position_id=position_id,
        last_px=Price.from_str("100.00"),
    )
    harness.engine._handle_event(fill)
    return fill


class TestTheSuppression:
    def test_no_execution_is_requested_and_no_report_returned(self):
        """Through the framework's own startup call, ``generate_mass_status``."""
        harness = _Harness()
        requested: list = []

        async def _stock(command):
            requested.append(command)
            return ["a report"]

        harness.client.generate_fill_reports = _stock
        try:
            install_fill_report_suppression(harness.client)

            status = harness.loop.run_until_complete(harness.client.generate_mass_status())
        finally:
            harness.close()

        assert requested == []
        assert status.fill_reports == {}

    def test_a_client_without_the_method_is_loud_at_build_time(self):
        with pytest.raises(AttributeError):
            install_fill_report_suppression(SimpleNamespace())

    def test_the_patched_name_is_the_adapters_own(self):
        assert REPORTS_ATTRIBUTE in vars(IBExecClient)


class TestAFillMadeWhileTheSessionWasDown:
    """With no fill reports the engine infers the fill from the order's report. 1.231
    reports the real filled quantity there (1.220 always said zero) but no price."""

    @staticmethod
    def _session(*, priced: bool, held: int = 1) -> SimpleNamespace:
        """A working BUY of 3, ``held`` of them filled at 150 before the session stopped."""
        session = _adapter_session((RAW_ACCOUNT, "NVDA", NVDA_CON_ID, 2, 149.0))
        order = TestExecStubs.limit_order(
            instrument=NVDA,
            order_side=OrderSide.BUY,
            price=Price.from_str("150.00"),
            quantity=Quantity.from_int(3),
            trader_id=TRADER,
            strategy_id=STRATEGY,
            client_order_id=ClientOrderId("O-1"),
        )
        account, permanent = session.client.account_id, VenueOrderId("PERM-123")
        session.cache.add_order(order)
        order.apply(TestEventStubs.order_submitted(order, account_id=account))
        order.apply(
            TestEventStubs.order_accepted(order, account_id=account, venue_order_id=permanent)
        )
        if held:
            fill = TestEventStubs.order_filled(
                order,
                NVDA,
                account_id=account,
                venue_order_id=permanent,
                position_id=PositionId(f"{NVDA.id}-{STRATEGY}"),
                last_qty=Quantity.from_int(held),
                last_px=Price.from_str("150.00"),
            )
            order.apply(fill)
            session.cache.add_position(Position(NVDA, fill), OmsType.NETTING)
        session.cache.update_order(order)

        ib_order = IBOrder()
        ib_order.orderRef, ib_order.orderId, ib_order.permId = "O-1", 7, 123
        ib_order.action, ib_order.orderType, ib_order.tif = "BUY", "LMT", "DAY"
        ib_order.totalQuantity, ib_order.lmtPrice = Decimal(3), 150.0
        ib_order.contract = _contract("NVDA", NVDA_CON_ID)
        ib_order.order_state = SimpleNamespace(status="Submitted")

        async def _open_orders(account_id: str) -> list:
            # IBKR sends the status, with its average price, behind each open order.
            session.client._on_order_status(
                order_ref="O-1",
                order_status="Submitted",
                avg_fill_price=149.0,
                filled=Decimal(2),
                remaining=Decimal(1),
                venue_order_id=permanent,
            )
            return [ib_order]

        session.client._client.get_open_orders = _open_orders
        if priced:
            install_order_fill_price(session.client)
        session.order = order
        return session

    async def test_unpatched_the_engine_makes_the_price_up(self):
        """The canary: when this price is right unaided, the price patch can go."""
        session = self._session(priced=False)

        await session.engine.reconcile_execution_state()

        assert session.order.filled_qty == Quantity.from_int(2)
        assert session.order.last_event.last_px == Price.from_str("-150.00")

    @pytest.mark.parametrize(("held", "price"), [(1, "148.00"), (0, "149.00")])
    async def test_it_is_booked_at_what_ibkr_paid(self, held, price):
        session = self._session(priced=True, held=held)

        assert await session.engine.reconcile_execution_state() is True

        assert session.order.filled_qty == Quantity.from_int(2)
        assert session.order.last_event.last_px == Price.from_str(price)
        assert session.order.avg_px == pytest.approx(149.0)

    async def test_without_a_price_the_start_is_refused(self):
        session = self._session(priced=True)
        status = session.client._on_order_status
        session.client._on_order_status = lambda **kwargs: status(**{**kwargs, "avg_fill_price": 0})

        assert await session.engine.reconcile_execution_state() is False

        assert session.order.filled_qty == Quantity.from_int(1)

    async def test_an_order_with_nothing_new_needs_no_price(self):
        session = self._session(priced=True, held=2)
        status = session.client._on_order_status
        session.client._on_order_status = lambda **kwargs: status(**{**kwargs, "avg_fill_price": 0})

        assert await session.engine.reconcile_execution_state() is True

    def test_a_client_without_the_methods_is_loud_at_build_time(self):
        with pytest.raises(AttributeError):
            install_order_fill_price(SimpleNamespace())

    def test_the_exec_factory_installs_it(self, monkeypatch):
        exec_client = SimpleNamespace(_client=SimpleNamespace())
        installed: list = []
        monkeypatch.setattr(StockFactory, "create", staticmethod(lambda **kwargs: exec_client))
        for name in [n for n in vars(live_node_builder) if n.startswith("install_")]:
            monkeypatch.setattr(live_node_builder, name, lambda *args: None)
        monkeypatch.setattr(live_node_builder, "install_order_fill_price", installed.append)

        live_node_builder.InteractiveBrokersLiveExecClientFactory.create(
            cache=SimpleNamespace(set_specific_venue=lambda venue: None)
        )

        assert installed == [exec_client]


class TestWiring:
    def test_the_exec_factory_installs_it(self, monkeypatch):
        exec_client = SimpleNamespace(_client=SimpleNamespace())
        installed: list = []
        monkeypatch.setattr(StockFactory, "create", staticmethod(lambda **kwargs: exec_client))
        for name in (
            "install_position_report_suppression",
            "install_unresolved_holding_tolerance",
            "install_bar_resubscribe_watch",
            "install_contract_lookup_deadline",
            "install_fixed_client_id",
            "install_parent_order_id",
            "install_execution_order_number",
            "install_order_fill_price",
        ):
            monkeypatch.setattr(live_node_builder, name, lambda *args: None)
        monkeypatch.setattr(live_node_builder, "install_fill_report_suppression", installed.append)

        built = live_node_builder.InteractiveBrokersLiveExecClientFactory.create(
            cache=SimpleNamespace(set_specific_venue=lambda venue: None)
        )

        assert built is exec_client
        assert installed == [exec_client]
