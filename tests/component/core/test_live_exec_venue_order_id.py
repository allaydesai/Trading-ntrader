"""A fill is kept when IBKR's permanent order id arrives after the order (nautilus 1.231).

The adapter's own ``openOrder`` and ``execDetails`` handlers, driven for real and
unmodified, feeding a real ``LiveExecutionEngine`` through its event queue (Story
4.2's harness). Only the socket and the instrument provider are stood in for.
"""

import asyncio
from contextlib import nullcontext
from decimal import Decimal
from types import MethodType, SimpleNamespace

import msgspec
import pytest
from ibapi.execution import Execution
from ibapi.order import Order as IBOrder
from nautilus_trader.adapters.interactive_brokers.client import InteractiveBrokersClient
from nautilus_trader.adapters.interactive_brokers.client.common import get_venue_order_id
from nautilus_trader.adapters.interactive_brokers.execution import (
    InteractiveBrokersExecutionClient as IBExecClient,
)
from nautilus_trader.adapters.interactive_brokers.factories import (
    InteractiveBrokersLiveExecClientFactory as StockFactory,
)
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import OrderStatusReport
from nautilus_trader.model.enums import OrderSide, OrderStatus
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientOrderId, VenueOrderId, new_generic_spread_id
from nautilus_trader.model.instruments import OptionSpread
from nautilus_trader.model.objects import Quantity
from nautilus_trader.serialization.serializer import MsgSpecSerializer
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.execution import TestExecStubs
from structlog.testing import capture_logs

from src.core import live_node_builder
from src.core.live_exec_venue_order_id import (
    CORRECTION_ATTRIBUTES,
    FILL_REFUSED_EVENT,
    PROCESS_ATTRIBUTE,
    UnplacedFillError,
    install_execution_order_number,
    install_fill_order_id,
    raise_on_unplaced_fill,
    serve_checked,
)
from tests.component.core.test_live_startup_reconcile_engine import (
    AAPL,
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
    "_handle_spread_execution",
    "_flush_pending_combo_fills",
    "_generate_combo_fill",
    "_calculate_combo_quantity",
    "_generate_leg_fill",
    "_get_leg_instrument_id_and_ratio",
    "_on_order_status",
    "_update_order_avg_price",
)

#: Long NVDA, short AAPL: one order, two legs, each with its own execution.
SPREAD_ID = new_generic_spread_id([(NVDA.id, 1), (AAPL.id, -1)])
NVDA_CON_ID, AAPL_CON_ID = 1, 2


def _ib_client() -> SimpleNamespace:
    """The shared client as far as placing an order goes: its own method, on a spy socket."""
    client = SimpleNamespace(
        _client_id=CLIENT_ID,
        _order_id_to_order_ref={},
        _eclient=SimpleNamespace(placeOrder=lambda *args: None),
    )
    client.place_order = MethodType(InteractiveBrokersClient.place_order, client)
    return client


def _spread() -> OptionSpread:
    fields = {**OptionSpread.to_dict(TestInstrumentProvider.option_spread())}
    fields |= {"id": SPREAD_ID.value, "raw_symbol": SPREAD_ID.symbol.value}
    return OptionSpread.from_dict(fields)


