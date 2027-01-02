"""The project's IB exec factory: what it does to the client Nautilus builds.

Also the evidence that a fill's average price no longer needs a patch of ours. On
nautilus 1.220 the adapter put a raw ``Price`` in the fill's free-form ``info``, the
cache database could not serialize it, and the first real IBKR fill (2026-09-01)
killed the ``ExecEngine`` before the fill was published. 1.221 gave the serializer an
encoding hook; ``TestAFillsAveragePriceIsEncodable`` goes red **by name** if a later
release drops it.
"""

import inspect
from pathlib import Path
from types import SimpleNamespace

import msgspec
import pytest
from nautilus_trader.adapters.interactive_brokers.common import IB_VENUE
from nautilus_trader.adapters.interactive_brokers.execution import (
    InteractiveBrokersExecutionClient,
)
from nautilus_trader.adapters.interactive_brokers.factories import (
    InteractiveBrokersLiveExecClientFactory as StockFactory,
)
from nautilus_trader.cache.cache import Cache
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import LiquiditySide, OrderSide, OrderType
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientOrderId,
    InstrumentId,
    StrategyId,
    TradeId,
    TraderId,
    VenueOrderId,
)
from nautilus_trader.model.objects import Currency, Money, Price, Quantity
from nautilus_trader.serialization.serializer import MsgSpecSerializer
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from src.core import live_node_builder
from src.core.live_node_builder import InteractiveBrokersLiveExecClientFactory

pytestmark = pytest.mark.component

NVDA = InstrumentId.from_str("NVDA.NASDAQ")
USD = Currency.from_str("USD")


def _fill(info: dict | None) -> OrderFilled:
    """A fill shaped like the one the IB adapter emitted live on 2026-09-01."""
    return OrderFilled(
        trader_id=TraderId("PAPER-621bb88c"),
        strategy_id=StrategyId("SMACrossover-000"),
        instrument_id=NVDA,
        client_order_id=ClientOrderId("O-20260901-135605-621bb88c-000-5"),
        venue_order_id=VenueOrderId("101"),
        account_id=AccountId("INTERACTIVE_BROKERS-DU0000000"),
        trade_id=TradeId("E-1"),
        position_id=None,
        order_side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        last_qty=Quantity.from_int(23),
        last_px=Price.from_str("216.90"),
        currency=USD,
        commission=Money(1.0, USD),
        liquidity_side=LiquiditySide.TAKER,
        event_id=UUID4(),
        ts_event=0,
        ts_init=0,
        info=info,
    )


def _serializer() -> MsgSpecSerializer:
    """The encoding a live session actually writes with (``live_cache.py``)."""
    return MsgSpecSerializer(encoding=msgspec.msgpack)


class TestAFillsAveragePriceIsEncodable:
    def test_a_raw_price_round_trips_as_its_text(self):
        serializer = _serializer()
        fill = _fill({"avg_px": Price.from_str("216.90")})

        restored = serializer.deserialize(serializer.serialize(fill))

        assert restored.info == {"avg_px": "216.90"}

    def test_the_adapter_still_stores_a_raw_price(self):
        """Why the hook above matters: without it the crash would be back."""
        source = Path(inspect.getfile(InteractiveBrokersExecutionClient)).read_text()

        assert "self._order_avg_prices: dict[ClientOrderId, Price]" in source


def _exec_client() -> SimpleNamespace:
    """Every adapter member the factory patches, each still stock (``None``)."""
    return SimpleNamespace(
        _handle_position_update=None,
        _known_positions={},
        generate_fill_reports=None,
        generate_order_status_reports=None,
        _parse_ib_order_to_order_status_report=None,
        _on_exec_details=None,
        generate_order_filled=None,
        instrument_provider=SimpleNamespace(get_instrument=None, load_with_return_async=None),
        _client=SimpleNamespace(
            subscribe_historical_bars=None,
            _handle_subscription_error=None,
            _clear_bar_tracking_state=None,
            _schedule_bar_completion_timeout=None,
            get_contract_details=None,
            _client_id_reuse_limit=None,
            _client_id=5,
            _configured_client_id=5,
            process_open_order=None,
            place_order=None,
            _eclient=SimpleNamespace(reqRealTimeBars=None),
        ),
    )


@pytest.fixture
def built(monkeypatch) -> SimpleNamespace:
    """Our ``create``, driven for real with only the upstream call stubbed."""
    client, cache = _exec_client(), Cache()
    monkeypatch.setattr(StockFactory, "create", staticmethod(lambda **kwargs: client))
    returned = InteractiveBrokersLiveExecClientFactory.create(
        loop=None, name="IB", config=None, msgbus=None, cache=cache, clock=None
    )
    return SimpleNamespace(stock=client, client=returned, cache=cache)


class TestTheFactory:
    def test_it_returns_the_client_with_every_patch_installed(self, built):
        assert built.client is built.stock
        patched = {
            "_handle_position_update": built.client._handle_position_update,
            "generate_fill_reports": built.client.generate_fill_reports,
            "generate_order_status_reports": built.client.generate_order_status_reports,
            "_parse_ib_order_to_order_status_report": (
                built.client._parse_ib_order_to_order_status_report
            ),
            "_on_exec_details": built.client._on_exec_details,
            "generate_order_filled": built.client.generate_order_filled,
            **vars(built.client.instrument_provider),
            **vars(built.client._client),
        }
        stock = {name for name, value in patched.items() if value is None}
        # Kept under these names so that a second install wraps once.
        assert {name for name in stock if not name.startswith("_ntrader_stock_")} == set()

    def test_the_builder_registers_it_and_not_the_stock_one(self):
        """Every other tier passes with the wrapper unwired; only a live session
        would notice."""
        source = Path(inspect.getfile(live_node_builder)).read_text()
        registrations = [
            line.strip()
            for line in source.splitlines()
            if "add_exec_client_factory" in line and not line.strip().startswith("#")
        ]

        assert len(registrations) == 1, registrations
        assert "InteractiveBrokersLiveExecClientFactory" in registrations[0]
        assert issubclass(InteractiveBrokersLiveExecClientFactory, StockFactory)
        assert InteractiveBrokersLiveExecClientFactory is not StockFactory


class TestTheAccountIsFoundForAnyVenue:
    """IBKR is one account behind many venues; strategies size through this lookup."""

    def test_a_us_stock_finds_the_ib_account(self, built):
        account = TestExecStubs.cash_account(AccountId("INTERACTIVE_BROKERS-DU0000000"))
        built.cache.add_account(account)

        assert built.cache.account_for_venue(NVDA.venue) is account

    def test_nautilus_alone_does_not_find_it(self):
        """The canary: when this fails, the factory's ``set_specific_venue`` can go."""
        import nautilus_trader.live.node_builder as nautilus_node_builder

        cache = Cache()
        cache.add_account(TestExecStubs.cash_account(AccountId("INTERACTIVE_BROKERS-DU0000000")))

        assert cache.account_for_venue(NVDA.venue) is None
        source = Path(inspect.getfile(nautilus_node_builder)).read_text()
        assert "set_specific_venue" not in source

    def test_the_venue_is_the_account_ids_issuer(self):
        assert str(IB_VENUE) == AccountId("INTERACTIVE_BROKERS-DU0000000").get_issuer()
