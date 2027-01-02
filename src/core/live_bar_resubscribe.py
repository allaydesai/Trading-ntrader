"""Record a bar resubscribe after a reconnect, and stop a session it fails (Story 5.9).

**What the adapter does itself.** On every reconnect ``_resubscribe_all`` calls
each subscription's stored handle, ``partial(subscribe_historical_bars, ...,
params=)``, which re-issues the history request. Since nautilus 1.231 it does so
under a **new** request id, and it also resubscribes when a data farm comes back
(``2104``/``2106``) without dropping the socket. Nothing here makes the request work.

**What it still does not do** is tell anyone when the feed stays dead. A
resubscribe that raises is logged and swallowed, and one IB refuses is logged as
"Unknown subscription error"; either way the session stays connected, reconciled
and permitted to trade, and never receives another bar (measured live, P23,
2026-10-12). PO ruling R2: the session then stops with exit ``1``, as adapter
drift does (Story 5.8), rather than sit up unable to hear a price.

**How.** An **instance** attribute on the ``InteractiveBrokersClient`` wraps
``subscribe_historical_bars``. ``_subscribe`` compares ``subscription_method ==
self.subscribe_historical_bars`` with both sides looked up at call time, so the
stored partial wraps this wrapper. Every call is delegated unchanged. A call whose
``params`` is the very dict the stored handle carries can only be that handle,
i.e. a resubscribe. Must be installed before the first ``subscribe_bars`` (a
wrapper installed after leaves the stored partial pointing at the stock method),
so it runs inside ``node.build()``.

**Installed via the exec factory** because the client is shared: data and exec
use one ``(host, port, client_id)`` (``factories.py``), so
the exec client's ``_client`` is the data client's (story D-A). A data-factory
subclass would break two integration pins for nothing.

**What it records.** One :data:`RESUBSCRIBED_EVENT` per bar subscription whose
history request was re-issued. A resubscribe that raises is logged as
:data:`RESUBSCRIBE_FAILED_EVENT` (bar type and error type, never the error's
text: third-party messages can carry the account, NFR26), noted on the client
for :class:`BarFeedWatch`, and re-raised, so the adapter's own log is unchanged.

**What the replay may skip, and repeat.** The adapter drops a replayed bar older
than ``_subscription_start_times``, which it moves to the *last* disconnection.
When the connection drops again before a replay arrives, that is later than bars
never delivered, and the strategy's indicators would silently miss them. So the
wrapper puts the first subscription's start back, and the adapter's
``_bar_type_to_last_bar`` guard drops whatever was already delivered. Since 1.231
the adapter forgets that guard on every disconnection
(``_clear_bar_tracking_state``), which would replay the whole session into the
strategy, so the last bar seen is put back after it.

**A refusal IB sends back** (code review P9, Allay 2026-10-13). IB refuses a
history request through its error callback, not by a raise: a pacing ``162``,
a ``504`` not-connected. The adapter retries only ``10189``/``366``/``102`` and
logs any other code as "Unknown subscription error", leaving the subscription
dead (``client/error.py``). So the module also wraps the client's
``_handle_subscription_error`` (looked up on the instance by
``process_error``): an error on a request it saw re-issued, with a code the adapter
does not answer itself and that is not a warning, is a lost feed. It is noted and
logged as :data:`RESUBSCRIBE_FAILED_EVENT` (``error_type="ib_error"`` and the
code), then delegated unchanged. A subscription the session unsubscribes is
removed before IB's ``162`` cancel answer arrives, so teardown never trips it
(P24's log, 2026-10-13).

**A feed the data farm dropped** (``10182``, "failed to request live updates").
Up to 1.221 the adapter answered it with a full reconnect. 1.231 keeps the socket,
and the order channel, and waits for the farm's "OK" message; if that message never
comes, or came first, the feed stays dead without a word. So a ``10182`` on a bar
subscription (a 5-second real-time one included) starts a clock. Past
:data:`FARM_RECOVERY_GRACE_SECONDS`, :class:`BarFeedWatch` asks for that feed again
itself, once. Sending a request restores nothing by itself: the clock stops only when
:data:`FARM_SETTLE_SECONDS` pass without another ``10182``. One that comes sooner
leaves the clock running, and after our own request it is a lost feed: the session stops.

**The bar being built when the feed drops** is incomplete, and the adapter publishes it
61 s after an update of it, outage or not: on a ``10182`` it does not stop that timer, and
on a disconnection it stops only those it still knows. It forgets the running one as soon
as a second update replaces the first, and the last-bar memory above would let that one
publish. So every timer is noted here, and the feed's are stopped. The replay brings the
whole bar.

**One request per feed.** The adapter's farm recovery asks for every feed again on the
same socket and leaves the old requests streaming, against IBKR's limit. So the wrapper
cancels the request it replaces while a farm outage is outstanding.

**Not all at once.** IBKR takes 50 messages a second on one connection, and an outage drops
every feed together: 26 feeds are 52 messages. So every cancel and request made here is
counted, and no second holds more than :data:`RESUBSCRIBE_MESSAGES_PER_SECOND` of them. Room
is taken for a feed's cancel and request together, before either goes out. The
adapter's recovery runs in a task of its own, and waits its turn there. Ours runs in the
tick, which must reach the reconciler: it asks for what fits and leaves the rest to the
next tick. The adapter also answers ``10189``, ``366`` and ``102`` itself, by cancelling the
feed and asking again on the spot, so that retry is made here instead, in a task that waits.
A feed whose turn comes after it was unsubscribed, or after the connection was
lost, is skipped: the reconnect asks for every feed again. While IBKR is unreachable behind
a working socket (``1100``) nothing is sent and nothing skipped: the adapter reconnects only
if its watchdog, which looks once a second, still finds it so.

**5-second bars** are another IBKR request (``reqRealTimeBars``), which the adapter repeats
under the same request id. It is wrapped on the socket client in the same way: the first
call for an id is the subscription, every later one a resubscribe.
"""