class _Session:
    """One submitted 22-share market BUY and the adapter handlers that answer it."""

    def __init__(self, *, patched: bool, placed: bool = True, spread: bool = False) -> None:
        self.harness = _Harness()
        client = self.harness.client
        for name in _ADAPTER_METHODS:
            setattr(client, name, MethodType(getattr(IBExecClient, name), client))
        client._order_avg_prices, client._known_positions = {}, {}
        client._spread_fill_tracking, client._order_fill_progress = {}, {}
        client._pending_combo_fills, client._pending_combo_fill_avgs = {}, {}
        client._order_filled_qty = {}
        client._client = _ib_client()
        instrument = _spread() if spread else NVDA
        self.harness.cache.add_instrument(instrument)
        client.instrument_provider = SimpleNamespace(
            find=lambda instrument_id: instrument,
            get_price_magnifier=lambda instrument_id: 1,
            contract_id_to_instrument_id={NVDA_CON_ID: NVDA.id, AAPL_CON_ID: AAPL.id},
        )
        if patched:
            install_fill_order_id(self.harness.engine, self.harness.cache)
            install_execution_order_number(client)
        self.harness.loop.run_until_complete(asyncio.sleep(0))  # start the engine's queues
        self.order = TestExecStubs.market_order(
            instrument=instrument,
            order_side=OrderSide.BUY,
            quantity=Quantity.from_int(22),
            trader_id=TRADER,
            strategy_id=STRATEGY,
            client_order_id=ClientOrderId("O-1"),
        )
        self.harness.cache.add_order(self.order, None)
        if placed:
            self._place()
        self.harness.engine._handle_event(
            TestEventStubs.order_submitted(self.order, account_id=ACCOUNT)
        )

    def _place(self) -> None:
        """Hand the order to the client, as the adapter's ``_submit_order`` does."""
        ib_order = IBOrder()
        ib_order.orderRef, ib_order.orderId, ib_order.account = "O-1", ORDER_ID, "DU0000000"
        ib_order.contract = None
        self.harness.client._client.place_order(ib_order)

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
        *,
        reference: str = "O-1",
        side: str = "BOT",
        con_id: int = NVDA_CON_ID,
        drain: bool = True,
    ) -> None:
        execution = Execution()
        execution.orderRef = reference
        execution.clientId = client_id
        execution.execId, execution.orderId, execution.permId = exec_id, order_id, perm_id
        execution.side, execution.shares, execution.price = side, Decimal(shares), 100.0
        execution.time = "20261231 10:00:00 America/New_York"
        self.harness.client._on_exec_details(
            order_ref="O-1",
            execution=execution,
            commission_report=SimpleNamespace(commissionAndFees=1.0, currency="USD"),
            contract=SimpleNamespace(conId=con_id),
        )
        if drain:
            self._drain()

    def spread_execution(self, exec_id: str, **origin) -> None:
        """Both legs of 22 spreads, then the order status that prices them."""
        self.execution(f"{exec_id}.1", 22, **origin)
        self.execution(f"{exec_id}.2", 22, side="SLD", con_id=AAPL_CON_ID, **origin)

    def order_status(self, filled: int) -> None:
        self.harness.client._on_order_status(
            order_ref="O-1",
            order_status="Submitted",
            avg_fill_price=1.5,
            filled=Decimal(filled),
            remaining=Decimal(22 - filled),
        )
        self._drain()


#: Where an execution under our reference may come from, and whether the session stops.
NOT_PROVED_OURS = pytest.mark.parametrize(
    ("origin", "stops"),
    [
        ({"order_id": 999}, False),
        ({"order_id": -999}, False),
        ({"client_id": 11, "order_id": 999}, False),
        ({"order_id": 0, "reference": "O-1:999"}, False),
        ({"client_id": 11}, True),
        ({"client_id": 0, "order_id": 0}, True),
        ({"client_id": 0, "order_id": 0, "reference": "O-1:7"}, True),
        ({"client_id": 0, "order_id": 0, "reference": "O-1:999"}, True),
        ({"order_id": 0}, True),
        ({"order_id": 0, "reference": "O-2:7"}, True),
    ],
    ids=[
        "number",
        "bound",
        "client and number",
        "number in the reference",
        "client only",
        "no number",
        "our number, but no client of ours",
        "another number, and no client of ours",
        "ours, no number",
        "another reference's number",
    ],
)


