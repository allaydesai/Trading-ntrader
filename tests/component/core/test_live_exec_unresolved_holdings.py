"""One broker holding IBKR cannot describe must not stop a session (nautilus 1.221).

The real IB execution client, instrument provider and ``LiveExecutionEngine``; only
the socket is a stand-in (``test_live_broker_state_adapter._stack``). It answers
every contract-details request with "nothing found", as IBKR does for a delisted
symbol, while ``NVDA`` is already loaded.
"""

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest
import structlog
from nautilus_trader.adapters.interactive_brokers.common import IBContract, IBContractDetails
from nautilus_trader.adapters.interactive_brokers.factories import (
    InteractiveBrokersLiveExecClientFactory as StockFactory,
)
from nautilus_trader.common.component import LiveClock
from nautilus_trader.live.config import LiveExecEngineConfig
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import PositionId, StrategyId
from nautilus_trader.model.position import Position
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.execution import TestExecStubs
from structlog.testing import capture_logs

from src.core import live_node_builder
from src.core.live_exec_fill_reports import install_fill_report_suppression
from src.core.live_exec_unresolved_holdings import install_unresolved_holding_tolerance
from src.core.live_startup_reconcile import (
    DISCREPANCY_EVENT,
    ReconciliationFailedError,
    ReconciliationFailure,
    reconcile_at_startup,
)
from tests.component.core.test_live_broker_state_adapter import (
    ACCOUNT,
    NVDA_CON_ID,
    _contract,
    _positions,
    _push_account_summary,
    _stack,
)

pytestmark = pytest.mark.component

ODD_CON_ID = 111
ODD = TestInstrumentProvider.equity(symbol="ODD", venue="NYSE")
NVDA = TestInstrumentProvider.equity(symbol="NVDA", venue="NASDAQ")


async def _no_orders(account_id: str) -> list:
    return []


def _session(*rows, tolerant: bool = True) -> SimpleNamespace:
    """The adapter stack on a live engine, holding ``rows`` at the broker."""
    stack = _stack()
    client = stack.exec_client
    client.instrument_provider.contract_details[NVDA.id] = SimpleNamespace(priceMagnifier=1)
    stack.socket.script = _positions(*rows)
    client._client.get_open_orders = _no_orders
    install_fill_report_suppression(client)
    if tolerant:
        install_unresolved_holding_tolerance(client)

    # `_stack` registers a plain engine; the live one takes its endpoints over.
    plain, msgbus, cache = stack.node.kernel.exec_engine, client._msgbus, client._cache
    msgbus.deregister(endpoint="ExecEngine.execute", handler=plain.execute)
    msgbus.deregister(endpoint="ExecEngine.process", handler=plain.process)
    clock = LiveClock()
    portfolio = Portfolio(msgbus, cache, clock)
    engine = LiveExecutionEngine(
        loop=asyncio.get_running_loop(),
        msgbus=msgbus,
        cache=cache,
        clock=clock,
        config=LiveExecEngineConfig(filter_unclaimed_external_orders=True),
    )
    engine.register_client(client)
    _push_account_summary(client)
    node = SimpleNamespace(cache=cache, kernel=SimpleNamespace(exec_engine=engine))
    return SimpleNamespace(
        client=client, cache=cache, engine=engine, node=node, portfolio=portfolio
    )


def _hold(session: SimpleNamespace, instrument, quantity: int) -> None:
    """A strategy's open position, as a previous run left it in the cache."""
    strategy = StrategyId("SMACrossover-000")
    order = TestExecStubs.market_order(
        instrument=instrument,
        order_side=OrderSide.BUY,
        quantity=instrument.make_qty(quantity),
        strategy_id=strategy,
    )
    fill = TestEventStubs.order_filled(
        order,
        instrument,
        account_id=session.client.account_id,
        position_id=PositionId(f"{instrument.id}-{strategy}"),
    )
    session.cache.add_instrument(instrument)
    session.cache.add_position(Position(instrument, fill), OmsType.NETTING)


def _held(session: SimpleNamespace) -> dict[str, Decimal]:
    return {str(p.instrument_id): p.signed_decimal_qty() for p in session.cache.positions_open()}


NVDA_ROW = (ACCOUNT, "NVDA", NVDA_CON_ID, 10, 100.0)
ODD_ROW = (ACCOUNT, "ODD", ODD_CON_ID, 5, 3.0)


class TestTheUpstreamDefect:
    async def test_one_unknown_contract_fails_the_engines_whole_startup_pass(self):
        """The canary: when this passes unpatched, the module can go.

        ``kernel.start_async`` returns before starting the trader on ``False``.
        Up to 1.220 the engine logged the same failure and carried on.
        """
        session = _session(NVDA_ROW, ODD_ROW, tolerant=False)

        assert await session.engine.reconcile_execution_state() is False


