"""A bar feed lost on reconnect is recorded, and stops the session (Story 5.9, AC #1, #2, #4).

Nautilus 1.221 fixed the defect this file was first written for (upstream #3002:
1.220's stored handle could not be called, so ``_resubscribe_all`` raised, logged
and carried on). What is left is ours: the adapter still swallows a resubscribe
that raises, and still only logs one IB refuses, so a session can sit connected
and hear no prices.

Three groups, the ``test_live_exec_position_reports`` shape. The *adapter* tests
drive the stock adapter on a real ``InteractiveBrokersClient`` (no socket: its
``_eclient`` is a spy) and pin what the watch depends on; each fails by name on
an upgrade that moves it. The *proofs* drive the same real client with the watch
installed. The *wiring* pins that the node builder's exec factory installs it on
the shared client.
"""

import ast
import asyncio
import inspect
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from ibapi.common import BarData
from nautilus_trader.adapters.interactive_brokers.client import (
    InteractiveBrokersClient,
    market_data,
)
from nautilus_trader.adapters.interactive_brokers.common import IBContract
from nautilus_trader.adapters.interactive_brokers.factories import (
    InteractiveBrokersLiveExecClientFactory as StockFactory,
)
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import TraderId
from structlog.testing import capture_logs

from src.core import live_bar_resubscribe, live_node_builder
from src.core.live_bar_resubscribe import (
    _STOCK_ATTRIBUTE,
    _STOCK_ERROR_ATTRIBUTE,
    EMITTED_BAR_FEED_EVENTS,
    ERROR_HANDLER_ATTRIBUTE,
    FAILURES_ATTRIBUTE,
    FARM_RECOVERY_GRACE_SECONDS,
    FARM_SETTLE_SECONDS,
    METHOD_ATTRIBUTE,
    RESUBSCRIBE_FAILED_EVENT,
    RESUBSCRIBE_MESSAGES_PER_SECOND,
    RESUBSCRIBED_EVENT,
    BarFeedLostError,
    BarFeedWatch,
    install_bar_resubscribe_watch,
)
from src.core.live_catch_up_gate import CATCH_UP_EVENT, CATCH_UP_ORDER_WITHHELD_EVENT
from src.core.live_exec_venue_order_id import UNPLACED_ATTRIBUTE, UnplacedFillError

pytestmark = pytest.mark.component

SOURCE = "_bmad-output/planning-artifacts/epics.md"
AC_5_9A = (
    "the reconnect path's bar resubscribe restores the subscription, one bars.resubscribed "
    "record names the bar type, and live bars resume"
)
AC_5_9B = (
    "a failed bar resubscribe is recorded once as bars.resubscribe_failed with the bar type and "
    "error type, and the session does not report a healthy, trading state while deaf"
)
AC_5_9D = (
    "a canary pinned against the adapter's own source goes red if the stored handle's shape or "
    "subscribe_historical_bars's signature changes"
)

BAR_TYPE = BarType.from_str("NVDA.NASDAQ-1-MINUTE-LAST-EXTERNAL")
FIVE_SECONDS = BarType.from_str("NVDA.NASDAQ-5-SECOND-LAST-EXTERNAL")
OTHER = BarType.from_str("NVDA.NASDAQ-5-MINUTE-LAST-EXTERNAL")
CONTRACT = IBContract(
    secType="STK", symbol="NVDA", exchange="SMART", primaryExchange="NASDAQ", currency="USD"
)
RAW_ACCOUNT = "DU0000000"
ADAPTER_SOURCE = Path(inspect.getfile(InteractiveBrokersClient.subscribe_historical_bars))


#: The real one: a test may stand in for the adapter's own.
_SLEEP = asyncio.sleep


class _Client:
    """A real ``InteractiveBrokersClient`` on its own loop, its socket a spy."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        clock = LiveClock()
        self.client = InteractiveBrokersClient(
            loop=self.loop,
            msgbus=MessageBus(trader_id=TraderId("PAPER-a1b2c3d4"), clock=clock),
            cache=Cache(),
            clock=clock,
            host="127.0.0.1",
            port=4002,
            client_id=10,
        )
        self.requests: list[dict] = []
        self.realtime: list[int] = []
        self.cancelled: list[int] = []
        self.client._is_client_ready.set()
        self.client._is_ib_connected.set()
        self.client._eclient = SimpleNamespace(
            isConnected=lambda: True,
            reqHistoricalData=lambda **kwargs: self.requests.append(kwargs),
            cancelHistoricalData=self.cancelled.append,
            reqMktDepth=None,
            reqRealTimeBars=lambda req_id, *args: self.realtime.append(req_id),
            cancelRealTimeBars=self.cancelled.append,
        )

    def run(self, coroutine):
        return self.loop.run_until_complete(coroutine)

    def subscribe(self, bar_type: BarType = BAR_TYPE) -> None:
        """The adapter's initial call, as ``data.py`` makes it."""
        self.run(
            self.client.subscribe_historical_bars(
                bar_type=bar_type,
                contract=CONTRACT,
                use_rth=True,
                handle_revised_bars=False,
                params={"start_ns": None},
            )
        )

    def resubscribe_all(self) -> None:
        self.run(self.client._resubscribe_all())

    def subscribe_five_seconds(self, bar_type: BarType = FIVE_SECONDS) -> None:
        """``data.py`` sends 5-second bars through IBKR's real-time request instead."""
        self.run(
            self.client.subscribe_realtime_bars(bar_type=bar_type, contract=CONTRACT, use_rth=True)
        )

    def ib_error(self, code: int, text: str = "refused", *, bar_type: BarType = BAR_TYPE) -> None:
        """IB's error callback for the bar subscription's request, as the
        adapter's reader dispatches it (``client/error.py``)."""
        req_id = self.client._subscriptions.get(name=str(bar_type)).req_id
        self.run(
            self.client.process_error(
                req_id=req_id, error_time=0, error_code=code, error_string=text
            )
        )

    def bar(self, date: int, *, bar_type: BarType = BAR_TYPE, close: float = 100.0) -> None:
        """An update of the minute starting at ``date``, as the adapter's reader takes it."""
        update = BarData()
        update.date = str(date)
        update.open = update.high = update.low = update.close = close
        self.run(self.client._process_bar_data(str(bar_type), update, handle_revised_bars=False))

    def turn(self) -> None:
        """Let every task that is ready finish."""

        async def _turns() -> None:
            for _ in range(5):
                await _SLEEP(0)

        self.run(_turns())

    def disconnect(self) -> None:
        """What ``_handle_disconnection`` does to the bar feed."""
        self.client._last_disconnection_ns = self.client._clock.timestamp_ns()
        self.run(self.client._clear_bar_tracking_state())

    def close(self) -> None:
        self.run(self.client._clear_bar_tracking_state())  # no timer outlives its loop
        self.loop.close()


@pytest.fixture
def ib():
    harness = _Client()
    yield harness
    harness.close()


def _events(logs, name):
    return [entry for entry in logs if entry["event"] == name]