@pytest.fixture
def session():
    made: list[_Session] = []

    def _make(*, patched: bool = True, **kwargs) -> _Session:
        made.append(_Session(patched=patched, **kwargs))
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
    @NOT_PROVED_OURS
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

    @NOT_PROVED_OURS
    def test_nor_is_it_before_ibkr_has_answered_the_order(self, session, origin, stops):
        """The order has no id yet, and the adapter would accept it under the other
        order's permanent one: our own fill would then be dropped."""
        live = session()

        live.execution("E-1", 22, perm_id=PERM_ID + 1, **origin)
        assert live.order.status_string() == "SUBMITTED"
        assert live.order.venue_order_id is None
        assert live.harness.open_positions() == {}
        if stops:
            with pytest.raises(UnplacedFillError, match="O-1"):
                raise_on_unplaced_fill(live.harness.engine)
        else:
            raise_on_unplaced_fill(live.harness.engine)

        live.execution("E-2", 22)
        assert live.order.status_string() == "FILLED"
        assert live.order.venue_order_id == PERMANENT
        assert live.harness.open_positions() == {str(STRATEGY): Decimal(22)}

    def test_an_order_this_session_did_not_place_proves_nothing_before_it_has_an_id(self, session):
        """Cached by a run that died before IBKR answered: its number died with it."""
        live = session(placed=False)

        live.execution("E-1", 22)

        assert live.order.status_string() == "SUBMITTED"
        with pytest.raises(UnplacedFillError, match="O-1"):
            raise_on_unplaced_fill(live.harness.engine)

    @pytest.mark.parametrize("opened", [True, False], ids=["accepted", "no id yet"])
    def test_our_number_in_the_reference_stands_in_for_a_missing_one(self, session, opened):
        """The adapter writes it there when it places the order (``O-1:7``)."""
        live = session()
        if opened:
            live.open_order(perm_id=0)

        live.execution("E-1", 22, order_id=0, reference=f"O-1:{ORDER_ID}")

        assert live.order.status_string() == "FILLED"
        raise_on_unplaced_fill(live.harness.engine)

    @pytest.mark.parametrize("opened", [True, False], ids=["accepted", "no id yet"])
    def test_it_also_names_a_fill_that_has_no_id_at_all(self, session, opened):
        """Under ``0`` the adapter would name the order, or the fill, after no order."""
        live = session()
        if opened:
            live.open_order(perm_id=0)

        live.execution("E-1", 10, perm_id=0, order_id=0, reference=f"O-1:{ORDER_ID}")
        assert live.order.venue_order_id == VenueOrderId(str(ORDER_ID))
        assert live.order.filled_qty == Quantity.from_int(10)

        live.execution("E-2", 12)
        assert live.order.status_string() == "FILLED"
        raise_on_unplaced_fill(live.harness.engine)

    def test_an_earlier_fill_still_queued_settles_the_permanent_id_too(self, session):
        """Two executions in one read of the socket: the engine has booked neither yet."""
        live = session()

        live.execution("E-1", 10, drain=False)
        live.execution("E-2", 12, order_id=0)

        assert live.order.status_string() == "FILLED"
        raise_on_unplaced_fill(live.harness.engine)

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

    @pytest.mark.parametrize(
        ("ack", "named", "booked"),
        [
            (0, "7", True),
            (0, "999", False),
            (PERM_ID, "7", True),
            (PERM_ID, "999", False),
            (PERM_ID, "PERM-999", False),
        ],
    )
    def test_an_inferred_fill_goes_by_the_id_it_came_with(self, session, ack, named, booked):
        live = session()
        live.open_order(perm_id=ack)

        live.harness.engine._handle_event_with_tracking(
            TestEventStubs.order_filled(
                live.order, NVDA, account_id=ACCOUNT, venue_order_id=VenueOrderId(named)
            )
        )

        assert live.order.status_string() == ("FILLED" if booked else "ACCEPTED")

    @pytest.mark.parametrize(("named", "stops"), [("7", True), ("PERM-999", False)])
    def test_an_inferred_fill_on_an_order_whose_number_is_unknown(self, session, named, stops):
        """Another permanent id is another order. A number could be anyone's."""
        live = session(placed=False)
        live.open_order(perm_id=PERM_ID)

        live.harness.engine._handle_event_with_tracking(
            TestEventStubs.order_filled(
                live.order, NVDA, account_id=ACCOUNT, venue_order_id=VenueOrderId(named)
            )
        )

        assert live.order.status_string() == "ACCEPTED"
        with pytest.raises(UnplacedFillError) if stops else nullcontext():
            raise_on_unplaced_fill(live.harness.engine)

    def test_a_fill_under_someone_elses_permanent_id_stays_refused(self, session):
        """Only the temporary id gives way; two permanent ids are two orders."""
        live = session()

        live.open_order(perm_id=PERM_ID)
        live.execution("E-1", 22, perm_id=PERM_ID + 1)

        assert live.order.status_string() == "ACCEPTED"
        assert not [event for event in live.order.events if isinstance(event, OrderFilled)]


