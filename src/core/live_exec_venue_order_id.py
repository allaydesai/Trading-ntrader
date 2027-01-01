"""Keep a fill whose order was accepted before IBKR gave it a permanent id (nautilus 1.231).

A narrow patch of the live execution engine, in the ``live_exec_order_reuse`` shape,
applied where the node builder creates the node.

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

A number stands for one permanent id: the first fill settles which. A fill under any
other id is still refused.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_venue_order_id.py``) fails by name when the
fill is booked without the patch.
"""

from typing import Any

from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientOrderId, VenueOrderId

__all__ = ["PROCESS_ATTRIBUTE", "install_fill_order_id"]

#: The engine method this module wraps: every order event passes it, one at a time.
PROCESS_ATTRIBUTE = "_handle_event_with_tracking"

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
    permanent: dict[ClientOrderId, VenueOrderId] = {}

    def handle_event(event: Any) -> None:
        if isinstance(event, OrderFilled):
            order = cache.order(event.client_order_id)
            held = order.venue_order_id if order is not None else None
            if _is_temporary(held, event.venue_order_id):
                first = permanent.setdefault(event.client_order_id, event.venue_order_id)
                if first == event.venue_order_id:
                    event = _under(event, held)
        stock(event)

    setattr(engine, PROCESS_ATTRIBUTE, handle_event)


def _is_temporary(held: VenueOrderId | None, filled: VenueOrderId | None) -> bool:
    """Whether the order still has the session's number and the fill the permanent id."""
    return (
        held is not None
        and filled is not None
        and held.value.isdigit()
        and filled.value.startswith(_PERMANENT_PREFIX)
    )


def _under(fill: OrderFilled, venue_order_id: VenueOrderId) -> OrderFilled:
    """The same fill, named by ``venue_order_id``."""
    return OrderFilled.from_dict(
        {**OrderFilled.to_dict(fill), "venue_order_id": venue_order_id.value}
    )