def _no_account(logs) -> None:
    for entry in logs:
        assert RAW_ACCOUNT not in repr(entry), entry


class TestTheAdapter:
    """The stock adapter, driven and read for real."""

    @pytest.mark.acceptance_criterion("5.9d", AC_5_9D, SOURCE)
    def test_the_stock_resubscribe_reissues_the_history_request(self, ib):
        """Upstream #3002, fixed in 1.221: no patch of ours makes this work. Since 1.231
        under a new request id: the old one is dead after a gateway restart."""
        ib.subscribe()

        ib.resubscribe_all()

        first, again = ib.requests
        assert again["reqId"] != first["reqId"]
        assert ib.client._subscriptions.get(name=str(BAR_TYPE)).req_id == again["reqId"]
        assert again["keepUpToDate"] is True
        assert again["durationStr"] == first["durationStr"] == "18000 S"

    @pytest.mark.acceptance_criterion("5.9d", AC_5_9D, SOURCE)
    def test_the_stored_handle_carries_the_params_of_the_initial_call(self, ib):
        """The watch tells a resubscribe from a new subscription by that dict."""
        ib.subscribe()
        handle = ib.client._subscriptions.get(name=str(BAR_TYPE)).handle

        assert sorted(handle.keywords) == [
            "bar_type",
            "contract",
            "handle_revised_bars",
            "params",
            "use_rth",
        ]
        assert "first_start_ns" in handle.keywords["params"]

    def test_the_replay_filter_moves_to_the_last_disconnection(self, ib):
        """Why the watch puts the filter back: a second disconnection during one
        outage moves it past bars that were never delivered."""
        ib.subscribe()
        ib.client._last_disconnection_ns = ib.client._clock.timestamp_ns() + 1

        ib.resubscribe_all()

        [start] = ib.client._subscription_start_times.values()
        assert start == ib.client._last_disconnection_ns

    def test_subscribe_compares_the_method_it_was_handed_by_identity(self):
        """F4: an instance attribute wrapper is what ``_subscribe`` stores only
        because it looks ``self.subscribe_historical_bars`` up at call time."""
        source = ADAPTER_SOURCE.read_text()

        assert "if subscription_method == self.subscribe_historical_bars:" in source

    def test_resubscribe_all_swallows_a_failed_handle(self):
        """F6: why a failed resubscribe is invisible without this story."""
        source = inspect.getsource(InteractiveBrokersClient._resubscribe_all)

        assert "except Exception as e:" in source
        assert 'self._log.exception(f"Failed to resubscribe to {subscription}", e)' in source

    def test_a_replayed_bar_is_stamped_with_its_period_end(self, ib):
        """F8: a catch-up bar's ``ts_init`` is not its arrival, so only the wall
        clock at handling can recognise one (the gate's whole premise)."""
        bar = SimpleNamespace(date="1791830880")

        ts_init = ib.run(ib.client._ib_bar_to_ts_init(bar, BAR_TYPE))

        assert ts_init == (1_791_830_880 + 60) * 1_000_000_000
        source = inspect.getsource(InteractiveBrokersClient._process_bar_data)
        assert "ts_init = await self._ib_bar_to_ts_init(bar, bar_type)" in source

    def test_a_bar_is_stamped_ts_event_at_its_open(self, ib):
        """Code review P5: the gate computes a bar's close as ``ts_event +
        interval``, which holds only while IB's ``ts_event`` is the bar's open
        (measured live, P24 2026-10-13). An upgrade that stamps the close would
        give every bar one extra interval of grace, silently."""
        bar = SimpleNamespace(date="1791830880")

        ts_event = ib.run(ib.client._ib_bar_to_ts_event(bar, BAR_TYPE))

        assert ts_event == 1_791_830_880 * 1_000_000_000

    def test_a_subscription_error_reaches_the_handler_by_instance_lookup(self):
        """P9's premise: ``process_error`` looks ``_handle_subscription_error``
        up on the instance, and the adapter retries only these codes itself,
        logging any other as unknown and leaving the subscription dead."""
        dispatch = inspect.getsource(InteractiveBrokersClient.process_error)
        handler = inspect.getsource(InteractiveBrokersClient._handle_subscription_error)

        assert "await self._handle_subscription_error(req_id, error_code, error_string)" in dispatch
        assert "if error_code in [10189, 366, 102]:" in handler
        assert "elif error_code == 10182:" in handler
        assert 'f"Unknown subscription error: {error_code} for req_id {req_id}"' in handler