class TestASpreadOrder:
    """Its executions take another path: each leg is booked by itself, with no order behind
    it, and the spread's own fill only once an order status has priced it."""

    LEGS = {NVDA.id: Decimal(22), AAPL.id: Decimal(-22)}

    def _legs(self, live: _Session) -> dict:
        positions = live.harness.cache.positions_open()
        return {
            p.instrument_id: p.signed_decimal_qty()
            for p in positions
            if p.instrument_id in self.LEGS
        }

    def test_stock_books_another_orders_legs(self, session):
        """The canary: stock has no check at all here."""
        stock = session(patched=False, spread=True)
        stock.open_order(perm_id=0)

        stock.spread_execution("E-1", perm_id=PERM_ID + 1, order_id=999)

        assert self._legs(stock) == self.LEGS

    @pytest.mark.parametrize("perm_id", [None, 0, PERM_ID], ids=["no id", "number", "permanent"])
    def test_another_orders_execution_is_refused_whole(self, session, perm_id):
        live = session(spread=True)
        if perm_id is not None:
            live.open_order(perm_id=perm_id)

        live.spread_execution("E-1", perm_id=PERM_ID + 1, order_id=999)
        live.order_status(filled=22)

        assert self._legs(live) == {}
        assert live.order.filled_qty == Quantity.from_int(0)
        raise_on_unplaced_fill(live.harness.engine)

    @pytest.mark.parametrize("perm_id", [None, 0, PERM_ID], ids=["no id", "number", "permanent"])
    def test_its_own_is_booked_leg_by_leg_and_then_whole(self, session, perm_id):
        live = session(spread=True)
        if perm_id is not None:
            live.open_order(perm_id=perm_id)

        live.spread_execution("E-1")
        live.order_status(filled=22)

        assert self._legs(live) == self.LEGS
        assert live.order.status_string() == "FILLED"
        raise_on_unplaced_fill(live.harness.engine)

    def test_one_that_proves_nothing_stops_the_session(self, session):
        live = session(spread=True)
        live.open_order(perm_id=0)

        live.spread_execution("E-1", perm_id=PERM_ID + 1, client_id=11)

        assert self._legs(live) == {}
        with pytest.raises(UnplacedFillError, match="O-1"):
            raise_on_unplaced_fill(live.harness.engine)

    @pytest.mark.parametrize(("perm_id", "stops"), [(PERM_ID + 1, False), (0, True)])
    def test_one_from_an_earlier_run_is_told_apart_by_its_permanent_id(
        self, session, perm_id, stops
    ):
        """Its number is not known here, but two permanent ids are two orders."""
        live = session(placed=False, spread=True)
        live.open_order(perm_id=PERM_ID)

        live.spread_execution("E-1", perm_id=perm_id, order_id=999)

        assert self._legs(live) == {}
        if stops:
            with pytest.raises(UnplacedFillError, match="O-1"):
                raise_on_unplaced_fill(live.harness.engine)
        else:
            raise_on_unplaced_fill(live.harness.engine)

    def test_its_first_leg_settles_the_permanent_id(self, session):
        """The spread's own fill, which would say so, waits for an order status."""
        live = session(spread=True)
        live.open_order(perm_id=0)

        live.execution("E-1.1", 22)
        live.execution("E-1.2", 22, perm_id=PERM_ID + 1, side="SLD", con_id=AAPL_CON_ID)

        assert self._legs(live) == {NVDA.id: Decimal(22)}
        with pytest.raises(UnplacedFillError, match="O-1"):
            raise_on_unplaced_fill(live.harness.engine)