import asyncio
import threading
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, ClassVar

import structlog

from src.core.exit_outcome import LiveCheckOutcome
from src.core.live_broker_state import BrokerStateAdapterError, find_ib_exec_client
from src.core.live_catch_up_gate import CATCH_UP_EVENT, CATCH_UP_ORDER_WITHHELD_EVENT
from src.core.live_exec_venue_order_id import checked_read, raise_on_unplaced_fill
from src.core.live_runtime_reconcile import RuntimeReconciler

__all__ = [
    "EMITTED_BAR_FEED_EVENTS",
    "FAILURES_ATTRIBUTE",
    "METHOD_ATTRIBUTE",
    "RESUBSCRIBED_EVENT",
    "RESUBSCRIBE_FAILED_EVENT",
    "BarFeedLostError",
    "CLEAR_TRACKING_ATTRIBUTE",
    "ERROR_HANDLER_ATTRIBUTE",
    "FARM_RECOVERY_GRACE_SECONDS",
    "FARM_SETTLE_SECONDS",
    "RESUBSCRIBE_MESSAGES_PER_SECOND",
    "TIMER_ATTRIBUTE",
    "BarFeedWatch",
    "install_bar_resubscribe_watch",
    "watched_reconciler",
]

#: A bar subscription was restored after a reconnect.
RESUBSCRIBED_EVENT = "bars.resubscribed"

#: A bar subscription could not be restored after a reconnect; the session stops.
RESUBSCRIBE_FAILED_EVENT = "bars.resubscribe_failed"

#: Every record Story 5.9 emits — a membership-pinned list (CLAUDE.md
#: Anti-Patterns): pinned against the code both ways, and the NFR26 scan is
#: parametrized from it.
EMITTED_BAR_FEED_EVENTS: tuple[str, ...] = (
    RESUBSCRIBED_EVENT,
    RESUBSCRIBE_FAILED_EVENT,
    CATCH_UP_EVENT,
    CATCH_UP_ORDER_WITHHELD_EVENT,
)

#: The adapter method this module wraps, pinned against the wheel's source.
METHOD_ATTRIBUTE = "subscribe_historical_bars"

#: Where a failed resubscribe is noted on the client, as ``(bar_type, error_type)``.
FAILURES_ATTRIBUTE = "_ntrader_bar_feed_failures"