class TestTheWatchOnTheClient:
    @pytest.mark.acceptance_criterion("5.9a", AC_5_9A, SOURCE)
    def test_a_resubscribe_is_recorded_once(self, ib):
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()

        with capture_logs() as logs:
            ib.resubscribe_all()

        assert len(ib.requests) == 2
        [record] = _events(logs, RESUBSCRIBED_EVENT)
        assert record["bar_type"] == str(BAR_TYPE)
        assert record["log_level"] == "info"
        _no_account(logs)

    def test_every_later_reconnect_is_recorded_too(self, ib):
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()

        with capture_logs() as logs:
            ib.resubscribe_all()
            ib.resubscribe_all()

        assert len(ib.requests) == 3
        assert len(_events(logs, RESUBSCRIBED_EVENT)) == 2

    def test_a_second_initial_call_is_not_a_resubscribe(self, ib):
        """It brings its own ``params``; only the stored handle re-sends the first's."""
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()

        with capture_logs() as logs:
            ib.subscribe()

        assert _events(logs, RESUBSCRIBED_EVENT) == []

    def test_the_stored_handle_is_the_wrapper(self, ib):
        """``process_historical_data_update`` requires a ``partial`` with
        ``handle_revised_bars``."""
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()
        handle = ib.client._subscriptions.get(name=str(BAR_TYPE)).handle

        assert handle.func is getattr(ib.client, METHOD_ATTRIBUTE)
        assert handle.keywords["handle_revised_bars"] is False

    def test_a_bar_missed_before_a_second_disconnection_is_still_replayed(self, ib):
        """The filter stays at the first subscription's start; the last bar seen
        alone drops what was already delivered."""
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()
        [first_start] = ib.client._subscription_start_times.values()

        for _ in range(2):  # the feed drops again before the first replay arrives
            ib.client._last_disconnection_ns = ib.client._clock.timestamp_ns()
            ib.resubscribe_all()

        assert list(ib.client._subscription_start_times.values()) == [first_start]

    def test_the_last_bar_seen_survives_a_disconnection(self, ib):
        """The replay starts at the first subscription, so forgetting the last bar
        would hand the strategy the whole session again."""
        install_bar_resubscribe_watch(ib.client)
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()
        last = SimpleNamespace(date="1791830880")
        ib.client._bar_type_to_last_bar[str(BAR_TYPE)] = last

        ib.disconnect()
        ib.resubscribe_all()

        assert ib.client._bar_type_to_last_bar == {str(BAR_TYPE): last}
        replayed = SimpleNamespace(date="1791830820")  # the bar before it
        assert (
            ib.run(
                ib.client._process_bar_data(
                    bar_type_str=str(BAR_TYPE),
                    bar=replayed,
                    handle_revised_bars=False,
                    historical=True,
                )
            )
            is None
        )

    def test_the_stock_adapter_forgets_it(self, ib):
        """The canary: when this fails, ``_install_last_bar_memory`` can go."""
        ib.client._bar_type_to_last_bar[str(BAR_TYPE)] = SimpleNamespace(date="1791830880")

        ib.disconnect()

        assert ib.client._bar_type_to_last_bar == {}

    def test_the_initial_call_is_unchanged_and_silent(self, ib):
        install_bar_resubscribe_watch(ib.client)

        with capture_logs() as logs:
            ib.subscribe()

        assert len(ib.requests) == 1
        assert _events(logs, RESUBSCRIBED_EVENT) == []

    @pytest.mark.acceptance_criterion("5.9b", AC_5_9B, SOURCE)
    def test_a_failed_resubscribe_is_named_noted_and_re_raised(self, ib):
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()

        def _refuse(**kwargs):
            raise ConnectionResetError(f"socket closed for {RAW_ACCOUNT}")

        ib.client._eclient.reqHistoricalData = _refuse

        with capture_logs() as logs:
            ib.resubscribe_all()

        [record] = _events(logs, RESUBSCRIBE_FAILED_EVENT)
        assert record["bar_type"] == str(BAR_TYPE)
        assert record["error_type"] == "ConnectionResetError"
        assert record["log_level"] == "error"
        assert getattr(ib.client, FAILURES_ATTRIBUTE) == [(str(BAR_TYPE), "ConnectionResetError")]
        assert _events(logs, RESUBSCRIBED_EVENT) == []
        _no_account(logs)

    def test_a_failed_resubscribe_reaches_the_adapter_unchanged(self, ib):
        """D-B: re-raised, so the adapter's own ``Failed to resubscribe`` line
        is still written. ``_resubscribe_all`` swallows it either way, so this
        calls the stored handle directly: it is the only place a swallow by the
        shim would show."""
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()
        handle = ib.client._subscriptions.get(name=str(BAR_TYPE)).handle

        def _refuse(**kwargs):
            raise ConnectionResetError("socket closed")

        ib.client._eclient.reqHistoricalData = _refuse

        with pytest.raises(ConnectionResetError):
            ib.run(handle())

    def test_only_the_current_request_ids_are_remembered(self, ib):
        """A session runs for weeks, and every reconnect brings each feed a new id."""
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()
        ib.subscribe(OTHER)
        ib.subscribe_five_seconds()

        for _ in range(3):
            ib.resubscribe_all()

        current = {subscription.req_id for subscription in ib.client._subscriptions.get_all()}
        assert getattr(ib.client, live_bar_resubscribe._REISSUED_ATTRIBUTE) == current

    def test_a_clean_resubscribe_notes_no_failure(self, ib):
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()

        ib.resubscribe_all()

        assert getattr(ib.client, FAILURES_ATTRIBUTE) == []

    def test_installing_twice_wraps_once(self, ib):
        install_bar_resubscribe_watch(ib.client)
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()

        with capture_logs() as logs:
            ib.resubscribe_all()

        assert len(ib.requests) == 2
        assert len(_events(logs, RESUBSCRIBED_EVENT)) == 1
        stock = getattr(ib.client, _STOCK_ATTRIBUTE)
        assert stock.__func__ is InteractiveBrokersClient.subscribe_historical_bars
        stock_handler = getattr(ib.client, _STOCK_ERROR_ATTRIBUTE)
        assert stock_handler.__func__ is InteractiveBrokersClient._handle_subscription_error

    def test_a_client_without_the_method_is_loud_at_build_time(self):
        with pytest.raises(AttributeError):
            install_bar_resubscribe_watch(SimpleNamespace())


class TestAnIbRefusalOfTheResubscribe:
    """Code review P9 (DN1, Allay 2026-10-13). IB refuses a history request
    through its error callback, not by a raise, so ``bars.resubscribed`` (the
    request was re-issued) can be followed by a refusal the adapter only logs.
    An error on a re-issued request that the adapter does not answer itself is
    a lost bar feed (R2)."""

    def _resubscribed(self, ib) -> None:
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()
        ib.resubscribe_all()

    @pytest.mark.acceptance_criterion("5.9b", AC_5_9B, SOURCE)
    def test_a_refusal_after_the_resubscribe_is_a_lost_feed(self, ib):
        self._resubscribed(ib)

        with capture_logs() as logs:
            ib.ib_error(162, f"Historical Market Data Service error message: {RAW_ACCOUNT}")

        [record] = _events(logs, RESUBSCRIBE_FAILED_EVENT)
        assert record["bar_type"] == str(BAR_TYPE)
        assert record["error_type"] == "ib_error"
        assert record["error_code"] == 162
        assert record["log_level"] == "error"
        assert getattr(ib.client, FAILURES_ATTRIBUTE) == [(str(BAR_TYPE), "IB error 162")]
        _no_account(logs)

    def test_an_error_on_the_replaced_request_is_not_a_lost_feed(self, ib):
        """The resubscribe opens a new request; the old one's late answer is noise."""
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()
        old = ib.client._subscriptions.get(name=str(BAR_TYPE)).req_id
        ib.resubscribe_all()

        ib.run(
            ib.client.process_error(
                req_id=old, error_time=0, error_code=162, error_string="cancelled"
            )
        )

        assert getattr(ib.client, FAILURES_ATTRIBUTE) == []

    def test_the_watch_stops_on_it(self, ib):
        self._resubscribed(ib)
        ib.ib_error(162)
        inner = _SpyReconciler()
        watch = BarFeedWatch(inner, _node_with_ib_client(ib.client))

        with pytest.raises(BarFeedLostError) as caught:
            asyncio.run(watch.on_tick())

        assert inner.ticks == 0
        assert "IB error 162" in str(caught.value)

    def test_an_error_before_any_reconnect_is_the_adapters_alone(self, ib):
        install_bar_resubscribe_watch(ib.client)
        ib.subscribe()

        with capture_logs() as logs:
            ib.ib_error(162)

        assert getattr(ib.client, FAILURES_ATTRIBUTE) == []
        assert _events(logs, RESUBSCRIBE_FAILED_EVENT) == []

    @pytest.mark.parametrize("code", [10182, 10167, 2104])
    def test_a_code_the_adapter_answers_or_a_warning_is_no_failure(self, ib, code):
        """10182 (disconnected) is resubscribed when the data farm is back;
        warnings (``WARNING_CODES``, 2100-2199) refuse nothing."""
        self._resubscribed(ib)

        ib.ib_error(code)

        assert getattr(ib.client, FAILURES_ATTRIBUTE) == []

    def test_the_adapter_still_handles_the_error_itself(self, ib):
        """Delegated unchanged: the stock 10182 branch still marks the data farm
        down, so the adapter's own recovery is untouched. It keeps the socket, and
        so the order channel, which 1.221 dropped."""
        self._resubscribed(ib)
        ib.client._is_ib_connected.set()

        ib.ib_error(10182)

        assert ib.client._data_farm_degraded_since_ns is not None
        assert ib.client._is_ib_connected.is_set()

    def test_the_handler_is_the_instance_attribute(self, ib):
        install_bar_resubscribe_watch(ib.client)

        assert ERROR_HANDLER_ATTRIBUTE in vars(ib.client)


