"""Keep a bracket's exits tied to their entry across a restart (nautilus 1.231).

A narrow patch of the shared ``InteractiveBrokersClient``, installed by the exec
factory (:mod:`src.core.live_node_builder`).

IBKR cancels one exit when the other fills because both name the entry as their parent,
by the number the session gave it. A changed order is sent whole, so a strategy that moves
its stop must send that number again. 1.231 names an accepted order ``PERM-<permId>`` and
looks the number up in what this session placed or saw open. After a restart the entry is
neither: it has filled. The stop is then sent with no parent at all, and with that, the
link that stops it from outliving its position. Up to 1.221 the order's own id was the number.

IBKR reports the number with every working exit, at startup and on each change. So it is
noted there, under the entry the exit belongs to in the cache, where the adapter looks.
The exit is found by its reference, which another order may reuse, so its own id has to
be the cached exit's too.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_parent_order_id.py``) fails by name when the
number is sent without the patch.
"""

from typing import Any

from nautilus_trader.adapters.interactive_brokers.client.common import get_venue_order_id
from nautilus_trader.model.identifiers import ClientOrderId, VenueOrderId

__all__ = ["OPEN_ORDER_ATTRIBUTE", "install_parent_order_id"]

#: The client method this module wraps: it takes every open order IBKR reports.
OPEN_ORDER_ATTRIBUTE = "process_open_order"


def install_parent_order_id(client: Any, cache: Any) -> None:
    """Note the entry's number from each working exit IBKR reports.

    Args:
        client: The shared ``InteractiveBrokersClient``, before it connects.
        cache: The node's cache, which knows each exit's entry.

    Raises:
        AttributeError: If the client has no ``process_open_order`` — the upstream
            shape this targets has moved. Loud at build time on purpose.
    """
    stock = getattr(client, OPEN_ORDER_ATTRIBUTE)

    async def process_open_order(*, order: Any, **kwargs: Any) -> None:
        await stock(order=order, **kwargs)
        _note_parent(client, cache, order)

    setattr(client, OPEN_ORDER_ATTRIBUTE, process_open_order)


def _note_parent(client: Any, cache: Any, order: Any) -> None:
    """``order`` as the stock method leaves it: its reference is the client order id."""
    if order.parentId <= 0 or not order.orderRef:
        return
    child = cache.order(ClientOrderId(order.orderRef))
    number = VenueOrderId(str(order.parentId))
    if child is None or child.parent_order_id is None or number in client._order_id_to_order_ref:
        return
    if not _is_the_same_order(client, child.venue_order_id, order):
        return
    client._set_order_id_ref(
        venue_order_id=number,
        account_id=order.account,
        order_id=child.parent_order_id.value,
    )


def _is_the_same_order(client: Any, held: VenueOrderId | None, order: Any) -> bool:
    """Whether IBKR's ``order`` is the one cached under ``held``.

    A permanent id is IBKR's own and unique. A number is only the client's that gave it.
    """
    if held == VenueOrderId(str(order.orderId)):
        return order.clientId == client._client_id
    return order.permId != 0 and held == get_venue_order_id(order.orderId, order.permId)
