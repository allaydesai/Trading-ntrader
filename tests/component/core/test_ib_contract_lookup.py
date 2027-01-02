"""A contract IBKR does not know is "not found", promptly (nautilus 1.231).

The real IB client, instrument provider and execution client; only the socket is a
stand-in, which here answers a contract request as IBKR does for an unknown one:
with error ``200``, or not at all.
"""

import asyncio
from types import SimpleNamespace

import pytest

from src.core.ib_contract_lookup import (
    CONTRACT_LOOKUP_SECONDS,
    LOOKUP_ATTRIBUTE,
    install_contract_lookup_deadline,
)
from src.core.live_broker_state import DEFAULT_BROKER_STATE_TIMEOUT_SECONDS
from src.services import ibkr_client
from tests.component.core.test_live_broker_state_adapter import _contract, _stack

pytestmark = pytest.mark.component

UNKNOWN = _contract("GONE", 999)


def _refusing(stack: SimpleNamespace) -> list[int]:
    """The socket answers every contract request with error 200; returns the ids asked."""
    asked: list[int] = []

    def refuse(reqId, contract) -> None:
        asked.append(reqId)
        asyncio.get_running_loop().call_soon(
            lambda: asyncio.ensure_future(
                stack.ib.process_error(
                    req_id=reqId,
                    error_time=0,
                    error_code=200,
                    error_string="No security definition has been found for the request",
                )
            )
        )

    stack.socket.reqContractDetails = refuse
    return asked


class TestTheUpstreamDefect:
    async def test_a_refused_lookup_waits_the_timeout_out_and_raises(self):
        """The canary: when this returns at once, the module can go."""
        stack = _stack()
        _refusing(stack)
        stack.ib._request_timeout_secs = 0.2

        with pytest.raises(TimeoutError):
            await stack.ib.get_contract_details(UNKNOWN)


class TestAnUnknownContract:
    async def test_it_is_none_after_our_deadline_not_the_clients(self):
        stack = _stack()
        _refusing(stack)
        install_contract_lookup_deadline(stack.ib, seconds=0.2)

        async with asyncio.timeout(5):
            assert await stack.ib.get_contract_details(UNKNOWN) is None

    async def test_the_provider_reads_it_as_not_found(self):
        """What ``live_exec_unresolved_holdings`` and the broker reader are written for."""
        stack = _stack()
        _refusing(stack)
        install_contract_lookup_deadline(stack.ib, seconds=0.2)

        with pytest.raises(ValueError, match="Instrument not found for contract"):
            await stack.exec_client.instrument_provider.get_instrument(UNKNOWN)

    async def test_a_silent_broker_leaves_nothing_for_the_next_caller(self):
        """No error 200 either: the abandoned request must not answer the retry."""
        stack = _stack()
        asked: list[int] = []
        stack.socket.reqContractDetails = lambda reqId, contract: asked.append(reqId)
        install_contract_lookup_deadline(stack.ib, seconds=0.1)

        assert await stack.ib.get_contract_details(UNKNOWN) is None
        assert await stack.ib.get_contract_details(UNKNOWN) is None

        assert len(set(asked)) == 2


class TestTwoCallersOfOneContract:
    """Startup reconciliation builds its order and position reports side by side."""

    async def test_the_later_caller_is_not_cancelled_with_the_first(self):
        stack = _stack()
        stack.socket.reqContractDetails = lambda reqId, contract: None
        install_contract_lookup_deadline(stack.ib, seconds=0.2)

        async def later():
            await asyncio.sleep(0.1)
            return await stack.ib.get_contract_details(UNKNOWN)

        async with asyncio.timeout(5):
            answers = await asyncio.gather(stack.ib.get_contract_details(UNKNOWN), later())

        assert answers == [None, None]

    async def test_a_caller_after_a_refusal_joins_the_lookup(self):
        """Error 200 drops the request but not its wait. A second request for the same
        contract would be ended by the first one's deadline, its answer lost."""
        stack = _stack()
        asked = _refusing(stack)
        install_contract_lookup_deadline(stack.ib, seconds=0.2)
        first = asyncio.ensure_future(stack.ib.get_contract_details(UNKNOWN))
        await asyncio.sleep(0.05)

        assert await stack.ib.get_contract_details(UNKNOWN) is None
        assert await first is None
        assert len(asked) == 1

    async def test_a_caller_that_gives_up_does_not_take_the_others_along(self):
        stack = _stack()
        stack.socket.reqContractDetails = lambda reqId, contract: None
        install_contract_lookup_deadline(stack.ib, seconds=0.2)
        patient = asyncio.ensure_future(stack.ib.get_contract_details(UNKNOWN))

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(stack.ib.get_contract_details(UNKNOWN), 0.05)

        assert await patient is None


class TestEverythingElseIsUnchanged:
    async def test_an_empty_answer_stays_an_empty_answer(self):
        stack = _stack()
        install_contract_lookup_deadline(stack.ib)

        assert await stack.ib.get_contract_details(UNKNOWN) == []

    async def test_a_lost_connection_still_raises(self):
        """Not an answer about the contract, so never "not found"."""

        async def _lost(contract):
            raise ConnectionError("Socket disconnect")

        client = SimpleNamespace(get_contract_details=_lost)
        install_contract_lookup_deadline(client)

        with pytest.raises(ConnectionError):
            await client.get_contract_details(UNKNOWN)

    def test_a_client_without_the_method_is_loud_at_build_time(self):
        with pytest.raises(AttributeError, match=LOOKUP_ATTRIBUTE):
            install_contract_lookup_deadline(SimpleNamespace())

    def test_the_deadline_fits_inside_one_broker_read(self):
        assert CONTRACT_LOOKUP_SECONDS < DEFAULT_BROKER_STATE_TIMEOUT_SECONDS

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

        assert inner.get_contract_details is not None
