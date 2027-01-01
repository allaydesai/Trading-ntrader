"""Switch off the IB adapter's startup fill reports (nautilus 1.221 upgrade).

**This module keeps the 1.220 behaviour on purpose**, in the
``live_exec_position_reports`` shape: a narrow patch of the IB execution client,
applied where the node builder's factory builds it.

Up to 1.220 the adapter's ``generate_fill_reports`` returned nothing. 1.221
implements it with ``reqExecutions``, which the framework calls inside
``node:connect`` (``LiveExecutionClient.generate_mass_status``). Two measured
defects made that request unsafe on a restart; 1.231 still has the first:

1. **It is not only a report.** ``process_exec_details`` and
   ``process_commission_report`` (``client/order.py``) hand every requested
   execution to the adapter's *live* ``execDetails`` handler as well, so the
   day's past trades arrive at the engine as new fills.
2. **The engine could not always tell**, up to 1.221. An order that already held
   the trade refused it, but the engine still applied the fill to the position,
   which remembers only the trades of its current cycle. After buy, sell, buy on
   one day, the replayed sell turned a held ``+22`` flat. 1.231 drops the event.

With the second fixed the request may be safe, and better: a trade made while the
session was down would keep its own order and price. That changes what every
restart imports, and only a restart against a paper Gateway can show it is right,
so it stays off until one has.

Without the request a trade made while the session was down is imported the way
it always was: as an inferred fill or a position report, checked against the
broker by :mod:`src.core.live_startup_reconcile`.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_fill_reports.py``) pins the half that is
left and fails by name when an upgrade fixes it.
"""

from typing import Any

__all__ = ["REPORTS_ATTRIBUTE", "install_fill_report_suppression"]

#: The adapter method this module replaces, pinned against the adapter's class.
REPORTS_ATTRIBUTE = "generate_fill_reports"


def install_fill_report_suppression(client: Any) -> None:
    """Replace ``client.generate_fill_reports`` with one that requests nothing.

    Args:
        client: The IB execution client, immediately after the factory built it
            and before the node starts.

    Raises:
        AttributeError: If the client has no ``generate_fill_reports`` — the
            upstream shape this targets has moved. Loud at build time on
            purpose.
    """
    getattr(client, REPORTS_ATTRIBUTE)

    async def generate_fill_reports(command: Any) -> list[Any]:
        del command
        return []

    setattr(client, REPORTS_ATTRIBUTE, generate_fill_reports)
