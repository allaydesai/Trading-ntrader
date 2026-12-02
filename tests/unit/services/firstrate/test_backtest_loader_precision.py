"""Price-precision reconciliation for the default-catalog backtest path.

The default (no ``--catalog``) path takes the instrument stored in the catalog, which the
importer wrote with ``price_precision=2``, while FirstRate bars carry 4 decimals. Nautilus
refuses the mix (``invalid bar.open.precision=4 did not match
self.instrument.price_precision=2``). The named-catalog loader avoids that by inferring the
precision from the bars; these tests pin that the default path now does the same, through the
same ``build_equity`` logic.
"""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.identifiers import InstrumentId, Symbol
from nautilus_trader.model.instruments import CurrencyPair, Equity
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from rich.console import Console

from src.services.firstrate.backtest_loader import (
    build_equity,
    reconcile_equity_price_precision,
)

BAR_TYPE = BarType.from_str("AAPL.NASDAQ-1-DAY-LAST-EXTERNAL")


def _bars(price: str, count: int = 3, bar_type: BarType = BAR_TYPE) -> list[Bar]:
    """Build real Nautilus bars whose OHLC all carry the precision of ``price``."""
    p = Price.from_str(price)
    ts = int(datetime(2024, 1, 2, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
    return [
        Bar(bar_type, p, p, p, p, Quantity.from_int(1000), ts + i, ts + i) for i in range(count)
    ]


def _equity(precision: int) -> Equity:
    """An AAPL.NASDAQ equity at the given price precision."""
    return build_equity("AAPL.NASDAQ", "AAPL", bars=_bars("187." + "1" * precision))


@pytest.mark.unit
class TestReconcileEquityPricePrecision:
    """reconcile_equity_price_precision aligns an Equity with its bars' precision."""

    def test_precision_2_instrument_with_precision_4_bars_is_rebuilt(self):
        """The reported bug: catalog instrument is 2dp, FirstRate bars are 4dp."""
        stored = TestInstrumentProvider.equity(symbol="AAPL", venue="NASDAQ")
        assert stored.price_precision == 2

        result = reconcile_equity_price_precision(stored, _bars("187.1500"))

        assert isinstance(result, Equity)
        assert result.price_precision == 4
        # The tick is the market's one cent, padded to the bars' 4 decimals.
        assert result.price_increment == Price.from_str("0.0100")
        assert str(result.id) == "AAPL.NASDAQ"

    def test_precision_4_instrument_with_precision_2_bars_is_rebuilt(self):
        """The inference is symmetric — it follows the bars, not a fixed direction."""
        result = reconcile_equity_price_precision(_equity(4), _bars("187.15"))

        assert result.price_precision == 2
        assert result.price_increment == Price.from_str("0.01")

    def test_matching_precision_4_returns_same_instrument(self):
        instrument = _equity(4)
        assert reconcile_equity_price_precision(instrument, _bars("187.1500")) is instrument

    def test_matching_precision_2_returns_same_instrument(self):
        instrument = _equity(2)
        assert reconcile_equity_price_precision(instrument, _bars("187.15")) is instrument

    def test_matches_named_catalog_construction(self):
        """Default and named paths give the same id, precision and tick for the same bars.

        Only the price grid must match: the default path re-pads the stored instrument, so its
        other fields (lot size, ISIN, margins, fees) stay the stored ones.
        """
        bars = _bars("187.1500")
        default_path = reconcile_equity_price_precision(_equity(2), bars)
        named_path = build_equity("AAPL.NASDAQ", "AAPL", bars=bars)

        assert default_path == named_path
        assert default_path.price_precision == named_path.price_precision
        assert default_path.price_increment == named_path.price_increment

    def test_matching_precision_with_a_sub_cent_tick_is_rebuilt(self):
        """A stored 4-dp equity ticking at 0.0001 gets the cent, as the named path does."""
        stored = Equity(
            instrument_id=InstrumentId.from_str("AAPL.NASDAQ"),
            raw_symbol=Symbol("AAPL"),
            currency=USD,
            price_precision=4,
            price_increment=Price.from_str("0.0001"),
            lot_size=Quantity.from_int(1),
            isin=None,
            ts_event=0,
            ts_init=0,
        )
        bars = _bars("187.1500")

        result = reconcile_equity_price_precision(stored, bars)

        named = build_equity("AAPL.NASDAQ", "AAPL", bars=bars)
        assert result.price_increment == named.price_increment == Price.from_str("0.0100")
        assert result.id == named.id

    def test_empty_bars_returns_same_instrument(self):
        instrument = _equity(2)
        assert reconcile_equity_price_precision(instrument, []) is instrument

    def test_non_equity_instrument_is_untouched(self):
        pair = TestInstrumentProvider.default_fx_ccy("EUR/USD")
        assert isinstance(pair, CurrencyPair)
        assert reconcile_equity_price_precision(pair, _bars("1.10000")) is pair

    def test_non_instrument_double_is_untouched(self):
        double = MagicMock()
        assert reconcile_equity_price_precision(double, _bars("187.1500")) is double

    def test_none_instrument_is_untouched(self):
        assert reconcile_equity_price_precision(None, _bars("187.1500")) is None


@pytest.mark.unit
class TestEquityTickIsTheMarketTick:
    """A US equity/ETF ticks in whole cents whatever decimals its bars carry.

    The precision still follows the bars (Nautilus rejects a bar whose precision differs from
    the instrument's, and requires ``price_increment.precision == price_precision``), so the
    cent is padded: ``0.0100`` at 4 decimals.
    """

    @pytest.mark.parametrize(
        ("bar_type", "price", "precision"),
        [
            ("IWM.ARCA-1-DAY-LAST-EXTERNAL", "198.123", 3),  # IWM daily carries 3 dp
            ("IWM.ARCA-1-MINUTE-LAST-EXTERNAL", "198.1234", 4),
            ("QQQ.NASDAQ-1-MINUTE-LAST-EXTERNAL", "402.1234", 4),  # QQQ 1-minute carries 4 dp
            ("QQQ.NASDAQ-1-DAY-LAST-EXTERNAL", "402.12", 2),
            ("SPY.ARCA-1-DAY-LAST-EXTERNAL", "471.12", 2),
            ("TQQQ.NASDAQ-1-DAY-LAST-EXTERNAL", "52.1234", 4),
            ("JPM.NYSE-1-MINUTE-LAST-EXTERNAL", "171.12", 2),
        ],
    )
    def test_tick_is_one_cent_at_the_bars_precision(self, bar_type, price, precision):
        bt = BarType.from_str(bar_type)
        instrument_id = str(bt.instrument_id)
        bars = _bars(price, bar_type=bt)

        result = build_equity(instrument_id, bt.instrument_id.symbol.value, bars=bars)

        assert result.price_increment.as_decimal() == Decimal("0.01")
        assert result.price_increment.precision == precision
        # The precision still represents the data: the bars match the instrument.
        assert result.price_precision == precision == bars[0].open.precision

    def test_make_price_lands_on_the_cent_grid(self):
        result = build_equity("QQQ.NASDAQ", "QQQ", bars=_bars("402.1234"))

        assert result.make_price(Decimal("402.1260")) == Price.from_str("402.1300")
        assert result.make_price(Decimal("402.12")).precision == 4

    def test_bars_coarser_than_a_cent_are_refused(self):
        with pytest.raises(ValueError, match="0.01"):
            build_equity("AAPL.NASDAQ", "AAPL", bars=_bars("187.1"))

    def test_without_bars_the_default_equity_ticks_in_cents(self):
        result = build_equity("AAPL.NASDAQ", "AAPL")

        assert result.price_increment == Price.from_str("0.01")
        assert result.price_precision == 2


@pytest.mark.unit
class TestDefaultCatalogPathAppliesPrecision:
    """_load_catalog_data (the no --catalog path) returns an instrument matching its bars."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bar_price", "expected_precision"),
        [("187.15", 2), ("187.1500", 4)],
    )
    async def test_instrument_precision_follows_bars(self, bar_price, expected_precision):
        from src.cli.commands._backtest_helpers import _load_catalog_data

        start = datetime(2024, 1, 2, tzinfo=timezone.utc)
        end = datetime(2024, 6, 28, tzinfo=timezone.utc)
        bars = _bars(bar_price)

        availability = MagicMock()
        availability.covers_range.return_value = True
        availability.file_count = 1
        availability.total_rows = 3

        async def fetch_or_load(*args, **kwargs):
            return bars

        service = MagicMock()
        service.get_availability.return_value = availability
        service.fetch_or_load = fetch_or_load
        # The catalog stores the instrument at the importer's default of 2 decimals.
        service.load_instrument.return_value = TestInstrumentProvider.equity(
            symbol="AAPL", venue="NASDAQ"
        )

        result = await _load_catalog_data(
            instrument_id="AAPL.NASDAQ",
            bar_type_spec="1-DAY-LAST",
            start=start,
            end=end,
            console=Console(quiet=True),
            catalog_service=service,
        )

        assert result.bars == bars
        assert result.instrument.price_precision == expected_precision
        assert result.instrument.price_increment.as_decimal() == Decimal("0.01")
        assert str(result.instrument.id) == "AAPL.NASDAQ"