class TestNothingIsCorrectedWhileAFillIsInDoubt:
    """The session stops on its next tick. Until then Nautilus also corrects by itself: it
    ends an order that stays in flight, and its startup pass gives unexplained shares to a
    synthetic owner. Both would be saved, and the next run would find nothing wrong."""

    def test_a_refusal_is_known_before_the_engine_reaches_the_event(self, session):
        """A broker read can return, and its correction follow, with the fill still queued."""
        live = session()
        live.open_order(perm_id=0)

        live.execution("E-1", 22, client_id=11, drain=False)

        with pytest.raises(UnplacedFillError, match="O-1"):
            raise_on_unplaced_fill(live.harness.engine)

    @pytest.mark.parametrize("pending", [False, True], ids=["SUBMITTED", "PENDING_CANCEL"])
    @pytest.mark.parametrize("doubt", [True, False])
    def test_an_order_in_flight_is_not_ended(self, session, pending, doubt):
        """Nautilus's sweep, past its last query: about as long as a tick takes to come."""
        live = session()
        if pending:
            live.open_order(perm_id=0)
            live.harness.engine._handle_event(TestEventStubs.order_pending_cancel(live.order))
        if doubt:
            live.execution("E-1", 22, client_id=11)
        before = live.order.status_string()

        live.harness.engine._resolve_inflight_order(live.order)

        ended = "CANCELED" if pending else "REJECTED"
        assert live.order.status_string() == (before if doubt else ended)

    def test_ibkrs_own_cancel_is_still_taken(self, session):
        live = session()
        live.open_order(perm_id=0)
        live.execution("E-1", 22, client_id=11)

        live.harness.client._on_order_status(order_ref="O-1", order_status="Cancelled")
        live._drain()

        assert live.order.status_string() == "CANCELED"

    @pytest.mark.parametrize("doubt", [True, False])
    def test_the_startup_pass_gives_its_shares_to_no_one(self, session, doubt):
        """Nautilus reads the broker, then corrects, all inside ``node:connect``."""
        live = session(placed=False)
        client = live.harness.client
        client.broker = {NVDA.id: (22, 100.0)}
        read = client.generate_order_status_reports

        async def _read(command):
            if doubt:
                live.execution("E-1", 22, drain=False)
            return await read(command)

        client.generate_order_status_reports = _read

        if doubt:
            with pytest.raises(UnplacedFillError, match="O-1"):
                live.harness.native()
            assert live.harness.open_positions() == {}
        else:
            live.harness.native()
            assert list(live.harness.open_positions().values()) == [Decimal(22)]

    @pytest.mark.parametrize("positions", [True, False])
    def test_nor_does_it_take_an_order_report_first(self, session, positions):
        """It goes through the orders before the positions, and infers fills from them."""
        live = session(placed=False)
        client = live.harness.client
        client.broker = {NVDA.id: (22, 100.0)} if positions else {}
        client.open_order_reports = [self._report(live, filled=10)]
        read = client.generate_order_status_reports

        async def _read(command):
            live.execution("E-1", 22, drain=False)
            return await read(command)

        client.generate_order_status_reports = _read

        with pytest.raises(UnplacedFillError, match="O-1"):
            live.harness.native()

        assert live.order.status_string() == "SUBMITTED"
        assert live.harness.open_positions() == {}

    @pytest.mark.parametrize("doubt", [True, False])
    def test_a_report_on_that_order_infers_no_fill(self, session, doubt):
        """The sweep asks for one. It is found by the reference too, so it proves no more."""
        live = session()
        live.open_order(perm_id=0)
        if doubt:
            live.execution("E-1", 10, client_id=11)

        live.harness.engine.reconcile_execution_report(self._report(live, filled=10))

        assert live.order.filled_qty == Quantity.from_int(0 if doubt else 10)

    @staticmethod
    def _report(live: _Session, *, filled: int) -> OrderStatusReport:
        order = live.order
        return OrderStatusReport(
            account_id=ACCOUNT,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            venue_order_id=order.venue_order_id or PERMANENT,
            order_side=order.side,
            order_type=order.order_type,
            time_in_force=order.time_in_force,
            order_status=OrderStatus.PARTIALLY_FILLED,
            quantity=order.quantity,
            filled_qty=Quantity.from_int(filled),
            avg_px=Decimal(100),
            report_id=UUID4(),
            ts_accepted=0,
            ts_last=0,
            ts_init=0,
        )


class TestAFillWithoutAPermanentId:
    """Our number from our client, after a fill that had one: the same order. Under the
    number alone the engine would drop it, without a word."""

    @pytest.mark.parametrize("drain", [True, False], ids=["booked", "still queued"])
    @pytest.mark.parametrize("perm_id", [None, 0, PERM_ID], ids=["no id", "number", "permanent"])
    def test_it_is_booked_under_the_one_already_settled(self, session, perm_id, drain):
        live = session()
        if perm_id is not None:
            live.open_order(perm_id=perm_id)

        live.execution("E-1", 10, drain=drain)
        live.execution("E-2", 12, perm_id=0)

        assert live.order.status_string() == "FILLED"
        raise_on_unplaced_fill(live.harness.engine)

    def test_so_is_a_spreads(self, session):
        live = session(spread=True)

        live.execution("E-1.1", 22, drain=False)
        live.execution("E-1.2", 22, perm_id=0, side="SLD", con_id=AAPL_CON_ID)
        live.order_status(filled=22)

        assert live.order.status_string() == "FILLED"
        assert live.order.venue_order_id == PERMANENT

    @pytest.mark.parametrize(
        ("origin", "stops"), [({"order_id": 999}, False), ({"client_id": 11}, True)]
    )
    def test_another_orders_is_not(self, session, origin, stops):
        live = session()
        live.open_order(perm_id=PERM_ID)

        live.execution("E-1", 22, perm_id=0, **origin)

        assert live.order.status_string() == "ACCEPTED"
        if stops:
            with pytest.raises(UnplacedFillError, match="O-1"):
                raise_on_unplaced_fill(live.harness.engine)
        else:
            raise_on_unplaced_fill(live.harness.engine)


