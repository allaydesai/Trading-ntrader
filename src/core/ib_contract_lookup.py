"""Answer "IBKR does not know this contract" in seconds, not as an error (nautilus 1.231).

A narrow patch of the shared ``InteractiveBrokersClient``, used by the live node
(the exec factory in :mod:`src.core.live_node_builder`) and by the historical
client (:mod:`src.services.ibkr_client`).

IBKR answers a contract it does not know with error ``200``. The adapter drops the
request without completing it, so the caller always waits the timeout out. Up to
1.221 that was 10 s and then ``None``, which the instrument provider reads as "not
found". 1.231 waits the client's whole request timeout (60 s) and raises
``TimeoutError``, which nothing in the adapter catches. One delisted holding or
mistyped symbol would then hold up a session start for a minute and fail it, and
outlast the deadline :mod:`src.core.live_broker_state` gives a broker read.

A lost connection still raises: that is not an answer about the contract.

**One lookup per contract at a time.** The adapter lets callers of the same contract
share one request, and a deadline that ends it for the first cancels the others
(startup reconciliation looks holdings and orders up side by side). So callers here
share the whole bounded lookup, and one that gives up leaves it running.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_ib_contract_lookup.py``) fails by name when the
adapter ends a refused lookup itself.
"""

import asyncio
from typing import Any

__all__ = ["CONTRACT_LOOKUP_SECONDS", "LOOKUP_ATTRIBUTE", "install_contract_lookup_deadline"]

#: How long one contract lookup may take, as in the adapter up to 1.221.
CONTRACT_LOOKUP_SECONDS = 10.0

#: The client method this module wraps.
LOOKUP_ATTRIBUTE = "get_contract_details"


def install_contract_lookup_deadline(
    client: Any, *, seconds: float = CONTRACT_LOOKUP_SECONDS
) -> None:
    """Make ``client.get_contract_details`` return ``None`` when IBKR has no answer.

    Args:
        client: The ``InteractiveBrokersClient``, before it is first asked.
        seconds: How long to wait for IBKR.

    Raises:
        AttributeError: If the client has no ``get_contract_details`` — the upstream
            shape this targets has moved. Loud at build time on purpose.
    """
    stock = getattr(client, LOOKUP_ATTRIBUTE)
    running: dict[str, asyncio.Task[list[Any] | None]] = {}

    async def look_up(contract: Any) -> list[Any] | None:
        try:
            return await asyncio.wait_for(stock(contract), seconds)
        except TimeoutError:
            # Left behind, it would hand the next caller its cancelled future. It can
            # only be this lookup's own: nobody else asks while this one runs.
            abandoned = client._requests.get(name=str(contract))
            if abandoned is not None:
                client._end_request(abandoned.req_id, success=False)
            return None

    async def get_contract_details(contract: Any) -> list[Any] | None:
        name = str(contract)
        task = running.get(name)
        if task is None:
            task = running[name] = asyncio.ensure_future(look_up(contract))
            task.add_done_callback(lambda done: _forget(running, name, done))
        return await asyncio.shield(task)

    setattr(client, LOOKUP_ATTRIBUTE, get_contract_details)


def _forget(running: dict[str, Any], name: str, done: Any) -> None:
    """Drop a finished lookup; its error is read, in case every caller has given up."""
    del running[name]
    if not done.cancelled():
        done.exception()
