"""A fill is kept when IBKR's permanent order id arrives after the order (nautilus 1.231).

The adapter's own ``openOrder`` and ``execDetails`` handlers, driven for real and
unmodified, feeding a real ``LiveExecutionEngine`` through its event queue (Story
4.2's harness). Only the socket and the instrument provider are stood in for.
"""

import asyncio
from decimal import Decimal
from types import MethodType, SimpleNamespace

import msgspec
import pytest
from ibapi.execution import Execution
from ibapi.order import Order as IBOrder
from nautilus_trader.adapters.interactive_brokers.client.common import get_venue_order_id
from nautilus_trader.adapters.interactive_brokers.execution import (
    InteractiveBrokersExecutionClient as IBExecClient,
)
from nautilus_trader.adapters.interactive_brokers.factories import (
    InteractiveBrokersLiveExecClientFactory as StockFactory,
)
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientOrderId, VenueOrderId
from nautilus_trader.model.objects import Quantity
from nautilus_trader.serialization.serializer import MsgSpecSerializer
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from src.core import live_node_builder
from src.core.live_exec_venue_order_id import (
    PROCESS_ATTRIBUTE,
    UnplacedFillError,
    install_execution_order_number,
    install_fill_order_id,
    raise_on_unplaced_fill,
)
from tests.component.core.test_live_startup_reconcile_engine import (
    ACCOUNT,
    NVDA,
    STRATEGY,
    TRADER,
    _Harness,
)

pytestmark = pytest.mark.component

ORDER_ID, PERM_ID = 7, 1710981627
CLIENT_ID = 10
PERMANENT = VenueOrderId(f"PERM-{PERM_ID}")

_ADAPTER_METHODS = (
    "_on_open_order",
    "_on_exec_details",
    "_handle_order_event",
    "_parse_ib_order_pricing_fields",
    "_find_order_for_execution",
    "_update_position_tracking_from_execution",
)


class _Session:
    """One submitted 22-share market BUY and the adapter handlers that answer it."""

    def __init__(self, *, patched: bool) -> None:
        self.harness = _Harness()
        client = self.harness.client
        for name in _ADAPTER_METHODS:
            setattr(client, name, MethodType(getattr(IBExecClient, name), client))
        client._order_avg_prices, client._known_positions = {}, {}
        client._client = SimpleNamespace(_client_id=CLIENT_ID)
        client.instrument_provider = SimpleNamespace(
            find=lambda instrument_id: NVDA, get_price_magnifier=lambda instrument_id: 1
        )
        if patched:
            install_fill_order_id(self.harness.engine, self.harness.cache)
            install_execution_order_number(client)
        self.harness.loop.run_until_complete(asyncio.sleep(0))  # start the engine's queues
        self.order = TestExecStubs.market_order(
            instrument=NVDA,
            order_side=OrderSide.BUY,
            quantity=Quantity.from_int(22),
            trader_id=TRADER,
            strategy_id=STRATEGY,
            client_order_id=ClientOrderId("O-1"),
        )
        self.harness.cache.add_order(self.order, None)
        self.harness.engine._handle_event(
            TestEventStubs.order_submitted(self.order, account_id=ACCOUNT)
        )

    def restore(self, events: list) -> None:
        """Bring the cached order to where ``events`` left it, without the patch's help."""
        for event in events[len(self.order.events) :]:
            self.order.apply(event)
        self.harness.cache.update_order(self.order)

    def _drain(self) -> None:
        self.harness.loop.run_until_complete(asyncio.sleep(0.01))

    def open_order(self, perm_id: int, *, drain: bool = True) -> None:
        ib_order = IBOrder()
        ib_order.orderRef, ib_order.orderId, ib_order.permId = "O-1", ORDER_ID, perm_id
        ib_order.totalQuantity = Decimal(22)
        state = SimpleNamespace(status="PreSubmitted")
        self.harness.client._on_open_order("O-1", ib_order, state)
        if drain:
            self._drain()

    def execution(
        self,
        exec_id: str,
        shares: int,
        perm_id: int = PERM_ID,
        order_id: int = ORDER_ID,
        client_id: int = CLIENT_ID,
    ) -> None:
        execution = Execution()
        execution.clientId = client_id
        execution.execId, execution.orderId, execution.permId = exec_id, order_id, perm_id
        execution.side, execution.shares, execution.price = "BOT", Decimal(shares), 100.0
        execution.time = "20261231 10:00:00 America/New_York"
        self.harness.client._on_exec_details(
            order_ref="O-1",
            execution=execution,
            commission_report=SimpleNamespace(commissionAndFees=1.0, currency="USD"),
            contract=SimpleNamespace(conId=1),
        )
        self._drain()