class TestEveryOrderOfArrival:
    """IBKR's acknowledgement and two fills of ours, each with the permanent id or without,
    the acknowledgement anywhere among them, with the engine keeping up or not."""

    @pytest.mark.parametrize("drain", [True, False], ids=["drained", "queued"])
    @pytest.mark.parametrize("fills", [(0, 0), (0, PERM_ID), (PERM_ID, 0), (PERM_ID, PERM_ID)])
    @pytest.mark.parametrize("ack", [0, PERM_ID])
    @pytest.mark.parametrize("ack_at", [0, 1, 2, None], ids=["first", "between", "last", "never"])
    def test_our_fills_are_all_booked(self, session, ack_at, ack, fills, drain):
        live = session()

        for step, (shares, perm_id) in enumerate(zip((10, 12), fills, strict=True)):
            if step == ack_at:
                live.open_order(perm_id=ack, drain=drain)
            live.execution(f"E-{step}", shares, perm_id=perm_id, drain=drain)
        if ack_at == 2:
            live.open_order(perm_id=ack, drain=drain)
        live._drain()

        assert live.order.status_string() == "FILLED"
        assert live.harness.open_positions() == {str(STRATEGY): Decimal(22)}
        raise_on_unplaced_fill(live.harness.engine)

    @pytest.mark.parametrize("drain", [True, False], ids=["drained", "queued"])
    @pytest.mark.parametrize("other", [0, PERM_ID + 1])
    @pytest.mark.parametrize("ack", [0, PERM_ID])
    def test_another_orders_fill_never_is(self, session, ack, other, drain):
        live = session()

        live.open_order(perm_id=ack, drain=drain)
        live.execution("E-1", 22, perm_id=other, order_id=999, drain=drain)
        live.execution("E-2", 10, perm_id=0, drain=drain)
        live.execution("E-3", 22, perm_id=other, order_id=999, drain=drain)
        live._drain()

        assert live.order.filled_qty == Quantity.from_int(10)
        raise_on_unplaced_fill(live.harness.engine)

    @pytest.mark.parametrize("ack", [0, PERM_ID])
    @pytest.mark.parametrize("perm_id", [0, PERM_ID])
    def test_an_order_from_an_earlier_run_books_it_or_stops(self, session, ack, perm_id):
        """Only its id is known here. Under a permanent one, a bare number proves nothing."""
        live = session(placed=False)
        live.open_order(perm_id=ack)

        live.execution("E-1", 22, perm_id=perm_id)

        if ack and not perm_id:
            assert live.order.status_string() == "ACCEPTED"
            with pytest.raises(UnplacedFillError, match="O-1"):
                raise_on_unplaced_fill(live.harness.engine)
        else:
            assert live.order.status_string() == "FILLED"
            raise_on_unplaced_fill(live.harness.engine)

    def test_a_spread_behind_a_queued_acknowledgement(self, session):
        live = session(spread=True)

        live.open_order(perm_id=PERM_ID, drain=False)
        live.execution("E-1.1", 22, perm_id=0, drain=False)
        live.execution("E-1.2", 22, perm_id=0, side="SLD", con_id=AAPL_CON_ID, drain=False)
        live.order_status(filled=22)

        assert live.order.status_string() == "FILLED"
        raise_on_unplaced_fill(live.harness.engine)