class TestAnUnrelatedHoldingIsSkipped:
    async def test_the_session_starts_and_the_holding_is_named(self):
        """Nautilus's own pass, then ours: the PO's "name the rest" rule (Story 5.7, D2)."""
        session = _session(NVDA_ROW, ODD_ROW)

        assert await session.engine.reconcile_execution_state() is True
        with capture_logs() as logs:
            await reconcile_at_startup(
                session.node, log=structlog.get_logger("test"), local_before=None
            )

        assert _held(session) == {str(NVDA.id): Decimal(10)}
        named = [
            (e["instrument_id"], e["resolution"]) for e in logs if e["event"] == DISCREPANCY_EVENT
        ]
        assert (f"IB-CONID-{ODD_CON_ID}", "unresolved") in named

    async def test_only_the_unknown_row_is_left_out_of_the_reports(self):
        session = _session(NVDA_ROW, ODD_ROW)

        status = await session.client.generate_mass_status()

        assert list(status.position_reports) == [NVDA.id]
        assert [report.instrument_id for report in status.order_reports.values()] == [NVDA.id]


class TestAHoldingTheAdapterCannotParse:
    """IBKR describes the contract, and the adapter has no instrument type for it."""

    @staticmethod
    def _bond_session(*, tolerant: bool) -> SimpleNamespace:
        session = _session(NVDA_ROW, ODD_ROW, tolerant=tolerant)

        async def _described(contract):
            bond = IBContract(conId=ODD_CON_ID, secType="BOND", symbol="ODD", currency="USD")
            return [IBContractDetails(contract=bond, minTick=0.01)]

        session.client.instrument_provider.get_contract_details = _described
        return session

    async def test_unpatched_it_fails_the_startup_pass(self):
        session = self._bond_session(tolerant=False)

        assert await session.engine.reconcile_execution_state() is False

    async def test_the_session_starts_without_it(self):
        session = self._bond_session(tolerant=True)

        assert await session.engine.reconcile_execution_state() is True
        assert _held(session) == {str(NVDA.id): Decimal(10)}

    async def test_our_own_pass_names_it(self):
        session = self._bond_session(tolerant=True)
        assert await session.engine.reconcile_execution_state() is True

        with capture_logs() as logs:
            await reconcile_at_startup(
                session.node, log=structlog.get_logger("test"), local_before=None
            )

        named = [
            (e["instrument_id"], e["resolution"]) for e in logs if e["event"] == DISCREPANCY_EVENT
        ]
        assert (f"IB-CONID-{ODD_CON_ID}", "unresolved") in named


class TestAHeldSymbolStillRefuses:
    async def test_the_position_is_neither_flattened_nor_waved_through(self):
        """The cache holds ``ODD`` and IBKR cannot describe it today: Nautilus's pass
        must leave the position alone, so that ours still sees it and refuses."""
        session = _session(NVDA_ROW, ODD_ROW)
        _hold(session, ODD, 5)

        assert await session.engine.reconcile_execution_state() is True
        assert _held(session)[str(ODD.id)] == Decimal(5)
        with pytest.raises(ReconciliationFailedError) as refused:
            await reconcile_at_startup(
                session.node, log=structlog.get_logger("test"), local_before=None
            )

        assert refused.value.reason is ReconciliationFailure.UNRESOLVABLE_DISCREPANCY


class TestTheTolerance:
    async def test_a_known_contract_resolves_as_before(self):
        provider = _session().client.instrument_provider

        assert await provider.get_instrument(_contract("NVDA", NVDA_CON_ID)) == NVDA
        assert await provider.get_instrument(_contract("ODD", ODD_CON_ID)) is None

    async def test_a_combo_the_adapter_cannot_build_is_not_found_either(self):
        """Story 5.7 names a ``BAG`` among the holdings that must not stop a session."""
        combo = _contract("SPREAD", 222)
        combo.secType = "BAG"

        assert await _session().client.instrument_provider.get_instrument(combo) is None

    @pytest.mark.parametrize("error", [RuntimeError, ValueError, IndexError])
    async def test_any_other_error_is_not_swallowed(self, error):
        """A ``ValueError`` too, unless it is the adapter's own "not found": the broker
        reader uses this provider, so it would log a parsing failure as a missing contract."""

        async def _broken(contract):
            raise error("adapter drift")

        client = SimpleNamespace(
            instrument_provider=SimpleNamespace(
                get_instrument=_broken, load_with_return_async=_broken
            )
        )
        install_unresolved_holding_tolerance(client)

        with pytest.raises(error, match="adapter drift"):
            await client.instrument_provider.get_instrument(object())

    def test_a_provider_without_the_method_is_loud_at_build_time(self):
        with pytest.raises(AttributeError):
            install_unresolved_holding_tolerance(
                SimpleNamespace(instrument_provider=SimpleNamespace())
            )

    def test_the_exec_factory_installs_it(self, monkeypatch):
        exec_client = SimpleNamespace(_client=SimpleNamespace())
        installed: list = []
        monkeypatch.setattr(StockFactory, "create", staticmethod(lambda **kwargs: exec_client))
        for name in (
            "install_position_report_suppression",
            "install_fill_report_suppression",
            "install_bar_resubscribe_watch",
            "install_contract_lookup_deadline",
            "install_fixed_client_id",
            "install_parent_order_id",
            "install_execution_order_number",
            "install_order_fill_price",
        ):
            monkeypatch.setattr(live_node_builder, name, lambda *args: None)
        monkeypatch.setattr(
            live_node_builder, "install_unresolved_holding_tolerance", installed.append
        )

        live_node_builder.InteractiveBrokersLiveExecClientFactory.create(
            cache=SimpleNamespace(set_specific_venue=lambda venue: None)
        )

        assert installed == [exec_client]
