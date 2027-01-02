"""Keep a fill whose order was accepted before IBKR gave it a permanent id (nautilus 1.231).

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

So such a fill is booked under the id its order already has. Renaming the order
instead, as the adapter does for a priced one, is not possible: a market order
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

- The order's own number, from this client: booked. So is a fill without any number,
  which only the engine makes, when it infers one from IBKR's report of the order.
- A permanent id an earlier fill settled: booked, whatever the number.
- Another number: another order's. Refused, and the position it leaves at the broker is
  the runtime reconciler's.
- Anything else (``0``, which IBKR sends when it knows no number, another client's equal
  number, or the order's number under a second permanent id) proves nothing. It is
  refused, **and the session stops** on the next tick, before the reconciler runs
  (:func:`raise_on_unplaced_fill`): if the fill was the order's after all, the reconciler
  would give its shares to a synthetic owner and the strategy would never know.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_venue_order_id.py``) fails by name when the
fill is booked without the patch.
"""

from enum import Enum, auto
from typing import Any, ClassVar

import structlog
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import VenueOrderId
from nautilus_trader.model.orders import Order

from src.core.exit_outcome import LiveCheckOutcome

__all__ = [
    "EXECUTION_ATTRIBUTE",
    "FILL_ATTRIBUTE",
    "FILL_REFUSED_EVENT",
    "ORDER_NUMBER_KEY",
    "PERMANENT_ID_KEY",
    "PROCESS_ATTRIBUTE",
    "UNPLACED_ATTRIBUTE",
    "UnplacedFillError",
    "install_execution_order_number",
    "install_fill_order_id",
    "raise_on_unplaced_fill",
]

logger = structlog.get_logger(__name__)

#: The engine method this module wraps: every order event passes it, one at a time.
PROCESS_ATTRIBUTE = "_handle_event_with_tracking"

#: Where a renamed fill keeps the id it came with, in its ``info``.
PERMANENT_ID_KEY = "permanent_order_id"

#: Where a fill carries IBKR's number for its order, in its ``info``.
ORDER_NUMBER_KEY = "order_number"

#: The client methods the second patch wraps: the first takes an execution, and calls
#: the second with what becomes the fill.
EXECUTION_ATTRIBUTE = "_on_exec_details"
FILL_ATTRIBUTE = "generate_order_filled"

#: Where the engine keeps the orders whose fill was refused without proof, for the tick.
UNPLACED_ATTRIBUTE = "_ntrader_unplaced_fills"

#: Logged when a fill is refused, with the order and whether the session stops for it.
FILL_REFUSED_EVENT = "orders.fill_refused"

_PERMANENT_PREFIX = "PERM-"


class UnplacedFillError(RuntimeError):
    """A fill came in that may or may not be our order's, so it was not booked."""

    exit_outcome: ClassVar[LiveCheckOutcome] = LiveCheckOutcome.ERROR
    operator_safe_message: ClassVar[bool] = True


class _Owner(Enum):
    """Whose a permanent-id fill is, for an order that still has a number."""

    THIS_ORDER = auto()
    ANOTHER_ORDER = auto()
    UNKNOWN = auto()


def install_fill_order_id(engine: Any, cache: Any) -> None:
    """Book a permanent-id fill under the temporary id its order still has.

    Args:
        engine: The node's ``LiveExecutionEngine``, before the node starts.
        cache: The node's cache, which holds the order being filled.

    Raises:
        AttributeError: If the engine has no such method — the upstream shape this
            targets has moved. Loud at build time on purpose.
    """
    stock = getattr(engine, PROCESS_ATTRIBUTE)
    unplaced: list[str] = []

    def handle_event(event: Any) -> None:
        if isinstance(event, OrderFilled):
            order = cache.order(event.client_order_id)
            if order is not None and _is_numbered(order, event):
                owner = _owner(order, event)
                if owner is _Owner.THIS_ORDER:
                    event = _under(event, order.venue_order_id)
                else:
                    _note_refusal(unplaced, event, owner)
        stock(event)

    setattr(engine, PROCESS_ATTRIBUTE, handle_event)
    setattr(engine, UNPLACED_ATTRIBUTE, unplaced)


