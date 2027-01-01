"""Skip a broker holding IBKR cannot describe in Nautilus's startup pass (nautilus 1.221).

A narrow patch of the IB instrument provider, applied where the node builder's
factory builds the execution client, in the ``live_exec_fill_reports`` shape.

The adapter's report builders skip a position whose instrument is ``None``, but
``get_instrument`` raises ``ValueError`` for a contract IBKR returns no details
for (a delisted symbol, a bond), so the skip is never reached and
``generate_mass_status`` returns nothing at all. Up to 1.220 the engine logged
that and carried on; 1.221 fails startup reconciliation, and
``kernel.start_async`` then returns without starting the trader. One unrelated
holding in the account would stop every session.

A contract IBKR does describe, but the adapter has no instrument type for (most
bonds), ends the same way by another road: 1.231 loads nothing, answers with an empty
list, and ``get_instrument`` takes its first item. So an empty answer is turned into
the adapter's own "nothing found", ``None``; its other callers treat the two alike.

Returning ``None`` makes the adapter do what it already means to. Nothing is
waved through: the position stays in the cache, and
:mod:`src.core.live_startup_reconcile` reads the broker again, names the holding,
and refuses the start when its symbol is held or traded (Story 5.7, PO ruling D2).

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_unresolved_holdings.py``) fails by name
when an upgrade makes the engine's own pass survive such a holding.
"""

from typing import Any

__all__ = ["NOT_FOUND_MESSAGES", "install_unresolved_holding_tolerance"]

#: How the adapter's ``get_instrument`` words "IBKR cannot describe this": its
#: not-found error, and the two for a combo (``BAG``) it cannot build. It has no
#: exception type for them. Reworded upstream, the error is raised again and the start
#: fails loudly; the tests drive the real adapter, so they fail first.
NOT_FOUND_MESSAGES = (
    "Instrument not found for contract",
    "Failed to load BAG contract",
    "Invalid BAG contract",
)


def install_unresolved_holding_tolerance(client: Any) -> None:
    """Make ``client.instrument_provider.get_instrument`` return ``None`` for "not found".

    Only the adapter's own :data:`NOT_FOUND_MESSAGES` are read that way. Any other
    error, ``ValueError`` included, still raises, so adapter drift keeps failing the
    start.

    Args:
        client: The IB execution client, immediately after the factory built it
            and before the node starts. Its provider may be shared with the data
            client, which never calls ``get_instrument`` and ignores what a load returns.

    Raises:
        AttributeError: If the provider lacks ``get_instrument`` or
            ``load_with_return_async`` — the upstream shape this targets has moved.
            Loud at build time on purpose.
    """
    provider = client.instrument_provider
    stock = provider.get_instrument
    stock_load = provider.load_with_return_async

    async def load_with_return_async(*args: Any, **kwargs: Any) -> list[Any] | None:
        return await stock_load(*args, **kwargs) or None

    async def get_instrument(contract: Any) -> Any | None:
        try:
            return await stock(contract)
        except ValueError as error:
            if not str(error).startswith(NOT_FOUND_MESSAGES):
                raise
            return None  # the adapter has already logged the contract as an error

    provider.load_with_return_async = load_with_return_async
    provider.get_instrument = get_instrument
