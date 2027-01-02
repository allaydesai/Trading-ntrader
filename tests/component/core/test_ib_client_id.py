"""A client never leaves its configured client id (nautilus 1.231).

The real ``InteractiveBrokersClient`` and its own id choice; no socket.
"""

import asyncio
from types import SimpleNamespace

import pytest
from nautilus_trader.adapters.interactive_brokers import factories
from nautilus_trader.adapters.interactive_brokers.client import InteractiveBrokersClient
from nautilus_trader.adapters.interactive_brokers.config import (
    InteractiveBrokersDataClientConfig,
    InteractiveBrokersExecClientConfig,
)
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.model.identifiers import TraderId

from src.core.exit_outcome import LiveCheckOutcome
from src.core.ib_client_id import (
    REUSE_LIMIT_ATTRIBUTE,
    ClientIdInUseError,
    install_fixed_client_id,
)
from src.core.live_check import classify_failure
from src.core.live_node_builder import InteractiveBrokersLiveExecClientFactory
from src.services import ibkr_client
from tests.component.core.test_live_broker_state_adapter import _stack

pytestmark = pytest.mark.component


def _refused(stack: SimpleNamespace, times: int) -> None:
    client, stack.socket.reset = stack.ib, lambda: None
    for _ in range(times):
        client._handle_connectivity_message(326)
    client._initialize_connection_params()


class TestTheUpstreamDefect:
    async def test_repeated_refusals_move_the_stock_client_to_another_id(self):
        """The canary: when the id stays, the module can go."""
        stack = _stack()
        client, configured = stack.ib, stack.ib._configured_client_id

        _refused(stack, 4)

        assert client._client_id == configured + 1


class TestThePatch:
    async def test_the_configured_id_is_kept(self):
        stack = _stack()
        client, configured = stack.ib, stack.ib._configured_client_id
        install_fixed_client_id(client)

        _refused(stack, 50)

        assert client._client_id == configured
        assert client._fetch_all_open_orders is False

    def test_a_client_without_the_limit_is_loud_at_build_time(self):
        with pytest.raises(AttributeError, match=REUSE_LIMIT_ATTRIBUTE):
            install_fixed_client_id(SimpleNamespace())

    def test_the_historical_client_gets_it_too(self, monkeypatch):
        inner = SimpleNamespace(
            get_contract_details=None,
            _client_id_reuse_limit=3,
            _client_id=5,
            _configured_client_id=5,
        )
        built = SimpleNamespace(_client=inner)
        monkeypatch.setattr(ibkr_client, "HistoricInteractiveBrokersClient", lambda **kwargs: built)

        ibkr_client.IBKRHistoricalClient()

        assert inner._client_id_reuse_limit > 1_000


class TestTheFirstConnection:
    """``node.build()`` makes the data client first, and that one connects at once: the
    patch comes too late for its retries, so a client they moved is refused."""

    @pytest.fixture
    def build(self, monkeypatch):
        """Both factories, in the node's order, against a Gateway that refuses the id."""
        loop, tried = asyncio.new_event_loop(), []
        monkeypatch.setattr(factories, "IB_CLIENTS", {})
        monkeypatch.setattr(factories, "IB_INSTRUMENT_PROVIDERS", {})

        async def _in_use(client) -> None:
            tried.append(client._client_id)
            client._handle_connectivity_message(326)
            raise ConnectionError("refused")

        monkeypatch.setattr(InteractiveBrokersClient, "_connect_socket", _in_use)
        monkeypatch.setattr(InteractiveBrokersClient, "_get_reconnect_delay", lambda client: 0)

        def _build(attempts: int):
            monkeypatch.setenv("IB_MAX_CONNECTION_ATTEMPTS", str(attempts))
            clock = LiveClock()
            shared = {
                "loop": loop,
                "name": "INTERACTIVE_BROKERS",
                "msgbus": MessageBus(trader_id=TraderId("PAPER-a1b2c3d4"), clock=clock),
                "cache": Cache(),
                "clock": clock,
            }
            address = {"ibg_host": "127.0.0.1", "ibg_port": 4002, "ibg_client_id": 20}
            factories.InteractiveBrokersLiveDataClientFactory.create(
                config=InteractiveBrokersDataClientConfig(**address), **shared
            )
            return InteractiveBrokersLiveExecClientFactory.create(
                config=InteractiveBrokersExecClientConfig(account_id="DU0000000", **address),
                **shared,
            )

        yield SimpleNamespace(run=_build, tried=tried)
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()

    def test_a_client_the_retries_moved_fails_the_build(self, build):
        with pytest.raises(ClientIdInUseError, match="20") as refused:
            build.run(attempts=5)

        assert build.tried == [20, 20, 20, 20, 21]
        assert classify_failure(refused.value) is LiveCheckOutcome.BROKER_UNREACHABLE

    def test_one_that_stayed_keeps_its_id_from_then_on(self, build):
        client = build.run(attempts=3)._client

        assert build.tried == [20, 20, 20]
        for _ in range(10):
            client._handle_connectivity_message(326)
        assert client._next_client_id() == 20
