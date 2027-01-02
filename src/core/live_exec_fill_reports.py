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

**The inferred fill needs a price** (:func:`install_order_fill_price`). Up to 1.220 the
adapter reported every working order as unfilled. 1.231 reports the filled quantity,
with an average price of zero, and the engine works the missing fill's price out of
that: one share held at 150 and a second bought since gives a fill at **-150**. The
quantity is right, so no check of ours would notice. IBKR sends the real average beside
that quantity (``orderStatus``), and the adapter keeps it, so it is put in the report.
A new fill with no average fails the startup pass instead.

**How this module should die.** ``TestTheUpstreamDefect``
(``tests/component/core/test_live_exec_fill_reports.py``) pins the half that is
left and fails by name when an upgrade fixes it. The price patch has its own canary in
``TestAFillMadeWhileTheSessionWasDown``, and goes too once fill reports are on.
"""

from typing import Any

__all__ = [
    "ORDER_REPORTS_ATTRIBUTE",
    "ORDER_REPORT_ATTRIBUTE",
    "REPORTS_ATTRIBUTE",
    "install_fill_report_suppression",
    "install_order_fill_price",
]

#: The adapter method this module replaces, pinned against the adapter's class.
REPORTS_ATTRIBUTE = "generate_fill_reports"

#: The adapter methods that make one working order's report, and all of them.
ORDER_REPORT_ATTRIBUTE = "_parse_ib_order_to_order_status_report"
ORDER_REPORTS_ATTRIBUTE = "generate_order_status_reports"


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


def install_order_fill_price(client: Any) -> None:
    """Put IBKR's average price in each order report, and refuse a new fill without one.

    Args:
        client: The IB execution client, immediately after the factory built it
            and before the node starts.

    Raises:
        AttributeError: If the client lacks either method — the upstream shape this
            targets has moved. Loud at build time on purpose.
    """
    parse = getattr(client, ORDER_REPORT_ATTRIBUTE)
    generate = getattr(client, ORDER_REPORTS_ATTRIBUTE)

    async def parse_order(ib_order: Any) -> Any:
        report = await parse(ib_order)
        filled, notional = client._order_fill_progress.get(report.client_order_id, (None, None))
        if not report.avg_px and filled and filled == report.filled_qty.as_decimal():
            report.avg_px = notional / filled
        return report

    async def generate_reports(command: Any) -> list[Any]:
        reports = await generate(command)
        for report in reports:
            _refuse_an_unpriced_fill(client._cache, report)
        return reports

    setattr(client, ORDER_REPORT_ATTRIBUTE, parse_order)
    setattr(client, ORDER_REPORTS_ATTRIBUTE, generate_reports)


def _refuse_an_unpriced_fill(cache: Any, report: Any) -> None:
    """Raise if the engine would infer a fill of a known order from ``report`` unpriced."""
    order = None if report.client_order_id is None else cache.order(report.client_order_id)
    if order is None or order.is_closed or report.avg_px:
        return
    if report.filled_qty > order.filled_qty:
        raise ValueError(
            f"IBKR reports {report.filled_qty} filled of {report.client_order_id!r}, "
            f"{order.filled_qty} known here, and no price for the rest"
        )
