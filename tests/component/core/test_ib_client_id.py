"""A client never leaves its configured client id (nautilus 1.231).

The real ``InteractiveBrokersClient`` and its own id choice; no socket.
"""

from types import SimpleNamespace

import pytest

from src.core.ib_client_id import REUSE_LIMIT_ATTRIBUTE, install_fixed_client_id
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
        inner = SimpleNamespace(get_contract_details=None, _client_id_reuse_limit=3)
        built = SimpleNamespace(_client=inner)
        monkeypatch.setattr(ibkr_client, "HistoricInteractiveBrokersClient", lambda **kwargs: built)

        ibkr_client.IBKRHistoricalClient()

        assert inner._client_id_reuse_limit > 1_000
