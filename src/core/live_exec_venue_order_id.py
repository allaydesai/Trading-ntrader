"""Keep a fill that IBKR names otherwise than its order (nautilus 1.231).

A narrow patch of the live execution engine, in the ``live_exec_order_reuse`` shape,
applied where the node builder creates the node, and a smaller one of the IB execution
client, applied by its factory.

Since 1.231 the adapter names an order by IBKR's permanent id (``PERM-<permId>``),
and by the session's own number only while IBKR has not assigned one. An order
accepted in that gap keeps the number: a later ``openOrder`` renames it only when it
carries a price, so never for a market order. The fill then arrives under the
permanent id, and 1.231's engine drops a fill whose id is not its order's. The
strategy would not know about shares it holds, and could buy them again. An order
that a session on 1.221 left in the cache is named by number too.

It happens the other way round too: the order is accepted under its permanent id, and
an execution comes without one.

So a fill is booked under the id its order has when the engine comes to it. Renaming the
order instead, as the adapter does for a priced one, is not possible: a market order
ignores the id of an ``OrderUpdated``.

**In the engine, not the adapter**, because order events are queued. An acceptance
and the fill behind it can arrive in one read of the socket, and the order has no id
until the engine has worked through the first.

A number stands for one permanent id: the first fill settles which, and carries it in
its ``info``, so that it is saved with the order and holds after a restart too. A fill
under any other id is still refused.

**The first fill has to be this order's too.** The adapter finds an order by its
reference before its id, so a reused reference brings in the execution of another
broker order, which stock 1.231 drops. Each execution names its order by client id and
number, but the adapter does not pass them on. The client patch puts the number in the
fill's ``info``, with the client when that is not this session. Then:

- The order's own number, from this client: booked. A fill can come without one: the engine
  infers it from a report, and a spread's own is made later from executions already judged.
  The id it came with is then held against the number this session placed the order under.
- A permanent id an earlier fill settled: booked, whatever the number.
- Another number, or another permanent id when the order's number is not known (a spread
  from an earlier run): another order's. Refused, and the position it leaves at the broker
  is the runtime reconciler's.
- Anything else (no number, another client's equal number, or the order's number under a
  second permanent id) proves nothing. It is refused, **and the session stops**, before
  any reconciliation acts (:func:`raise_on_unplaced_fill`, after each broker reading, when
  serving begins and on every tick): if the fill was the order's after all, the reconciler
  would give its shares to a synthetic owner and the strategy would never know.

IBKR sends ``0`` when it knows no number. The adapter also writes the number in the order's
reference when it places it (``O-1:7``), so that one is used instead, and only for this
client: TWS can copy an order with its reference, and reports the copy as client ``0``. The
adapter is given it too: with no permanent id either, it would name the order ``0``.

**An execution is judged on arrival**, in the client, before the adapter does anything. So a
refusal made here is known before the next broker reading is acted on, with no event still
queued. The engine judges again a fill that is named otherwise than its order by then: an
acknowledgement ahead of it in the queue may have brought a permanent id, and a fill it
inferred itself was never judged. Two cases can only be judged on arrival:

- *The order has no id yet.* The adapter would accept it under the execution's permanent
  id, and the order's own fills would be dropped from then on. Its number is the one this
  session placed it under, noted in ``place_order``. An order placed by an earlier run has
  none, so a fill proves nothing until IBKR reports the order.
- *A spread.* The adapter books each leg by itself, without an order for the engine to
  compare it with.

The engine may not have booked an earlier fill yet, so the permanent id it settled is
remembered there too.

**No fill is dropped in silence.** After the engine has handled one, its trade has to be on
the order, or on the position when the order was closed already. If it is not, for whatever
reason (more shares than the order had is another), it is refused as above, and the session
stops unless the fill was proved to be another order's.

**Nothing is corrected while a fill is in doubt.** The session stops on its next tick, and
Nautilus corrects by itself meanwhile. So the engine is kept from two things:

- *Ending that order, or filling it from a report.* Its sweep rejects an order that stays in
  flight, or cancels it, after about as long as a tick takes to come. A report is matched by
  the reference, as the fill was. IBKR's own cancel is still taken.
- *Aligning a position.* Its startup pass reads the broker, takes the orders, and gives the
  shares none of them explains to a synthetic owner. The pass raises instead, before the
  first order, out of ``node:connect``.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_venue_order_id.py``) fails by name when the
fill is booked without the patch.
"""

import copy
from collections.abc import Awaitable, Callable
from enum import Enum, auto
from typing import Any, ClassVar