class TestTheRecordNames:
    def test_the_pinned_names_are_exactly_these(self):
        assert set(EMITTED_BAR_FEED_EVENTS) == {
            RESUBSCRIBED_EVENT,
            RESUBSCRIBE_FAILED_EVENT,
            CATCH_UP_EVENT,
            CATCH_UP_ORDER_WITHHELD_EVENT,
        }
        assert len(EMITTED_BAR_FEED_EVENTS) == 4


class TestWiring:
    def test_the_exec_factory_installs_it_on_the_shared_client(self, monkeypatch):
        """D-A: data and exec share one ``InteractiveBrokersClient`` (F12), so
        the exec factory's ``create`` installs it there, beside the exec
        shims, inside ``node.build()`` and before any ``subscribe_bars``."""
        installed = []
        shared = SimpleNamespace(subscribe_historical_bars=lambda **kwargs: None)
        exec_client = SimpleNamespace(_client=shared)
        monkeypatch.setattr(StockFactory, "create", staticmethod(lambda **kwargs: exec_client))
        monkeypatch.setattr(
            live_node_builder, "install_position_report_suppression", lambda client: None
        )
        monkeypatch.setattr(
            live_node_builder, "install_fill_report_suppression", lambda client: None
        )
        monkeypatch.setattr(
            live_node_builder, "install_unresolved_holding_tolerance", lambda client: None
        )
        monkeypatch.setattr(
            live_node_builder, "install_contract_lookup_deadline", lambda client: None
        )
        monkeypatch.setattr(live_node_builder, "install_fixed_client_id", lambda client: None)
        monkeypatch.setattr(live_node_builder, "install_parent_order_id", lambda *args: None)
        monkeypatch.setattr(live_node_builder, "install_order_fill_price", lambda client: None)
        monkeypatch.setattr(
            live_node_builder, "install_execution_order_number", lambda client: None
        )
        monkeypatch.setattr(live_node_builder, "install_bar_resubscribe_watch", installed.append)

        built = live_node_builder.InteractiveBrokersLiveExecClientFactory.create(
            cache=SimpleNamespace(set_specific_venue=lambda venue: None)
        )

        assert built is exec_client
        assert installed == [shared]

    def test_data_and_exec_resolve_to_the_one_client_the_shim_patches(self):
        """Code review P7: D-A's premise. ``get_cached_ib_client`` keys on
        ``(host, port, client_id)`` (``factories.py``), and a dockerized gateway
        replaces host and port. Were the two configs ever to resolve to
        different keys, the data client would keep the stock method (a lost feed
        unnoticed) and ``BarFeedWatch`` would read the exec client's empty failures."""
        from nautilus_trader.adapters.interactive_brokers.common import IB

        from src.core.live_node_builder import build_trading_node_config
        from tests.component.core.test_live_node_builder import _settings

        config = build_trading_node_config(_settings(), trader_id="PAPER-a1b2c3d4")
        data, execution = config.data_clients[IB], config.exec_clients[IB]

        def key(client):
            return (client.ibg_host, client.ibg_port, client.ibg_client_id)

        assert key(data) == key(execution)
        assert data.dockerized_gateway is None and execution.dockerized_gateway is None
        assert execution.fetch_all_open_orders is False


_LOG_METHODS = {"debug", "info", "warning", "error", "exception"}


def _record_names_in_code() -> set[str]:
    """Every record name a log call in the two modules passes, read off the AST
    — catches a name emitted but never added to the tuple. Any namespace, and
    an ``event=`` keyword too (code review P3): a record outside ``bars.*``
    must not escape the pin and the NFR26 scan."""
    from src.core import live_catch_up_gate

    names: set[str] = set()
    for module in (live_bar_resubscribe, live_catch_up_gate):
        tree = ast.parse(Path(inspect.getfile(module)).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LOG_METHODS
            ):
                continue
            events = [kw.value for kw in node.keywords if kw.arg == "event"]
            for argument in node.args[:1] + events:
                names.add(_record_name(module, argument))
    return names


def _record_name(module, argument: ast.expr) -> str:
    """The string a log call's event argument names; loud when it is not one."""
    if isinstance(argument, ast.Name):
        value = getattr(module, argument.id, None)
    elif isinstance(argument, ast.Constant):
        value = argument.value
    else:
        value = None
    assert isinstance(value, str), f"unreadable record name in {module.__name__}"
    return value


def _drive_every_record() -> list[dict]:
    """Every path that emits a pinned record.

    The account is on hand only where a third party could put it there: the
    raised exception's message and IB's refusal text, both of which the shim
    must never copy, so the scan can fail for ``bars.resubscribe_failed``. The
    other three take no account-bearing input at all (a bar type, timestamps, a
    count); for them the scan is a regression guard, not a probe (code review
    P4)."""
    import structlog

    from src.core.live_catch_up_gate import CatchUpGate

    harness = _Client()
    try:
        with capture_logs() as logs:
            install_bar_resubscribe_watch(harness.client)
            harness.subscribe()
            harness.resubscribe_all()

            def _refuse(**kwargs):
                raise ConnectionResetError(f"socket closed for {RAW_ACCOUNT}")

            harness.client._eclient.reqHistoricalData = _refuse
            harness.resubscribe_all()
            harness.ib_error(162, f"Historical Market Data Service error: {RAW_ACCOUNT}")

            now = [0]
            gate = CatchUpGate(
                SimpleNamespace(submission_withheld=False),
                clock=lambda: now[0],
                log=structlog.get_logger("test").bind(session_id="s-1"),
            )
            minute = 60_000_000_000
            stale = SimpleNamespace(bar_type=BAR_TYPE, ts_event=0)
            now[0] = 10 * minute
            gate.note_bar(stale)
            assert gate.submission_withheld is True
            fresh = SimpleNamespace(bar_type=BAR_TYPE, ts_event=9 * minute)
            gate.note_bar(fresh)
    finally:
        harness.close()
    return logs


class TestEveryEmittedRecordIsPinned:
    """CLAUDE.md, membership-pinned lists: pinned against the code both ways."""

    def test_no_record_is_emitted_that_the_tuple_does_not_name(self):
        assert _record_names_in_code() == set(EMITTED_BAR_FEED_EVENTS)

    def test_every_named_record_is_actually_emitted(self):
        emitted = {entry["event"] for entry in _drive_every_record()}

        assert set(EMITTED_BAR_FEED_EVENTS) <= emitted

    @pytest.mark.parametrize("record_name", EMITTED_BAR_FEED_EVENTS)
    def test_nfr26_no_record_carries_the_account(self, record_name):
        records = [e for e in _drive_every_record() if e["event"] == record_name]

        assert records, f"{record_name} was not emitted by the scenario"
        for record in records:
            assert RAW_ACCOUNT not in repr(record), record


