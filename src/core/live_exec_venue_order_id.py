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
fill's ``info``, with the client when that is not this session, and anything but the
order's own number refuses the fill. A fill without one (inferred by the engine, or
sent to this client with ``0``) contradicts nothing and is booked.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_venue_order_id.py``) fails by name when the
fill is booked without the patch.
"""

from typing import Any

from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import VenueOrderId
from nautilus_trader.model.orders import Order

__all__ = [
    "EXECUTION_ATTRIBUTE",
    "FILL_ATTRIBUTE",
    "ORDER_NUMBER_KEY",
    "PERMANENT_ID_KEY",
    "PROCESS_ATTRIBUTE",
    "install_execution_order_number",
    "install_fill_order_id",
]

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

_PERMANENT_PREFIX = "PERM-"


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

    def handle_event(event: Any) -> None:
        if isinstance(event, OrderFilled):
            order = cache.order(event.client_order_id)
            if order is not None and _is_the_same_order(order, event):
                event = _under(event, order.venue_order_id)
        stock(event)

    setattr(engine, PROCESS_ATTRIBUTE, handle_event)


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
        elif execution.orderId != 0:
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


def _is_the_same_order(order: Order, fill: OrderFilled) -> bool:
    """Whether ``fill`` has the permanent id behind the number ``order`` still has."""
    held, filled = order.venue_order_id, fill.venue_order_id
    if held is None or filled is None:
        return False
    if not held.value.isdigit() or not filled.value.startswith(_PERMANENT_PREFIX):
        return False
    if (fill.info or {}).get(ORDER_NUMBER_KEY, held.value) != held.value:
        return False
    known = {
        event.info[PERMANENT_ID_KEY]
        for event in order.events
        if isinstance(event, OrderFilled) and PERMANENT_ID_KEY in (event.info or {})
    }
    return known <= {filled.value}


def _under(fill: OrderFilled, venue_order_id: VenueOrderId) -> OrderFilled:
    """The same fill, named by ``venue_order_id`` and keeping its own id in ``info``."""
    values = OrderFilled.to_dict(fill)
    values["info"] = {**(fill.info or {}), PERMANENT_ID_KEY: fill.venue_order_id.value}
    values["venue_order_id"] = venue_order_id.value
    return OrderFilled.from_dict(values)