@pytest.fixture
def session():
    made: list[_Session] = []

    def _make(*, patched: bool = True) -> _Session:
        made.append(_Session(patched=patched))
        return made[-1]

    yield _make
    for each in made:
        each.harness.close()


class TestTheUpstreamDefect:
    def test_a_fill_under_the_permanent_id_is_dropped(self, session):
        """The canary: when it books the fill unaided, the module can go."""
        stock = session(patched=False)

        stock.open_order(perm_id=0)
        stock.execution("E-1", 22)

        assert stock.order.venue_order_id == VenueOrderId(str(ORDER_ID))
        assert stock.order.status_string() == "ACCEPTED"
        assert stock.harness.open_positions() == {}


class TestThePatch:
    def test_the_fill_is_booked(self, session):
        live = session()

        live.open_order(perm_id=0)
        live.execution("E-1", 22)

        assert live.order.status_string() == "FILLED"
        assert live.harness.open_positions() == {str(STRATEGY): Decimal(22)}

    def test_a_fill_right_behind_the_acceptance_is_booked(self, session):
        """Both callbacks in one read of the socket: the acceptance is still queued when
        the fill arrives, so the order has no id yet."""
        live = session()

        live.open_order(perm_id=0, drain=False)
        live.execution("E-1", 22)

        assert live.order.status_string() == "FILLED"
        assert live.harness.open_positions() == {str(STRATEGY): Decimal(22)}

    def test_the_fill_keeps_everything_but_the_id(self, session):
        live = session()
        live.open_order(perm_id=0)

        live.execution("E-1", 22)

        fill = live.order.last_event
        assert (fill.trade_id.value, fill.last_qty, fill.last_px) == (
            "E-1",
            Quantity.from_int(22),
            NVDA.make_price(100),
        )
        assert fill.venue_order_id == VenueOrderId(str(ORDER_ID))
        assert fill.commission.as_decimal() == Decimal(1)

    def test_every_partial_fill_is_booked(self, session):
        live = session()

        live.open_order(perm_id=0)
        live.execution("E-1", 10)
        live.open_order(perm_id=PERM_ID)
        live.execution("E-2", 12)

        assert live.order.status_string() == "FILLED"
        assert live.harness.open_positions() == {str(STRATEGY): Decimal(22)}

    @pytest.mark.parametrize("opened_first", [True, False], ids=["openOrder", "execDetails"])
    def test_an_order_with_the_permanent_id_all_along_keeps_it(self, session, opened_first):
        live = session()

        if opened_first:
            live.open_order(perm_id=PERM_ID)
        live.execution("E-1", 22)

        assert live.order.status_string() == "FILLED"
        assert live.order.venue_order_id == PERMANENT

    def test_a_temporary_id_stands_for_one_permanent_id_only(self, session):
        """The first fill settles which order the number meant; another is not ours."""
        live = session()

        live.open_order(perm_id=0)
        live.execution("E-1", 10)
        live.execution("E-2", 12, perm_id=PERM_ID + 1)

        assert live.order.status_string() == "PARTIALLY_FILLED"
        assert live.harness.open_positions() == {str(STRATEGY): Decimal(10)}
        with pytest.raises(UnplacedFillError):  # our number, so it may still be our fill
            raise_on_unplaced_fill(live.harness.engine)

    def test_it_still_does_after_a_restart_between_two_fills(self, session):
        """The order comes back from Redis as its events, encoded and decoded."""
        live = session()
        live.open_order(perm_id=0)
        live.execution("E-1", 10)
        serializer = MsgSpecSerializer(encoding=msgspec.msgpack, timestamps_as_str=True)
        events = [serializer.deserialize(serializer.serialize(e)) for e in live.order.events]

        restarted = session()
        restarted.restore(events)
        restarted.execution("E-2", 12, perm_id=PERM_ID + 1)
        assert restarted.order.filled_qty == Quantity.from_int(10)

        restarted.execution("E-3", 12)
        assert restarted.order.status_string() == "FILLED"

    @pytest.mark.parametrize("drain", [True, False], ids=["accepted", "still queued"])
    @pytest.mark.parametrize(
        ("origin", "stops"),
        [
            ({"order_id": 999}, False),
            ({"order_id": -999}, False),
            ({"client_id": 11, "order_id": 999}, False),
            ({"client_id": 11}, True),
            ({"client_id": 0, "order_id": 0}, True),
            ({"order_id": 0}, True),
        ],
        ids=["number", "bound", "client and number", "client only", "no number", "ours, no number"],
    )
    def test_a_first_fill_not_proved_ours_is_refused(self, session, origin, stops, drain):
        """The adapter finds an order by its reference first, so a reused reference brings
        in another order's execution. Only another number proves it is another order's:
        then the broker comparison covers it. Any other may be ours, and stops the session."""
        live = session()

        live.open_order(perm_id=0, drain=drain)
        live.execution("E-1", 22, perm_id=PERM_ID + 1, **origin)
        assert live.order.status_string() == "ACCEPTED"
        assert live.harness.open_positions() == {}
        if stops:
            with pytest.raises(UnplacedFillError, match="O-1"):
                raise_on_unplaced_fill(live.harness.engine)
        else:
            raise_on_unplaced_fill(live.harness.engine)

        live.execution("E-2", 22)
        assert live.order.status_string() == "FILLED"
        assert live.harness.open_positions() == {str(STRATEGY): Decimal(22)}

    def test_the_permanent_id_of_an_earlier_fill_is_proof_enough(self, session):
        live = session()

        live.open_order(perm_id=0)
        live.execution("E-1", 10)
        live.execution("E-2", 12, order_id=0)

        assert live.order.status_string() == "FILLED"
        raise_on_unplaced_fill(live.harness.engine)

    def test_a_fill_the_engine_inferred_names_no_number_and_is_booked(self, session):
        live = session()
        live.open_order(perm_id=0)

        live.harness.engine._handle_event_with_tracking(
            TestEventStubs.order_filled(
                live.order, NVDA, account_id=ACCOUNT, venue_order_id=PERMANENT
            )
        )

        assert live.order.status_string() == "FILLED"
        raise_on_unplaced_fill(live.harness.engine)

    def test_a_fill_under_someone_elses_permanent_id_stays_refused(self, session):
        """Only the temporary id gives way; two permanent ids are two orders."""
        live = session()

        live.open_order(perm_id=PERM_ID)
        live.execution("E-1", 22, perm_id=PERM_ID + 1)

        assert live.order.status_string() == "ACCEPTED"
        assert not [event for event in live.order.events if isinstance(event, OrderFilled)]


