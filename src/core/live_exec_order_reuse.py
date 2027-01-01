"""Let a position correction happen when an old fill looks like it (nautilus 1.231).

A narrow patch of the node's ``LiveExecutionEngine``, applied where
:mod:`src.core.live_node_builder` builds the node.

To correct a position the engine fabricates a filled order for the difference.
Since 1.231 it first looks for a cached ``FILLED`` order of the same side, quantity
and price, whoever owns it, and reports *that* one filled again. It already is, so
nothing changes, and the pass still calls itself successful. A 2:1 split of a
position opened in one fill is exactly that shape: the engine needs ``+10`` and,
having no usable price, falls back to the position's own average, which is the
strategy's entry. The cache then never agrees with the broker, and this project
rightly refuses to trade, on every start.

Without the search the engine fabricates the order, as it did up to 1.221. The
search only ever spares it that: its caller has already found a difference.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_order_reuse.py``) fails by name when the
engine absorbs such a split unaided.
"""

from typing import Any

__all__ = ["SEARCH_ATTRIBUTE", "install_no_order_reuse"]

#: The engine method this module replaces.
SEARCH_ATTRIBUTE = "_find_matching_cached_order"


def install_no_order_reuse(engine: Any) -> None:
    """Replace the engine's search for a matching cached order with "none found".

    Args:
        engine: The node's ``LiveExecutionEngine``, before the node starts.

    Raises:
        AttributeError: If the engine has no such method — the upstream shape this
            targets has moved. Loud at build time on purpose.
    """
    getattr(engine, SEARCH_ATTRIBUTE)

    def find_matching_cached_order(**criteria: Any) -> None:
        del criteria

    setattr(engine, SEARCH_ATTRIBUTE, find_matching_cached_order)