def raise_on_unplaced_fill(engine: Any) -> None:
    """Stop a session in which a fill was refused that may have been its own.

    Args:
        engine: The node's execution engine. One without the patch has nothing to report.

    Raises:
        UnplacedFillError: Names the first such order.
    """
    unplaced = getattr(engine, UNPLACED_ATTRIBUTE, None)
    if unplaced:
        raise UnplacedFillError(
            f"IBKR reported a fill for order {unplaced[0]} that could not be matched to it "
            "for certain, so it was not booked. The session stopped rather than trade on a "
            "position that may be wrong. Compare that order and the position with TWS "
            "before restarting."
        )


def install_execution_order_number(client: Any) -> None:
    """Put the order number of each execution in its fill's ``info``.

    Args:
        client: The IB execution client, immediately after the factory built it and
            before it connects, which is when it subscribes its handler.

    Raises:
        AttributeError: If the client lacks either method — the upstream shape this
            targets has moved. Loud at build time on purpose.
    """
    take_execution = getattr(client, EXECUTION_ATTRIBUTE)
    generate_fill = getattr(client, FILL_ATTRIBUTE)
    numbers: dict[str, str] = {}

    def on_exec_details(*, execution: Any, **kwargs: Any) -> None:
        if execution.clientId != client._client._client_id:
            numbers[execution.execId] = f"{execution.clientId}:{execution.orderId}"
        else:
            numbers[execution.execId] = str(execution.orderId)
        try:
            take_execution(execution=execution, **kwargs)
        finally:
            numbers.pop(execution.execId, None)

    def generate_order_filled(*, trade_id: Any, info: Any = None, **kwargs: Any) -> None:
        number = numbers.get(trade_id.value)
        if number is not None:
            info = {**(info or {}), ORDER_NUMBER_KEY: number}
        generate_fill(trade_id=trade_id, info=info, **kwargs)

    setattr(client, EXECUTION_ATTRIBUTE, on_exec_details)
    setattr(client, FILL_ATTRIBUTE, generate_order_filled)


def _is_numbered(order: Order, fill: OrderFilled) -> bool:
    """Whether ``order`` still has a number while ``fill`` has a permanent id."""
    held, filled = order.venue_order_id, fill.venue_order_id
    if held is None or filled is None:
        return False
    return held.value.isdigit() and filled.value.startswith(_PERMANENT_PREFIX)


def _owner(order: Order, fill: OrderFilled) -> _Owner:
    """Whose ``fill`` is, by the permanent id settled before, then by its order number."""
    held = order.venue_order_id.value
    known = {
        event.info[PERMANENT_ID_KEY]
        for event in order.events
        if isinstance(event, OrderFilled) and PERMANENT_ID_KEY in (event.info or {})
    }
    if fill.venue_order_id.value in known:
        return _Owner.THIS_ORDER
    number = (fill.info or {}).get(ORDER_NUMBER_KEY, held)
    if number.rpartition(":")[2] not in (held, "0"):
        return _Owner.ANOTHER_ORDER
    return _Owner.THIS_ORDER if number == held and not known else _Owner.UNKNOWN


def _note_refusal(unplaced: list[str], fill: OrderFilled, owner: _Owner) -> None:
    """Log a fill that will not be booked, and keep one that has to stop the session."""
    stops = owner is _Owner.UNKNOWN
    if stops:
        unplaced.append(fill.client_order_id.value)
    logger.error(
        FILL_REFUSED_EVENT,
        client_order_id=fill.client_order_id.value,
        trade_id=fill.trade_id.value,
        stops_session=stops,
    )


def _under(fill: OrderFilled, venue_order_id: VenueOrderId) -> OrderFilled:
    """The same fill, named by ``venue_order_id`` and keeping its own id in ``info``."""
    values = OrderFilled.to_dict(fill)
    values["info"] = {**(fill.info or {}), PERMANENT_ID_KEY: fill.venue_order_id.value}
    values["venue_order_id"] = venue_order_id.value
    return OrderFilled.from_dict(values)