import structlog
from nautilus_trader.adapters.interactive_brokers.client.common import get_venue_order_id
from nautilus_trader.model.events import OrderCanceled, OrderExpired, OrderFilled, OrderRejected
from nautilus_trader.model.identifiers import ClientOrderId, VenueOrderId
from nautilus_trader.model.orders import Order

from src.core.exit_outcome import LiveCheckOutcome

__all__ = [
    "CORRECTION_ATTRIBUTES",
    "EXECUTION_ATTRIBUTE",
    "FILL_ATTRIBUTE",
    "FILL_REFUSED_EVENT",
    "ORDER_NUMBER_KEY",
    "PERMANENT_ID_KEY",
    "PLACED_ATTRIBUTE",
    "PLACE_ATTRIBUTE",
    "PROCESS_ATTRIBUTE",
    "UNPLACED_ATTRIBUTE",
    "UnplacedFillError",
    "checked_read",
    "install_execution_order_number",
    "install_fill_order_id",
    "raise_on_unplaced_fill",
    "serve_checked",
]

logger = structlog.get_logger(__name__)

#: The engine method this module wraps: every order event passes it, one at a time.
PROCESS_ATTRIBUTE = "_handle_event_with_tracking"

#: The engine methods that act on a broker reading: every position correction, Nautilus's own
#: and ours, and the startup pass, which takes the orders first.
CORRECTION_ATTRIBUTES = ("_reconcile_position_report", "_reconcile_execution_mass_status")

#: The events that fill an order or end it.
_OUTCOMES = (OrderFilled, OrderRejected, OrderCanceled, OrderExpired)

#: Where a renamed fill keeps the id it came with, in its ``info``.
PERMANENT_ID_KEY = "permanent_order_id"

#: Where a fill carries IBKR's number for its order, in its ``info``.
ORDER_NUMBER_KEY = "order_number"

#: The client methods the second patch wraps: the first takes an execution, and calls
#: the second with what becomes the fill.
EXECUTION_ATTRIBUTE = "_on_exec_details"
FILL_ATTRIBUTE = "generate_order_filled"

#: The shared client's method that gives an order its number and sends it.
PLACE_ATTRIBUTE = "place_order"

#: Where the engine and the client keep the orders whose fill was refused without proof.
UNPLACED_ATTRIBUTE = "_ntrader_unplaced_fills"

#: Where the client keeps the number of each order this session placed, by client order id.
PLACED_ATTRIBUTE = "_ntrader_placed_numbers"

#: Logged when a fill is refused, with the order and whether the session stops for it. A
#: diagnostic, outside ``EMITTED_ORDER_EVENTS``: the order's own state does not change.
FILL_REFUSED_EVENT = "order.fill_refused"

_PERMANENT_PREFIX = "PERM-"


class UnplacedFillError(RuntimeError):
    """A fill came in that may or may not be our order's, so it was not booked."""

    exit_outcome: ClassVar[LiveCheckOutcome] = LiveCheckOutcome.ERROR
    operator_safe_message: ClassVar[bool] = True


class _Owner(Enum):
    """Whose a fill is, for an order the adapter found by its reference."""

    THIS_ORDER = auto()
    ANOTHER_ORDER = auto()
    UNKNOWN = auto()


def install_fill_order_id(engine: Any, cache: Any) -> None:
    """Book a fill under the id its order has by now, whichever it came with.

    And correct nothing while a fill is in doubt: see the module docstring.

    Args:
        engine: The node's ``LiveExecutionEngine``, before the node starts.
        cache: The node's cache, which holds the order being filled.

    Raises:
        AttributeError: If the engine lacks one of the methods — the upstream shape this
            targets has moved. Loud at build time on purpose.
    """
    stock = getattr(engine, PROCESS_ATTRIBUTE)
    corrections = {name: getattr(engine, name) for name in CORRECTION_ATTRIBUTES}
    unplaced: list[str] = []

    def handle_event(event: Any) -> None:
        if isinstance(event, _OUTCOMES) and event.reconciliation:
            if event.client_order_id.value in _in_doubt(engine):
                return  # read from a report that names the order no better, or from silence
        if isinstance(event, OrderFilled):
            order = cache.order(event.client_order_id)
            owner = _Owner.THIS_ORDER
            if order is not None and _is_named_otherwise(order, event):
                owner = _owner_by_now(order, event, _placed_number(engine, order))
                if owner is _Owner.THIS_ORDER:
                    event = _under(event, order.venue_order_id)
            stock(event)
            if order is not None and not _is_booked(cache, order, event):
                lost = _Owner.UNKNOWN if owner is _Owner.THIS_ORDER else owner
                _note_refusal(unplaced, order, event.trade_id.value, lost)
            return
        stock(event)

    def checked(correct: Callable[[Any], bool]) -> Callable[[Any], bool]:
        def correct_unless_in_doubt(report: Any) -> bool:
            raise_on_unplaced_fill(engine)
            return correct(report)

        return correct_unless_in_doubt

    setattr(engine, PROCESS_ATTRIBUTE, handle_event)
    for name, correct in corrections.items():
        setattr(engine, name, checked(correct))
    setattr(engine, UNPLACED_ATTRIBUTE, unplaced)