class TestInstall:
    def test_the_two_id_shapes_are_the_adapters_own(self):
        assert get_venue_order_id(ORDER_ID, 0) == VenueOrderId(str(ORDER_ID))
        assert get_venue_order_id(ORDER_ID, PERM_ID) == PERMANENT

    def test_an_engine_without_the_method_is_loud_at_build_time(self):
        with pytest.raises(AttributeError, match=PROCESS_ATTRIBUTE):
            install_fill_order_id(SimpleNamespace(), None)

    def test_a_client_without_the_handler_is_loud_at_build_time(self):
        with pytest.raises(AttributeError, match="_on_exec_details"):
            install_execution_order_number(SimpleNamespace())

    def test_the_exec_factory_installs_it(self, monkeypatch):
        exec_client = SimpleNamespace(_client=SimpleNamespace())
        installed: list = []
        monkeypatch.setattr(StockFactory, "create", staticmethod(lambda **kwargs: exec_client))
        for name in [n for n in vars(live_node_builder) if n.startswith("install_")]:
            monkeypatch.setattr(live_node_builder, name, lambda *args: None)
        monkeypatch.setattr(live_node_builder, "install_execution_order_number", installed.append)

        live_node_builder.InteractiveBrokersLiveExecClientFactory.create(
            cache=SimpleNamespace(set_specific_venue=lambda venue: None)
        )

        assert installed == [exec_client]