class _SpyReconciler:
    def __init__(self) -> None:
        self.ticks = 0
        self.withheld = object()

    async def on_tick(self) -> None:
        self.ticks += 1


def _node_with_ib_client(ib_client) -> SimpleNamespace:
    """What ``find_ib_exec_client`` walks: ``kernel.exec_engine._clients``."""
    exec_client = SimpleNamespace(_client=ib_client)
    engine = SimpleNamespace(_clients={"INTERACTIVE_BROKERS": exec_client})
    return SimpleNamespace(kernel=SimpleNamespace(exec_engine=engine))


class TestTheWatch:
    """PO ruling R2: checked **before** the reconciler, so a clean reconnect
    cycle can never re-grant trading to a session that cannot hear a price."""

    @pytest.mark.acceptance_criterion("5.9b", AC_5_9B, SOURCE)
    def test_a_noted_failure_stops_before_the_reconciler_runs(self):
        inner = _SpyReconciler()
        failed = SimpleNamespace(**{FAILURES_ATTRIBUTE: [(str(BAR_TYPE), "TypeError")]})
        watch = BarFeedWatch(inner, _node_with_ib_client(failed))

        with pytest.raises(BarFeedLostError) as caught:
            asyncio.run(watch.on_tick())

        assert inner.ticks == 0
        assert str(BAR_TYPE) in str(caught.value) and "TypeError" in str(caught.value)

    def test_a_fill_no_order_could_be_proved_to_own_stops_before_the_reconciler_runs(self):
        """The reconciler would hand the shares to a synthetic owner and cancel the order."""
        inner = _SpyReconciler()
        node = _node_with_ib_client(SimpleNamespace(**{FAILURES_ATTRIBUTE: []}))
        setattr(node.kernel.exec_engine, UNPLACED_ATTRIBUTE, ["O-1"])

        with pytest.raises(UnplacedFillError, match="O-1"):
            asyncio.run(BarFeedWatch(inner, node).on_tick())

        assert inner.ticks == 0

    def test_no_failure_runs_the_reconciler(self):
        inner = _SpyReconciler()
        healthy = SimpleNamespace(**{FAILURES_ATTRIBUTE: []})
        watch = BarFeedWatch(inner, _node_with_ib_client(healthy))

        asyncio.run(watch.on_tick())

        assert inner.ticks == 1

    def test_a_node_without_an_ib_client_runs_the_reconciler(self):
        inner = _SpyReconciler()
        watch = BarFeedWatch(inner, SimpleNamespace(kernel=SimpleNamespace(exec_engine=object())))

        asyncio.run(watch.on_tick())

        assert inner.ticks == 1

    def test_the_withheld_ledger_passes_through(self):
        """The steady state reads ``reconciler.withheld`` (Story 5.8's ledger)."""
        inner = _SpyReconciler()
        watch = BarFeedWatch(inner, SimpleNamespace())

        assert watch.withheld is inner.withheld