#: The adapter's subscription-error handler, wrapped to notice an IB refusal.
ERROR_HANDLER_ATTRIBUTE = "_handle_subscription_error"

#: The stock method, kept so a second install wraps it once, not twice.
_STOCK_ATTRIBUTE = "_ntrader_stock_subscribe_historical_bars"

#: The stock error handler, kept for the same reason.
_STOCK_ERROR_ATTRIBUTE = "_ntrader_stock_handle_subscription_error"

#: The request ids of the bar subscriptions re-issued after a reconnect.
_REISSUED_ATTRIBUTE = "_ntrader_bar_feed_reissued"

#: The adapter's method that forgets the last bar of every subscription.
CLEAR_TRACKING_ATTRIBUTE = "_clear_bar_tracking_state"

#: The stock method behind it, kept for the same reason.
_STOCK_CLEAR_ATTRIBUTE = "_ntrader_stock_clear_bar_tracking_state"

#: The adapter's method that starts the timer publishing the bar being built.
TIMER_ATTRIBUTE = "_schedule_bar_completion_timeout"

#: The stock method behind it, and every timer it started, by subscription name.
_STOCK_TIMER_ATTRIBUTE = "_ntrader_stock_schedule_bar_completion_timeout"
_TIMERS_ATTRIBUTE = "_ntrader_bar_feed_timers"

#: Bar subscriptions a data farm dropped, by name, as :class:`_FarmDrop`.
_FARM_DROPPED_ATTRIBUTE = "_ntrader_bar_feed_farm_dropped"

#: The room the last cancels and requests took, as :class:`_Pace`.
_PACE_ATTRIBUTE = "_ntrader_bar_feed_pace"

#: The stock 5-second request, and the request ids it was already called with.
_STOCK_REALTIME_ATTRIBUTE = "_ntrader_stock_req_real_time_bars"

#: "Can't find EId": IB's answer to the cancel of a request it already dropped.
_NOTHING_TO_CANCEL_CODE = 300

#: "Failed to request live updates (disconnected)": the data farm dropped the feed.
_FARM_DROPPED_CODE = 10182

#: How long the adapter's own recovery, on the farm's "OK", is given first. Longer
#: than a farm restart: asking while the farm is down would be refused.
FARM_RECOVERY_GRACE_SECONDS = 600.0

#: How long a re-issued request must stay unrefused to count as restored. IBKR
#: answers within seconds while the farm is down.
FARM_SETTLE_SECONDS = 60.0

#: How many cancels and requests, together, one second may hold. IBKR's limit is 50 for
#: the whole connection, which orders and every other request share.
RESUBSCRIBE_MESSAGES_PER_SECOND = 20

#: How often to look whether IBKR is reachable again, in seconds: as the adapter does.
_UNREACHABLE_RECHECK_SECONDS = 1.0

#: Set while a request is repeated that already has its room, so that it does not wait.
_HAS_ROOM: ContextVar[bool] = ContextVar("_HAS_ROOM", default=False)

#: Codes the adapter retries at once. On a bar subscription the retry is made here.
_RETRIED_CODES = frozenset({10189, 366, 102})

#: Codes that are answered: retried, or (10182) resubscribed on farm "OK".
_ADAPTER_ANSWERED_CODES = _RETRIED_CODES | {_FARM_DROPPED_CODE}

#: Codes on a re-issued request that do not mean the feed was refused.
_NO_REFUSAL_CODES = _ADAPTER_ANSWERED_CODES | {_NOTHING_TO_CANCEL_CODE}

logger = structlog.get_logger(__name__)


class BarFeedLostError(RuntimeError):
    """A bar subscription could not be restored after a reconnect (PO ruling R2)."""

    exit_outcome: ClassVar[LiveCheckOutcome] = LiveCheckOutcome.ERROR
    operator_safe_message: ClassVar[bool] = True


@dataclass
class _FarmDrop:
    """One feed's outage, in ``time.monotonic`` seconds."""

    since: float
    reissued_at: float | None = None
    asked_by_us: bool = False

    def is_restored(self, now: float) -> bool:
        return self.reissued_at is not None and now - self.reissued_at >= FARM_SETTLE_SECONDS

    def is_overdue(self, now: float) -> bool:
        return self.reissued_at is None and now - self.since >= FARM_RECOVERY_GRACE_SECONDS