class TestNoFillIsDroppedInSilence:
    """Whatever the engine's reason, a fill it does not book stops the session."""

    @pytest.mark.parametrize("drain", [True, False], ids=["drained", "queued"])
    def test_our_number_under_a_second_permanent_id(self, session, drain):
        live = session()
        live.open_order(perm_id=PERM_ID, drain=drain)

        live.execution("E-1", 22, perm_id=PERM_ID + 1)

        assert live.order.status_string() == "ACCEPTED"
        with pytest.raises(UnplacedFillError, match="O-1"):
            raise_on_unplaced_fill(live.harness.engine)

    def test_more_shares_than_the_order_had(self, session):
        live = session()
        live.execution("E-1", 22)

        with capture_logs() as logs:
            live.execution("E-2", 5)

        assert live.order.filled_qty == Quantity.from_int(22)
        assert [(r["event"], r["trade_id"], r["stops_session"]) for r in logs] == [
            (FILL_REFUSED_EVENT, "E-2", True)
        ]
        with pytest.raises(UnplacedFillError, match="O-1"):
            raise_on_unplaced_fill(live.harness.engine)

    @pytest.mark.parametrize("held", [0, 10], ids=["flat", "with a position"])
    def test_one_booked_to_the_position_alone_is_no_loss(self, session, held):
        """Nautilus's sweep gave up on the order, and it had filled after all: the engine
        leaves the order rejected, and still gives the strategy its shares."""
        live = session()
        if held:
            live.harness.seed(NVDA, held)
        live.harness.engine._resolve_inflight_order(live.order)
        assert live.order.status_string() == "REJECTED"

        live.execution("E-1", 22)

        assert live.harness.open_positions() == {str(STRATEGY): Decimal(held + 22)}
        raise_on_unplaced_fill(live.harness.engine)

    def test_the_same_fill_twice_is_no_loss(self, session):
        live = session()

        live.execution("E-1", 10)
        live.execution("E-1", 10)

        assert live.order.filled_qty == Quantity.from_int(10)
        raise_on_unplaced_fill(live.harness.engine)


class TestTheRecord:
    @pytest.mark.parametrize("opened", [True, False], ids=["in the engine", "on arrival"])
    @pytest.mark.parametrize(
        ("origin", "stops"), [({"order_id": 999}, False), ({"client_id": 11}, True)]
    )
    def test_a_refusal_is_recorded_once_and_says_whether_it_stops(
        self, session, origin, stops, opened
    ):
        live = session()
        if opened:
            live.open_order(perm_id=0)

        with capture_logs() as logs:
            live.execution("E-1", 22, perm_id=PERM_ID + 1, **origin)

        assert logs == [
            {
                "event": "order.fill_refused",
                "log_level": "error",
                "client_order_id": "O-1",
                "trade_id": "E-1",
                "stops_session": stops,
            }
        ]
        assert FILL_REFUSED_EVENT == "order.fill_refused"

    def test_a_booked_fill_is_not(self, session):
        live = session()

        with capture_logs() as logs:
            live.execution("E-1", 22)

        assert logs == []


class TestServing:
    def test_it_does_not_begin_while_a_fill_is_in_doubt(self, session):
        live = session()
        served: list[str] = []

        async def _serve() -> None:
            served.append("served")

        run = live.harness.loop.run_until_complete
        run(serve_checked(live.harness.node, _serve))
        assert served == ["served"]

        live.execution("E-1", 22, client_id=11)
        with pytest.raises(UnplacedFillError, match="O-1"):
            run(serve_checked(live.harness.node, _serve))
        assert served == ["served"]


class TestInstall:
    def test_the_two_id_shapes_are_the_adapters_own(self):
        assert get_venue_order_id(ORDER_ID, 0) == VenueOrderId(str(ORDER_ID))
        assert get_venue_order_id(ORDER_ID, PERM_ID) == PERMANENT

    def test_an_engine_without_the_method_is_loud_at_build_time(self):
        with pytest.raises(AttributeError, match=PROCESS_ATTRIBUTE):
            install_fill_order_id(SimpleNamespace(), None)
        for missing in CORRECTION_ATTRIBUTES:
            methods = dict.fromkeys({PROCESS_ATTRIBUTE, *CORRECTION_ATTRIBUTES} - {missing})
            with pytest.raises(AttributeError, match=missing):
                install_fill_order_id(SimpleNamespace(**methods), None)

    @pytest.mark.parametrize("missing", ["_on_exec_details", "generate_order_filled"])
    def test_a_client_without_the_handler_is_loud_at_build_time(self, missing):
        client = SimpleNamespace(
            _client=_ib_client(), _on_exec_details=None, generate_order_filled=None
        )
        delattr(client, missing)

        with pytest.raises(AttributeError, match=missing):
            install_execution_order_number(client)

    def test_a_shared_client_without_place_order_is_too(self):
        client = SimpleNamespace(
            _client=SimpleNamespace(), _on_exec_details=None, generate_order_filled=None
        )

        with pytest.raises(AttributeError, match="place_order"):
            install_execution_order_number(client)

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