class TestAFeedTheDataFarmDropped:
    """``10182``: since 1.231 the adapter keeps the socket and waits for the farm's
    "OK". When that never comes, the feed would stay dead without a word."""

    @pytest.fixture
    def dropped(self, ib, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(live_bar_resubscribe.time, "monotonic", lambda: now[0])
        install_bar_resubscribe_watch(ib.client)
        ib.client._is_client_ready.set()
        ib.subscribe()
        ib.ib_error(10182)
        watch = BarFeedWatch(_SpyReconciler(), _node_with_ib_client(ib.client))
        return SimpleNamespace(ib=ib, now=now, tick=lambda: ib.run(watch.on_tick()))

    @pytest.mark.parametrize("updates", [1, 3])
    @pytest.mark.parametrize("outage", ["farm", "socket"])
    def test_the_unfinished_bar_is_not_published(self, ib, monkeypatch, outage, updates):
        """The adapter publishes the bar being built 61 s after its last update, and 1.231
        no longer stops that clock on a farm drop: a strategy would trade on part of a
        minute's prices. It loses track of the clock after a second update, too."""
        published, due = [], asyncio.Event()
        install_bar_resubscribe_watch(ib.client)

        async def _publish(bar_type, **kwargs):
            published.append(bar_type)

        async def _a_minute_passes(seconds: float) -> None:
            await due.wait()

        ib.client._ib_bar_to_nautilus_bar = _publish
        monkeypatch.setattr(market_data.asyncio, "sleep", _a_minute_passes)
        other = BarType.from_str("AAPL.NASDAQ-1-MINUTE-LAST-EXTERNAL")
        for bar_type in (BAR_TYPE, other):
            ib.subscribe(bar_type)
            for _ in range(updates):
                ib.bar(1_798_000_000, bar_type=bar_type)

        if outage == "farm":
            ib.ib_error(10182)
        else:
            ib.disconnect()
        due.set()
        ib.turn()

        assert BAR_TYPE not in published
        assert (other in published) is (outage == "farm"), "another feed is still live"

    @pytest.mark.parametrize("outage", ["farm", "socket"])
    def test_the_replay_publishes_the_whole_bar_once(self, ib, monkeypatch, outage):
        closes, due = [], asyncio.Event()
        install_bar_resubscribe_watch(ib.client)

        async def _publish(bar, **kwargs):
            closes.append(bar.close)

        async def _a_minute_passes(seconds: float) -> None:
            await due.wait()

        ib.client._ib_bar_to_nautilus_bar = _publish
        monkeypatch.setattr(market_data.asyncio, "sleep", _a_minute_passes)
        ib.subscribe()
        ib.bar(1_798_000_000, close=100.0)
        ib.bar(1_798_000_000, close=101.0)
        if outage == "farm":
            ib.ib_error(10182)
        else:
            ib.disconnect()

        ib.bar(1_798_000_000, close=105.0)
        ib.bar(1_798_000_060, close=106.0)
        assert closes == [105.0], "the replayed minute, when the next one starts"

        due.set()
        ib.turn()
        assert closes == [105.0, 106.0]

    def test_the_adapter_is_given_its_time_first(self, dropped):
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS - 1

        dropped.tick()

        assert len(dropped.ib.requests) == 1

    def test_past_the_grace_the_bars_are_asked_for_again(self, dropped):
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS

        with capture_logs() as logs:
            dropped.tick()
            dropped.tick()

        assert len(dropped.ib.requests) == 2, "once, not on every tick"
        assert len(_events(logs, RESUBSCRIBED_EVENT)) == 1

    def test_a_refusal_of_that_request_stops_the_session(self, dropped):
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS
        dropped.tick()

        dropped.ib.ib_error(162)

        with pytest.raises(BarFeedLostError):
            dropped.tick()

    def test_the_adapters_own_recovery_stops_the_clock(self, dropped):
        dropped.ib.run(dropped.ib.client._resubscribe_after_farm_recovery())
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS

        dropped.tick()

        assert len(dropped.ib.requests) == 2, "the farm's OK did it; ours adds nothing"

    def test_a_second_drop_after_the_farms_ok_does_not_restart_the_clock(self, dropped):
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS - 10
        dropped.ib.run(dropped.ib.client._resubscribe_after_farm_recovery())
        dropped.ib.ib_error(10182)
        dropped.now[0] += 10

        dropped.tick()

        assert len(dropped.ib.requests) == 3

    def test_another_10182_to_our_own_request_stops_the_session(self, dropped):
        """Otherwise a farm that stays down would be asked every ten minutes, for ever."""
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS
        dropped.tick()

        with capture_logs() as logs:
            dropped.ib.ib_error(10182)

        assert [e["error_code"] for e in _events(logs, RESUBSCRIBE_FAILED_EVENT)] == [10182]
        with pytest.raises(BarFeedLostError, match="10182"):
            dropped.tick()

    def test_a_drop_long_after_a_recovery_is_a_new_one(self, dropped):
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS
        dropped.tick()
        dropped.now[0] += FARM_SETTLE_SECONDS

        dropped.ib.ib_error(10182)
        dropped.tick()

        assert getattr(dropped.ib.client, FAILURES_ATTRIBUTE) == []
        assert len(dropped.ib.requests) == 2, "its own grace has only begun"

    def test_a_settled_outage_stays_over_when_the_feed_is_asked_for_again(self, dropped):
        """The farm's OK can repeat the request before a tick has cleared the outage."""
        ib = dropped.ib
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS
        dropped.tick()
        dropped.now[0] += FARM_SETTLE_SECONDS
        ib.run(ib.client._resubscribe_after_farm_recovery())

        ib.ib_error(10182)
        dropped.tick()

        assert getattr(ib.client, FAILURES_ATTRIBUTE) == [], "a new outage, with its own grace"

    def test_only_the_dropped_feed_is_asked_for_again(self, dropped):
        ib = dropped.ib
        ib.subscribe(OTHER)
        req_ids = {b: ib.client._subscriptions.get(name=str(b)).req_id for b in (BAR_TYPE, OTHER)}
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS

        dropped.tick()

        assert len(ib.requests) == 3
        assert ib.cancelled == [req_ids[BAR_TYPE]]
        assert ib.client._subscriptions.get(name=str(OTHER)).req_id == req_ids[OTHER]

    def test_the_farms_ok_leaves_no_old_request_streaming(self, dropped):
        ib = dropped.ib
        ib.subscribe(OTHER)
        old = [subscription.req_id for subscription in ib.client._subscriptions.get_all()]

        ib.run(ib.client._resubscribe_after_farm_recovery())

        assert sorted(ib.cancelled) == sorted(old)

    def test_nothing_is_asked_while_the_socket_is_down(self, dropped):
        dropped.ib.client._is_client_ready.clear()
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS

        dropped.tick()

        assert len(dropped.ib.requests) == 1

    def test_a_feed_unsubscribed_meanwhile_is_forgotten(self, dropped):
        client = dropped.ib.client
        client._subscriptions.remove(name=str(BAR_TYPE))
        dropped.now[0] += FARM_RECOVERY_GRACE_SECONDS

        dropped.tick()

        assert len(dropped.ib.requests) == 1

    def test_five_second_bars_are_watched_too(self, ib, monkeypatch):
        """They are a different IBKR request, which the adapter re-sends itself."""
        now = [1000.0]
        monkeypatch.setattr(live_bar_resubscribe.time, "monotonic", lambda: now[0])
        install_bar_resubscribe_watch(ib.client)
        ib.client._is_client_ready.set()
        ib.subscribe_five_seconds()
        watch = BarFeedWatch(_SpyReconciler(), _node_with_ib_client(ib.client))
        ib.ib_error(10182, bar_type=FIVE_SECONDS)
        now[0] += FARM_RECOVERY_GRACE_SECONDS

        ib.run(watch.on_tick())

        req_id = ib.client._subscriptions.get(name=str(FIVE_SECONDS)).req_id
        assert (ib.realtime, ib.cancelled) == ([req_id, req_id], [req_id])
        ib.ib_error(10182, bar_type=FIVE_SECONDS)
        with pytest.raises(BarFeedLostError, match="5-SECOND"):
            ib.run(watch.on_tick())

    @pytest.fixture
    def five_seconds(self, ib, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(live_bar_resubscribe.time, "monotonic", lambda: now[0])
        install_bar_resubscribe_watch(ib.client)
        ib.client._is_client_ready.set()
        ib.subscribe_five_seconds()
        watch = BarFeedWatch(_SpyReconciler(), _node_with_ib_client(ib.client))
        return SimpleNamespace(ib=ib, now=now, tick=lambda: ib.run(watch.on_tick()))

    def test_the_farms_ok_restores_five_second_bars(self, five_seconds):
        """The adapter repeats the request itself, past any wrapper but the socket's."""
        ib = five_seconds.ib
        ib.ib_error(10182, bar_type=FIVE_SECONDS)

        with capture_logs() as logs:
            ib.run(ib.client._resubscribe_after_farm_recovery())
        five_seconds.now[0] += FARM_RECOVERY_GRACE_SECONDS
        five_seconds.tick()

        assert (len(ib.realtime), len(ib.cancelled)) == (2, 1), "a healthy feed is left alone"
        assert len(_events(logs, RESUBSCRIBED_EVENT)) == 1

    def test_a_refusal_after_the_farms_ok_stops_the_session(self, five_seconds):
        ib = five_seconds.ib
        ib.ib_error(10182, bar_type=FIVE_SECONDS)
        ib.run(ib.client._resubscribe_after_farm_recovery())

        ib.ib_error(300, "Can't find EId", bar_type=FIVE_SECONDS)
        five_seconds.tick()
        ib.ib_error(420, bar_type=FIVE_SECONDS)

        with pytest.raises(BarFeedLostError, match="420"):
            five_seconds.tick()

    def test_a_failed_repeat_of_five_second_bars_stops_the_session(self, five_seconds):
        ib = five_seconds.ib

        def _refuse(*args):
            raise OSError("socket")

        ib.realtime = SimpleNamespace(append=_refuse)
        ib.ib_error(10182, bar_type=FIVE_SECONDS)
        ib.run(ib.client._resubscribe_after_farm_recovery())

        with pytest.raises(BarFeedLostError, match="OSError"):
            five_seconds.tick()

    def test_the_first_request_for_five_second_bars_is_no_resubscribe(self, ib):
        install_bar_resubscribe_watch(ib.client)

        with capture_logs() as logs:
            ib.subscribe_five_seconds()

        assert (len(ib.realtime), ib.cancelled) == (1, [])
        assert _events(logs, RESUBSCRIBED_EVENT) == []

    def test_the_grace_outlasts_a_farm_restart(self):
        assert FARM_RECOVERY_GRACE_SECONDS >= 300


class _Outage:
    """Many feeds dropped by one farm outage, on a clock that only moves when told to.

    ``sent`` is every cancel and request that reached the socket, with its time.
    """

    def __init__(self, ib, monkeypatch, *, feeds: int = 26, realtime: bool = False) -> None:
        self.ib, self.now, self.sent = ib, 1000.0, []
        self.waited: list[float] = []
        self.on_wait = lambda: None
        self.broken: str | None = None
        step = "5-SECOND" if realtime else "1-MINUTE"
        self.bar_types = [
            BarType.from_str(f"S{n}.NASDAQ-{step}-LAST-EXTERNAL") for n in range(feeds)
        ]
        socket = ib.client._eclient
        socket.reqHistoricalData = lambda **kwargs: self._send("request", kwargs["reqId"])
        socket.reqRealTimeBars = lambda req_id, *args: self._send("request", req_id)
        socket.cancelHistoricalData = socket.cancelRealTimeBars = lambda r: self._send("cancel", r)
        monkeypatch.setattr(live_bar_resubscribe.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(live_bar_resubscribe.time, "sleep", self._wait)
        monkeypatch.setattr(live_bar_resubscribe.asyncio, "sleep", self._wait_async)
        install_bar_resubscribe_watch(ib.client)
        for bar_type in self.bar_types:
            if realtime:
                ib.subscribe_five_seconds(bar_type)
            else:
                ib.subscribe(bar_type)
        self.now += 60.0
        self.sent.clear()
        for bar_type in self.bar_types:
            ib.ib_error(10182, bar_type=bar_type)
        self.inner = _SpyReconciler()
        self.watch = BarFeedWatch(self.inner, _node_with_ib_client(ib.client))

    def _send(self, kind: str, req_id: int) -> None:
        assert self.ib.client._is_ib_connected.is_set(), "sent while IBKR was unreachable"
        if kind == self.broken:
            raise OSError("the socket broke")
        self.sent.append((self.now, kind, req_id))

    def _wait(self, seconds: float) -> None:
        assert seconds > 0
        self.waited.append(seconds)
        self.now += seconds
        self.on_wait()

    async def _wait_async(self, seconds: float) -> None:
        if seconds > 0:  # the loop's own turns are not waits
            self._wait(seconds)
        await _SLEEP(0)

    def tick(self) -> None:
        self.ib.run(self.watch.on_tick())

    def farm_ok(self) -> None:
        self.ib.run(self.ib.client._resubscribe_after_farm_recovery())

    def busiest_second(self) -> int:
        times = [at for at, *_ in self.sent]
        return max(sum(start <= at < start + 1.0 for at in times) for start in times)

    def req_ids(self) -> list[int]:
        subscriptions = self.ib.client._subscriptions
        return [subscriptions.get(name=str(each)).req_id for each in self.bar_types]

    def of(self, kind: str) -> list[int]:
        return [req_id for _, each, req_id in self.sent if each == kind]


class TestManyFeedsDroppedAtOnce:
    """IBKR takes 50 messages a second on one connection and drops a client that keeps
    sending more; restoring one feed is two, its cancel and its request."""

    @pytest.fixture
    def outage(self, ib, monkeypatch):
        return lambda **kwargs: _Outage(ib, monkeypatch, **kwargs)

    def test_the_limit_leaves_room_for_orders(self):
        assert RESUBSCRIBE_MESSAGES_PER_SECOND <= 25

    def test_our_own_recovery_is_spread_over_ticks_and_blocks_none(self, outage):
        down = outage()
        old = down.req_ids()
        down.now += FARM_RECOVERY_GRACE_SECONDS

        for tick in range(1, 4):
            down.tick()
            assert down.inner.ticks == tick, "the reconciler runs on every tick"
            down.now += 30.0

        assert down.waited == []
        assert down.busiest_second() <= RESUBSCRIBE_MESSAGES_PER_SECOND
        assert sorted(down.of("cancel")) == sorted(old)
        assert sorted(down.of("request")) == sorted(down.req_ids()), "every feed, once"
        assert not set(old) & set(down.req_ids())

        down.now += FARM_SETTLE_SECONDS
        down.tick()
        assert getattr(down.ib.client, live_bar_resubscribe._FARM_DROPPED_ATTRIBUTE) == {}
        assert len(down.sent) == 2 * len(old), "restored, and left alone"

    def test_ticks_that_come_faster_share_the_same_limit(self, outage):
        down = outage()
        down.now += FARM_RECOVERY_GRACE_SECONDS

        for _ in range(40):
            down.tick()
            down.now += 0.1

        assert down.busiest_second() <= RESUBSCRIBE_MESSAGES_PER_SECOND
        assert sorted(down.of("request")) == sorted(down.req_ids())

    @pytest.mark.parametrize("realtime", [False, True], ids=["1 minute", "5 seconds"])
    def test_the_farms_ok_is_spread_out_too(self, outage, realtime):
        """The adapter asks for every feed in one go, and the wrapper adds the cancels."""
        down = outage(realtime=realtime)
        old = down.req_ids()

        down.farm_ok()

        assert down.busiest_second() <= RESUBSCRIBE_MESSAGES_PER_SECOND
        assert sum(down.waited) < 5.0
        assert sorted(down.of("cancel")) == sorted(old)
        assert sorted(down.of("request")) == sorted(down.req_ids())

    def test_a_tick_during_the_adapters_recovery_adds_nothing(self, outage):
        down = outage()
        down.now += FARM_RECOVERY_GRACE_SECONDS
        down.ib.client._data_farm_resubscription_task = SimpleNamespace(done=lambda: False)

        down.tick()

        assert (down.sent, down.inner.ticks) == ([], 1)

    def test_a_feed_unsubscribed_while_it_waits_its_turn_stays_so(self, outage):
        down = outage()
        gone = down.bar_types[-1]
        down.on_wait = lambda: down.ib.client._subscriptions.remove(name=str(gone))

        down.farm_ok()

        assert down.ib.client._subscriptions.get(name=str(gone)) is None
        assert len(down.of("request")) == len(down.bar_types) - 1

    @pytest.mark.parametrize("realtime", [False, True], ids=["1 minute", "5 seconds"])
    def test_a_connection_lost_meanwhile_is_left_to_the_reconnect(self, outage, realtime):
        """A request to a dead socket is refused, which would stop the session; the
        adapter asks for every feed again once it is back."""
        down = outage(realtime=realtime)
        down.on_wait = lambda: setattr(down.ib.client._eclient, "isConnected", lambda: False)

        down.farm_ok()

        assert 0 < len(down.of("request")) < len(down.bar_types)
        assert getattr(down.ib.client, FAILURES_ATTRIBUTE) == []
        down.ib.client._eclient.isConnected = lambda: True
        down.on_wait = lambda: None
        down.ib.resubscribe_all()
        assert set(down.req_ids()) <= set(down.of("request"))

    @pytest.mark.parametrize("code", [102, 366, 10189])
    @pytest.mark.parametrize("realtime", [False, True], ids=["1 minute", "5 seconds"])
    def test_the_adapters_own_retries_take_their_turn(self, outage, realtime, code):
        """It answers these codes itself, with a cancel and a request for each feed at once."""
        down = outage(realtime=realtime)
        old = down.req_ids()

        for bar_type in down.bar_types:
            down.ib.ib_error(code, bar_type=bar_type)
        for _ in range(20):
            down.ib.turn()

        assert down.busiest_second() <= RESUBSCRIBE_MESSAGES_PER_SECOND
        assert sorted(down.of("cancel")) == sorted(old), "each old request, once"
        assert sorted(down.of("request")) == sorted(down.req_ids())
        assert getattr(down.ib.client, FAILURES_ATTRIBUTE) == []

    @pytest.mark.parametrize("realtime", [False, True], ids=["1 minute", "5 seconds"])
    def test_a_retry_with_no_outage_still_cancels_the_old_request(self, outage, realtime):
        down = outage(feeds=1, realtime=realtime)
        getattr(down.ib.client, live_bar_resubscribe._FARM_DROPPED_ATTRIBUTE).clear()
        down.ib.client._data_farm_degraded_since_ns = None
        old = down.req_ids()

        down.ib.ib_error(102, bar_type=down.bar_types[0])
        down.ib.turn()

        assert (down.of("cancel"), down.of("request")) == (old, down.req_ids())

    @pytest.mark.parametrize("realtime", [False, True], ids=["1 minute", "5 seconds"])
    def test_a_retry_for_a_lost_connection_sends_nothing(self, outage, realtime):
        down = outage(feeds=1, realtime=realtime)
        down.ib.client._eclient.isConnected = lambda: False

        down.ib.ib_error(102, bar_type=down.bar_types[0])
        down.ib.turn()

        assert down.sent == []

    def test_room_is_taken_for_a_feeds_two_messages_at_once(self, monkeypatch):
        """The adapter repeats 5-second requests in a worker thread while a retry runs on
        the loop: a cancel sent there must already count its request."""
        monkeypatch.setattr(live_bar_resubscribe.time, "monotonic", lambda: 1000.0)
        pace = live_bar_resubscribe._Pace()

        with ThreadPoolExecutor(max_workers=4) as threads:
            waits = list(threads.map(lambda _: pace.take(), range(40)))

        assert waits.count(0.0) * 2 == RESUBSCRIBE_MESSAGES_PER_SECOND
        assert set(waits) == {0.0, 1.0}

    def test_a_retry_does_not_wait_between_its_cancel_and_its_request(self, outage):
        """IBKR answers the cancel with ``162``; on a request still registered, and asked
        for again before, that reads as a lost feed."""
        down = outage()
        down.farm_ok()
        down.now += 60.0
        down.sent.clear()
        down.waited.clear()
        getattr(down.ib.client, live_bar_resubscribe._FARM_DROPPED_ATTRIBUTE).clear()
        registered = down.ib.client._subscriptions
        half_done: list[int] = []
        down.on_wait = lambda: half_done.extend(
            req_id for req_id in down.of("cancel") if registered.get(req_id=req_id)
        )

        for bar_type in down.bar_types:
            down.ib.ib_error(102, bar_type=bar_type)
        for _ in range(20):
            down.ib.turn()

        assert down.waited and half_done == []
        assert sorted(down.of("request")) == sorted(down.req_ids())
        assert down.busiest_second() <= RESUBSCRIBE_MESSAGES_PER_SECOND

    def _lose_ibkr(self, down, *, for_waits: int | None) -> None:
        """A ``1100``: IBKR is unreachable while the socket to the Gateway stays up. Either
        a ``1102`` ends it, or the adapter's watchdog degrades the client."""
        client, waits = down.ib.client, []

        def _on_wait() -> None:
            waits.append(down.now)
            if len(waits) == 1:
                client._is_ib_connected.clear()
            elif for_waits is None:
                client._is_client_ready.clear()
            elif len(waits) == 1 + for_waits:
                client._is_ib_connected.set()

        down.on_wait = _on_wait

    @pytest.mark.parametrize("retried", [False, True], ids=["farm ok", "retry"])
    @pytest.mark.parametrize("realtime", [False, True], ids=["1 minute", "5 seconds"])
    @pytest.mark.parametrize("back", [True, False], ids=["1102", "reconnect"])
    def test_ibkr_unreachable_meanwhile_sends_nothing_and_loses_no_feed(
        self, outage, retried, realtime, back
    ):
        """If it comes back before the watchdog looks, no reconnect asks for the rest."""
        down = outage(realtime=realtime)
        self._lose_ibkr(down, for_waits=1 if back else None)

        if retried:
            for bar_type in down.bar_types:
                down.ib.ib_error(102, bar_type=bar_type)
            for _ in range(40):
                down.ib.turn()
        else:
            down.farm_ok()

        asked = len(set(down.req_ids()) & set(down.of("request")))
        assert asked == len(down.bar_types) if back else 0 < asked < len(down.bar_types)
        assert getattr(down.ib.client, FAILURES_ATTRIBUTE) == []

    def test_a_tick_while_ibkr_is_unreachable_asks_later(self, outage):
        down = outage(feeds=3)
        down.now += FARM_RECOVERY_GRACE_SECONDS
        down.ib.client._is_ib_connected.clear()

        down.tick()
        assert (down.sent, down.waited, down.inner.ticks) == ([], [], 1)

        down.ib.client._is_ib_connected.set()
        down.tick()
        assert sorted(down.of("request")) == sorted(down.req_ids())

    @pytest.mark.parametrize("broken", ["cancel", "request", "connection"])
    @pytest.mark.parametrize("realtime", [False, True], ids=["1 minute", "5 seconds"])
    def test_a_retry_that_raises_anywhere_is_a_lost_feed(self, outage, realtime, broken):
        """The retry is a task of its own: nobody sees what it raises, and with no farm
        outage noted the tick would not ask again. The session would trade without prices."""
        down = outage(feeds=1, realtime=realtime)
        client = down.ib.client
        getattr(client, live_bar_resubscribe._FARM_DROPPED_ATTRIBUTE).clear()
        client._data_farm_degraded_since_ns = None

        def _break() -> bool:
            raise OSError("the socket broke")

        if broken == "connection":
            client._eclient.isConnected = _break
        down.broken = broken
        with capture_logs() as logs:
            down.ib.ib_error(102, bar_type=down.bar_types[0])
            down.ib.turn()

        (record,) = _events(logs, RESUBSCRIBE_FAILED_EVENT)
        assert record["bar_type"] == str(down.bar_types[0])
        assert record["error_type"] == "OSError"
        assert _events(logs, RESUBSCRIBED_EVENT) == []
        with pytest.raises(BarFeedLostError, match="OSError"):
            down.tick()
        assert down.inner.ticks == 0

    @pytest.mark.parametrize("broken", ["cancel", "request"])
    @pytest.mark.parametrize("realtime", [False, True], ids=["1 minute", "5 seconds"])
    def test_so_is_one_our_own_recovery_could_not_ask_for(self, outage, realtime, broken):
        down = outage(feeds=3, realtime=realtime)
        down.now += FARM_RECOVERY_GRACE_SECONDS
        down.broken = broken

        with capture_logs() as logs, pytest.raises(BarFeedLostError, match="OSError"):
            down.tick()

        assert len(_events(logs, RESUBSCRIBE_FAILED_EVENT)) == 3, "once for each feed"
        assert down.inner.ticks == 0