class _Pace:
    """When the latest feeds were asked for, in ``time.monotonic`` seconds: a cancel and a
    request each. The adapter's recovery also runs in a worker thread."""

    def __init__(self) -> None:
        self._taken: deque[float] = deque(maxlen=RESUBSCRIBE_MESSAGES_PER_SECOND // 2)
        self._lock = threading.Lock()

    def take(self) -> float:
        """Take the room for one feed, or return the seconds until there is some."""
        with self._lock:
            now = time.monotonic()
            if len(self._taken) == self._taken.maxlen and now - self._taken[0] < 1.0:
                return self._taken[0] + 1.0 - now
            self._taken.append(now)
            return 0.0


def install_bar_resubscribe_watch(client: Any) -> None:
    """Wrap ``client.subscribe_historical_bars`` so a lost bar feed is noticed.

    Args:
        client: The shared ``InteractiveBrokersClient``, before any bar
            subscription is made.

    Raises:
        AttributeError: If the client has no ``subscribe_historical_bars``,
            ``_handle_subscription_error``, ``_clear_bar_tracking_state`` or
            ``_schedule_bar_completion_timeout`` — the upstream shape this targets has
            moved. Loud at build time on purpose.
    """
    stock = getattr(client, _STOCK_ATTRIBUTE, None) or getattr(client, METHOD_ATTRIBUTE)
    failures: list[tuple[str, str]] = getattr(client, FAILURES_ATTRIBUTE, [])
    reissued: set[int] = getattr(client, _REISSUED_ATTRIBUTE, set())
    dropped: dict[str, _FarmDrop] = getattr(client, _FARM_DROPPED_ATTRIBUTE, {})
    pace: _Pace = getattr(client, _PACE_ATTRIBUTE, None) or _Pace()

    async def subscribe_historical_bars(
        bar_type: Any,
        contract: Any,
        use_rth: bool,
        handle_revised_bars: bool,
        params: dict[str, Any],
    ) -> None:
        call = {
            "bar_type": bar_type,
            "contract": contract,
            "use_rth": use_rth,
            "handle_revised_bars": handle_revised_bars,
            "params": params,
        }
        if "first_start_ns" not in params:  # the stock method adds it to what it stores
            await stock(**call)
            return
        while (delay := _delay(client)) > 0:
            await asyncio.sleep(delay)
        subscription = client._subscriptions.get(name=str(bar_type))
        if not _is_still_due(client, subscription, params):
            return
        try:
            _cancel_if_streaming(client, subscription)
            await stock(**call)
            # Looked up again: the adapter replaced it under a new request id.
            req_id = client._subscriptions.get(name=str(bar_type)).req_id
            client._subscription_start_times[req_id] = params["first_start_ns"]
        except Exception as exc:
            _note_failure(client, str(bar_type), exc)
            raise
        reissued.discard(subscription.req_id)
        _note_reissue(client, str(bar_type), req_id)

    setattr(client, _STOCK_ATTRIBUTE, stock)
    setattr(client, FAILURES_ATTRIBUTE, failures)
    setattr(client, _REISSUED_ATTRIBUTE, reissued)
    setattr(client, _FARM_DROPPED_ATTRIBUTE, dropped)
    setattr(client, _PACE_ATTRIBUTE, pace)
    setattr(client, METHOD_ATTRIBUTE, subscribe_historical_bars)
    _install_refusal_watch(client, failures, reissued, dropped)
    _install_timer_memory(client)
    _install_last_bar_memory(client)
    _install_realtime_watch(client)


def _is_connected(client: Any) -> bool:
    return _has_socket(client) and client._is_ib_connected.is_set()


def _has_socket(client: Any) -> bool:
    return client._is_client_ready.is_set() and client._eclient.isConnected()


def _delay(client: Any) -> float:
    """Take one feed's turn to be asked for, or return the seconds until the next try."""
    if _HAS_ROOM.get() or not _has_socket(client):
        return 0.0  # its turn already, or nothing will be sent
    if not client._is_ib_connected.is_set():
        return _UNREACHABLE_RECHECK_SECONDS
    return getattr(client, _PACE_ATTRIBUTE).take()


def _is_still_due(client: Any, subscription: Any, params: dict[str, Any]) -> bool:
    """Whether the stored handle that carries ``params`` is still to be called."""
    if subscription is None or subscription.handle.keywords.get("params") is not params:
        return False  # unsubscribed, or subscribed anew, while it waited its turn
    return _is_connected(client)


def _cancel_if_streaming(client: Any, subscription: Any) -> None:
    """Cancel the request about to be replaced, if it is on this same socket."""
    if _is_in_an_outage(client, subscription):
        subscription.cancel()


def _is_in_an_outage(client: Any, subscription: Any) -> bool:
    dropped = getattr(client, _FARM_DROPPED_ATTRIBUTE)
    return client._data_farm_degraded_since_ns is not None or str(subscription.name) in dropped


def _note_reissue(client: Any, name: str, req_id: int) -> None:
    getattr(client, _REISSUED_ATTRIBUTE).add(req_id)
    dropped, now = getattr(client, _FARM_DROPPED_ATTRIBUTE), time.monotonic()
    if (drop := dropped.get(name)) is not None:
        if drop.is_restored(now):
            del dropped[name]  # over already: another request does not reopen it
        else:
            drop.reissued_at = now
    logger.info(RESUBSCRIBED_EVENT, bar_type=name)


def _note_failure(client: Any, name: str, exc: Exception) -> None:
    getattr(client, FAILURES_ATTRIBUTE).append((name, type(exc).__name__))
    logger.error(RESUBSCRIBE_FAILED_EVENT, bar_type=name, error_type=type(exc).__name__)


def _install_realtime_watch(client: Any) -> None:
    """Wrap the socket's 5-second bar request, which the adapter's handle calls itself."""
    first: tuple[Any, set[int]] = (client._eclient.reqRealTimeBars, set())
    stock, asked = getattr(client, _STOCK_REALTIME_ATTRIBUTE, None) or first

    def req_real_time_bars(req_id: int, *args: Any) -> None:
        if req_id not in asked:
            asked.add(req_id)
            stock(req_id, *args)
            return
        while (delay := _delay(client)) > 0:  # in the adapter's worker thread: ours has room
            time.sleep(delay)
        subscription = client._subscriptions.get(req_id=req_id)
        if subscription is None or not _is_connected(client):
            return
        try:
            _cancel_if_streaming(client, subscription)
            stock(req_id, *args)
        except Exception as exc:
            _note_failure(client, str(subscription.name), exc)
            raise
        _note_reissue(client, str(subscription.name), req_id)

    setattr(client, _STOCK_REALTIME_ATTRIBUTE, (stock, asked))
    client._eclient.reqRealTimeBars = req_real_time_bars


def _install_last_bar_memory(client: Any) -> None:
    """Keep the last bar seen across a disconnection, so a replay repeats none."""
    stock = getattr(client, _STOCK_CLEAR_ATTRIBUTE, None) or getattr(
        client, CLEAR_TRACKING_ATTRIBUTE
    )

    async def clear_bar_tracking_state() -> None:
        seen = dict(client._bar_type_to_last_bar)
        for name in seen:
            _stop_timers(client, name)
        await stock()
        for name, bar in seen.items():
            client._bar_type_to_last_bar.setdefault(name, bar)

    setattr(client, _STOCK_CLEAR_ATTRIBUTE, stock)
    setattr(client, CLEAR_TRACKING_ATTRIBUTE, clear_bar_tracking_state)


def _install_refusal_watch(
    client: Any, failures: list[tuple[str, str]], reissued: set[int], dropped: dict[str, _FarmDrop]
) -> None:
    """Note an IB error on a re-issued bar request as a lost feed (code review P9)."""
    stock = getattr(client, _STOCK_ERROR_ATTRIBUTE, None) or getattr(
        client, ERROR_HANDLER_ATTRIBUTE
    )
    warnings = frozenset(getattr(client, "WARNING_CODES", ()))

    async def handle_subscription_error(req_id: int, error_code: int, error_string: str) -> None:
        subscription = client._subscriptions.get(req_id=req_id)
        refused = (
            error_code not in _NO_REFUSAL_CODES
            and error_code not in warnings
            and not 2100 <= error_code < 2200
        )
        if error_code == _FARM_DROPPED_CODE and _is_bar_subscription(client, subscription):
            refused = _note_farm_drop(dropped, str(subscription.name))
            _stop_timers(client, str(subscription.name))
        if subscription is not None and req_id in reissued and refused:
            bar_type = str(subscription.name)
            failures.append((bar_type, f"IB error {error_code}"))
            logger.error(
                RESUBSCRIBE_FAILED_EVENT,
                bar_type=bar_type,
                error_type="ib_error",
                error_code=error_code,
            )
        if error_code in _RETRIED_CODES and _is_bar_subscription(client, subscription):
            client._create_task(_retry(client, subscription))
            return
        await stock(req_id, error_code, error_string)

    setattr(client, _STOCK_ERROR_ATTRIBUTE, stock)
    setattr(client, ERROR_HANDLER_ATTRIBUTE, handle_subscription_error)


def _is_bar_subscription(client: Any, subscription: Any) -> bool:
    handle = getattr(subscription, "handle", None)
    return "bar_type" in getattr(handle, "keywords", {}) or _is_realtime(client, subscription)


def _is_realtime(client: Any, subscription: Any) -> bool:
    """A 5-second feed: its handle is the socket's own request, and not a coroutine."""
    request = getattr(client._eclient, "reqRealTimeBars", None)
    return request is not None and getattr(subscription.handle, "func", None) == request


def _note_farm_drop(dropped: dict[str, _FarmDrop], name: str) -> bool:
    """Record a ``10182``; whether it refuses the request we sent to restore the feed."""
    now = time.monotonic()
    drop = dropped.get(name)
    if drop is None or drop.is_restored(now):
        dropped[name] = _FarmDrop(since=now)
        return False
    if drop.asked_by_us:
        return True
    drop.reissued_at = None  # the adapter's request was refused: the clock runs on
    return False


def _install_timer_memory(client: Any) -> None:
    """Note every timer the adapter starts to publish a bar, until it has run."""
    stock = getattr(client, _STOCK_TIMER_ATTRIBUTE, None) or getattr(client, TIMER_ATTRIBUTE)
    timers: dict[str, set[Any]] = getattr(client, _TIMERS_ATTRIBUTE, {})

    async def schedule_bar_completion_timeout(bar_type_str: str, bar: Any) -> None:
        await stock(bar_type_str, bar)
        timer = client._bar_timeout_tasks[bar_type_str]
        running = timers.setdefault(bar_type_str, set())
        running.add(timer)
        timer.add_done_callback(running.discard)

    setattr(client, _STOCK_TIMER_ATTRIBUTE, stock)
    setattr(client, _TIMERS_ATTRIBUTE, timers)
    setattr(client, TIMER_ATTRIBUTE, schedule_bar_completion_timeout)


def _stop_timers(client: Any, name: str) -> None:
    """Keep the feed's unfinished bar from being published (5-second feeds have none)."""
    for timer in getattr(client, _TIMERS_ATTRIBUTE).get(name, ()):
        timer.cancel()


async def _recover_overdue_feeds(client: Any) -> None:
    """Ask again for each feed whose farm never said "OK", or said it in vain.

    As many as the pace allows now, without waiting: the tick goes on to the reconciler,
    and the next one asks for the rest.
    """
    dropped: dict[str, _FarmDrop] = getattr(client, _FARM_DROPPED_ATTRIBUTE, {})
    now = time.monotonic()
    for name, drop in list(dropped.items()):
        if client._subscriptions.get(name=name) is None or drop.is_restored(now):
            del dropped[name]  # unsubscribed meanwhile, or streaming again
    overdue = [name for name, drop in dropped.items() if drop.is_overdue(now)]
    if not overdue or not _is_connected(client):
        return
    running = client._data_farm_resubscription_task
    if running is not None and not running.done():
        return
    for name in overdue:
        subscription = client._subscriptions.get(name=name)
        if subscription is None:
            continue  # unsubscribed meanwhile: the next tick forgets it
        if _delay(client) > 0:
            return
        dropped[name].asked_by_us = True
        await _ask_again(client, subscription)


async def _retry(client: Any, subscription: Any) -> None:
    """Cancel one feed and ask for it again, as the adapter would, when its turn comes.

    A task of its own, so whatever it raises is noted here: nothing else would see it, and
    with no outage noted the tick would not ask for the feed.
    """
    try:
        while (delay := _delay(client)) > 0:
            await asyncio.sleep(delay)
        current = client._subscriptions.get(req_id=subscription.req_id)
        if current is None or not _is_connected(client):
            return  # unsubscribed or asked for again meanwhile, or the reconnect will
        if not _is_in_an_outage(client, subscription):  # the request itself does, in one
            subscription.cancel()
        await _ask_again(client, subscription)
    except Exception as exc:  # noqa: BLE001 - noted, and the next tick stops on it
        _note_failure(client, str(subscription.name), exc)


async def _ask_again(client: Any, subscription: Any) -> None:
    """Re-issue one feed's request, whose turn it is. A failure is noted, to stop on."""
    turn = _HAS_ROOM.set(True)
    try:
        if _is_realtime(client, subscription):
            subscription.handle()
        else:
            await subscription.handle()
    except Exception as exc:  # noqa: BLE001 - noted, here if the wrapper did not get to it
        name = str(subscription.name)
        if (name, type(exc).__name__) not in getattr(client, FAILURES_ATTRIBUTE):
            _note_failure(client, name, exc)
    finally:
        _HAS_ROOM.reset(turn)


class BarFeedWatch:
    """The runtime reconciler, stopped first by a bar feed that could not be restored.

    Wraps the ``reconciler`` the steady-state tick awaits, duck-typed to its
    two members (``on_tick()`` and ``withheld``), so the runner gains no
    statement. A failed resubscribe ends the session on the next tick through
    the same path adapter drift takes (Story 5.8): raised out of the tick,
    ``live start`` exits ``1``. It is checked **before** the reconciler runs, so
    a clean reconnect cycle can never re-grant trading to a session that cannot
    hear a price. A fill refused without proof of whose it is stops it the same way
    (:func:`~src.core.live_exec_venue_order_id.raise_on_unplaced_fill`).
    """

    def __init__(self, reconciler: Any, node: Any) -> None:
        self._reconciler = reconciler
        self._node = node

    @property
    def withheld(self) -> Any:
        """The reconciler's withheld-period ledger (Story 5.8), unchanged."""
        return getattr(self._reconciler, "withheld", None)

    async def on_tick(self) -> None:
        """Raise if a fill or a bar subscription was lost; otherwise run the reconciler.

        Raises:
            UnplacedFillError: A fill was refused that may have been one of ours.
            BarFeedLostError: A resubscribe failed since the session started.
        """
        raise_on_unplaced_fill(self._node.kernel.exec_engine)
        client = self._client()
        if client is not None:
            await _recover_overdue_feeds(client)
        failures = getattr(client, FAILURES_ATTRIBUTE, None)
        if failures:
            bar_type, error_type = failures[0]
            raise BarFeedLostError(
                f"The bar feed for {bar_type} could not be restored after a reconnect "
                f"({error_type}). The session stopped rather than stay connected without "
                "prices; restart it."
            )
        await self._reconciler.on_tick()
        raise_on_unplaced_fill(self._node.kernel.exec_engine)  # one refused during its read

    def _client(self) -> Any | None:
        try:
            return find_ib_exec_client(self._node)._client
        except (BrokerStateAdapterError, AttributeError):
            return None  # no IB client: the reconciler names that on its own path


def watched_reconciler(**kwargs: Any) -> BarFeedWatch:
    """Build the session's ``RuntimeReconciler`` from ``kwargs``, watched.

    A factory rather than a wrap at the call site, so the runner, at its size
    ceiling (story F13), changes by one name and gains no line.
    """
    kwargs["read_state"] = checked_read(kwargs["read_state"])
    return BarFeedWatch(RuntimeReconciler(**kwargs), kwargs["node"])