def _in_doubt(engine: Any) -> list[str]:
    """The orders whose fill was refused without proof, by the engine or a client of it."""
    holders = (engine, *getattr(engine, "_clients", {}).values())
    return [order for each in holders for order in getattr(each, UNPLACED_ATTRIBUTE, ())]


def _placed_number(engine: Any, order: Order) -> str | None:
    """The number this session placed ``order`` under, or ``None`` if it did not."""
    clients = getattr(engine, "_clients", {}).values()
    placed = (getattr(each, PLACED_ATTRIBUTE, {}) for each in clients)
    return next((n[key] for n in placed if (key := order.client_order_id.value) in n), None)


def raise_on_unplaced_fill(engine: Any) -> None:
    """Stop a session in which a fill was refused that may have been its own.

    Args:
        engine: The node's execution engine, with its clients. One without the patch has
            nothing to report.

    Raises:
        UnplacedFillError: Names the first such order.
    """
    unplaced = _in_doubt(engine)
    if unplaced:
        raise UnplacedFillError(
            f"IBKR reported a fill for order {unplaced[0]} that could not be matched to it "
            "for certain, so it was not booked. The session stopped rather than trade on a "
            "position that may be wrong. Compare that order and the position with TWS "
            "before restarting."
        )


def checked_read(read_state: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """``read_state``, raising instead of answering when a fill is in doubt by then.

    A reconciliation acts on the answer at once, and a fill can be refused during the wait.
    """

    async def read(node: Any, *, log: Any) -> Any:
        state = await read_state(node, log=log)
        raise_on_unplaced_fill(node.kernel.exec_engine)
        return state

    return read


async def serve_checked(node: Any, serve: Callable[[], Awaitable[None]]) -> None:
    """``serve``, unless a fill was refused while the strategies started.

    Its first tick, which checks too, is a whole interval away.
    """
    raise_on_unplaced_fill(node.kernel.exec_engine)
    await serve()


def install_execution_order_number(client: Any) -> None:
    """Put the order number of each execution in its fill's ``info``.

    And judge the execution first: see the module docstring.

    Args:
        client: The IB execution client, immediately after the factory built it and
            before it connects, which is when it subscribes its handler.

    Raises:
        AttributeError: If the client or the shared one behind it lacks a method — the
            upstream shape this targets has moved. Loud at build time on purpose.
    """
    take_execution = getattr(client, EXECUTION_ATTRIBUTE)
    generate_fill = getattr(client, FILL_ATTRIBUTE)
    placed = _note_placed_numbers(client._client)
    numbers: dict[str, str] = {}
    settled: dict[str, set[str]] = {}
    unplaced: list[str] = []

    def on_exec_details(*, order_ref: str, execution: Any, **kwargs: Any) -> None:
        number = _order_number(execution, order_ref, client._client._client_id)
        if execution.orderId == 0 and number.isdigit():
            execution = copy.copy(execution)  # the shared client keeps the original
            execution.orderId = int(number)
        order = client._cache.order(ClientOrderId(order_ref)) if order_ref else None
        if order is not None:
            filled = get_venue_order_id(execution.orderId, execution.permId).value
            known = settled.setdefault(order_ref, set()) | _permanent_ids(order)
            owner = _owner(filled, number, _own_number(order) or placed.get(order_ref), known)
            if owner is not _Owner.THIS_ORDER:
                _note_refusal(unplaced, order, execution.execId, owner)
                return
            if execution.permId:
                settled[order_ref].add(filled)
        numbers[execution.execId] = number
        try:
            take_execution(order_ref=order_ref, execution=execution, **kwargs)
        finally:
            numbers.pop(execution.execId, None)

    def generate_order_filled(*, trade_id: Any, info: Any = None, **kwargs: Any) -> None:
        number = numbers.get(trade_id.value)
        if number is not None:
            info = {**(info or {}), ORDER_NUMBER_KEY: number}
        generate_fill(trade_id=trade_id, info=info, **kwargs)

    setattr(client, EXECUTION_ATTRIBUTE, on_exec_details)
    setattr(client, FILL_ATTRIBUTE, generate_order_filled)
    setattr(client, UNPLACED_ATTRIBUTE, unplaced)
    setattr(client, PLACED_ATTRIBUTE, placed)


def _note_placed_numbers(ib_client: Any) -> dict[str, str]:
    """The number of every order this session places, by client order id, as it is placed."""
    place = getattr(ib_client, PLACE_ATTRIBUTE)
    placed: dict[str, str] = {}

    def place_order(order: Any) -> None:
        placed.setdefault(order.orderRef, str(order.orderId))  # before the number is added to it
        place(order)

    setattr(ib_client, PLACE_ATTRIBUTE, place_order)
    return placed


def _order_number(execution: Any, order_ref: str, client_id: int) -> str:
    """The execution's order number, with the client when that is not this session."""
    if execution.clientId != client_id:
        return f"{execution.clientId}:{execution.orderId}"
    name, _, written = execution.orderRef.rpartition(":")
    if execution.orderId == 0 and name == order_ref and written.isdigit():
        return written
    return str(execution.orderId)


def _is_named_otherwise(order: Order, fill: OrderFilled) -> bool:
    """Whether the engine would drop ``fill`` for the id it came with."""
    held, filled = order.venue_order_id, fill.venue_order_id
    return held is not None and filled is not None and held != filled


def _owner_by_now(order: Order, fill: OrderFilled, placed: str | None) -> _Owner:
    """Whose ``fill`` is, by the id ``order`` has now that the engine has come to it.

    The number in the fill was the order's own when it arrived, or the client would have
    refused it. A fill without one was inferred from a report, or is a spread's own: it has
    only the id it came with, to compare with the number the order was ``placed`` under.
    """
    filled = fill.venue_order_id.value
    number = (fill.info or {}).get(ORDER_NUMBER_KEY)
    own = _own_number(order) or number or placed
    if number is None:
        number = filled if filled.isdigit() else own or ""
    return _owner(filled, number, own, _permanent_ids(order))


def _is_booked(cache: Any, order: Order, fill: OrderFilled) -> bool:
    """Whether the engine took ``fill``: for an order already closed, to the position alone.

    The engine names that position in the fill. It is not always linked to the order.
    """
    if fill.trade_id in order.trade_ids:
        return True
    position = cache.position(fill.position_id) if fill.position_id is not None else None
    return position is not None and fill.trade_id in position.trade_ids


def _own_number(order: Order) -> str | None:
    """The number ``order`` is still named by, if it is."""
    held = order.venue_order_id
    return held.value if held is not None and held.value.isdigit() else None


def _permanent_ids(order: Order) -> set[str]:
    """The permanent ids known to be ``order``'s: its own, or an earlier fill's."""
    known = {
        event.info[PERMANENT_ID_KEY]
        for event in order.events
        if isinstance(event, OrderFilled) and PERMANENT_ID_KEY in (event.info or {})
    }
    held = order.venue_order_id
    if held is not None and held.value.startswith(_PERMANENT_PREFIX):
        known.add(held.value)
    return known


def _owner(filled: str, number: str, own: str | None, known: set[str]) -> _Owner:
    """Whose a fill is, by the permanent id settled before, then by its order number.

    Args:
        filled: The id the fill came with.
        number: Its order number, as :func:`_order_number` gives it.
        own: The order's own number, or ``None`` when this session does not know it.
        known: The permanent ids that are the order's.
    """
    if filled in known:
        return _Owner.THIS_ORDER
    if own is None:
        other = bool(known) and filled.startswith(_PERMANENT_PREFIX)
        return _Owner.ANOTHER_ORDER if other else _Owner.UNKNOWN
    if number.rpartition(":")[2] not in (own, "0"):
        return _Owner.ANOTHER_ORDER
    settled = known and filled.startswith(_PERMANENT_PREFIX)  # under another permanent id
    return _Owner.THIS_ORDER if number == own and not settled else _Owner.UNKNOWN


def _note_refusal(unplaced: list[str], order: Order, trade_id: str, owner: _Owner) -> None:
    """Log a fill that will not be booked, and keep one that has to stop the session."""
    stops = owner is _Owner.UNKNOWN
    if stops:
        unplaced.append(order.client_order_id.value)
    logger.error(
        FILL_REFUSED_EVENT,
        client_order_id=order.client_order_id.value,
        trade_id=trade_id,
        stops_session=stops,
    )


def _under(fill: OrderFilled, venue_order_id: VenueOrderId) -> OrderFilled:
    """The same fill, named by ``venue_order_id``, a permanent id of its own kept in ``info``."""
    values = OrderFilled.to_dict(fill)
    values["info"] = {**(fill.info or {})}
    if fill.venue_order_id.value.startswith(_PERMANENT_PREFIX):
        values["info"][PERMANENT_ID_KEY] = fill.venue_order_id.value
    values["venue_order_id"] = venue_order_id.value
    return OrderFilled.from_dict(values)
