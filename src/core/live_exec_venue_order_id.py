"""Keep a fill whose order was accepted before IBKR gave it a permanent id (nautilus 1.231).

A narrow patch of the IB execution client, in the ``live_exec_position_reports``
shape, applied where the node builder's factory builds it.

Since 1.231 the adapter names an order by IBKR's permanent id (``PERM-<permId>``),
and by the session's own number only while IBKR has not assigned one. An order
accepted in that gap keeps the number: a later ``openOrder`` renames it only when it
carries a price, so never for a market order. The fill then arrives under the
permanent id, and 1.231's engine drops a fill whose id is not its order's. The
strategy would not know about shares it holds, and could buy them again. An order
that a session on 1.221 left in the cache is named by number too.

So such a fill is handed on under the id its order already has. Renaming the order
instead, as the adapter does for a priced one, is not possible: a market order
ignores the id of an ``OrderUpdated``. A fill under any other foreign id is still
refused.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_venue_order_id.py``) fails by name when the
fill is booked without the patch.
"""

from typing import Any

from nautilus_trader.model.identifiers import VenueOrderId

__all__ = ["FILLED_ATTRIBUTE", "install_fill_order_id"]

#: The client method this module wraps; the adapter passes it keywords only.
FILLED_ATTRIBUTE = "generate_order_filled"

_PERMANENT_PREFIX = "PERM-"


def install_fill_order_id(client: Any, cache: Any) -> None:
    """Hand on a permanent-id fill under the temporary id its order still has.

    Args:
        client: The IB execution client, immediately after the factory built it
            and before the node starts.
        cache: The node's cache, which holds the order being filled.

    Raises:
        AttributeError: If the client has no ``generate_order_filled``. Loud at
            build time on purpose.
    """
    stock = getattr(client, FILLED_ATTRIBUTE)

    def generate_order_filled(**fill: Any) -> None:
        order = cache.order(fill["client_order_id"])
        if order is not None and _is_temporary(order.venue_order_id, fill["venue_order_id"]):
            fill["venue_order_id"] = order.venue_order_id
        stock(**fill)

    setattr(client, FILLED_ATTRIBUTE, generate_order_filled)


def _is_temporary(held: VenueOrderId | None, filled: VenueOrderId) -> bool:
    """Whether the order still has the session's number and the fill the permanent id."""
    return held is not None and held.value.isdigit() and filled.value.startswith(_PERMANENT_PREFIX)
