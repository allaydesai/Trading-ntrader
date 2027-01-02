"""Keep an IBKR client on the client id it was configured with (nautilus 1.231).

A narrow patch of the shared ``InteractiveBrokersClient``, used by the live node
(the exec factory in :mod:`src.core.live_node_builder`) and by the historical
client (:mod:`src.services.ibkr_client`).

When IBKR answers "client id already in use" (``326``) four times in a row, 1.231
connects under the next id instead, up to four higher. Ids are reserved here
(``IBKRSettings``): one above the live session's is ``live reconcile``'s, and the
historical client's range ends just below. IBKR also ties an order to the id that
placed it, so a session on another id cannot manage the orders it left working, and a
restart on the right id would take the new ones for stranded.

So the configured id is retried for as long as the adapter retries at all, as up to
1.221. A start then fails on its own deadline, and a reconnect halts on its own.
:mod:`src.core.live_connection_probe` also withholds trading from a client that is on
another id, should this ever miss.

**The live node's first connection comes before the patch.** ``node.build()`` makes the
data client first, and its factory connects the shared client at once. A client those
retries have already moved is refused, which fails the build, before any strategy runs.
"""

import sys
from typing import Any, ClassVar

from src.core.exit_outcome import LiveCheckOutcome

__all__ = ["REUSE_LIMIT_ATTRIBUTE", "ClientIdInUseError", "install_fixed_client_id"]

#: How many refusals in a row the adapter takes before it moves to another id.
REUSE_LIMIT_ATTRIBUTE = "_client_id_reuse_limit"


class ClientIdInUseError(RuntimeError):
    """The client is connected under another id, because its own was in use."""

    exit_outcome: ClassVar[LiveCheckOutcome] = LiveCheckOutcome.BROKER_UNREACHABLE
    operator_safe_message: ClassVar[bool] = True


def install_fixed_client_id(client: Any) -> None:
    """Make ``client`` retry its configured id, never a neighbouring one.

    Args:
        client: The ``InteractiveBrokersClient``, before its next connection.

    Raises:
        ClientIdInUseError: If its earlier connections already moved it to another id.
        AttributeError: If the client has no such limit — the upstream shape this
            targets has moved. Loud at build time on purpose.
    """
    getattr(client, REUSE_LIMIT_ATTRIBUTE)
    if client._client_id != client._configured_client_id:
        raise ClientIdInUseError(
            f"IBKR client id {client._configured_client_id} is in use by another connection. "
            "Stop that one, or wait for the Gateway to release it, then start again."
        )
    setattr(client, REUSE_LIMIT_ATTRIBUTE, sys.maxsize)
