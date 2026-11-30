"""US equity ticks per load window: 0.0001 when the window trades under $1, else 0.01.

SEC Rule 612 lets a quote under $1.00 tick at 0.0001 and requires whole cents at or above
$1.00. A Nautilus instrument has one fixed ``price_increment``, so the tick is decided once
from the bars a run loads: the lowest bar low in the window. See
``openspec/changes/fix-instrument-tick-sizes/design.md``.
"""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from nautilus_trader.model.currencies import GBP, USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.identifiers import InstrumentId, Symbol
from nautilus_trader.model.instruments import Equity
from nautilus_trader.model.objects import Price, Quantity

from src.services.firstrate.backtest_loader import (
    build_equity,
    reconcile_equity_price_precision,
)
from src.services.firstrate.equity_ticks import (
    US_EQUITY_TICK,
    US_SUB_DOLLAR_TICK,
    equity_tick,
    repad_equity,
    window_min_low,
    window_price_increment,
)

TQQQ_DAY = BarType.from_str("TQQQ.NASDAQ-1-DAY-LAST-EXTERNAL")
SPY_DAY = BarType.from_str("SPY.ARCA-1-DAY-LAST-EXTERNAL")
_TS = int(datetime(2010, 2, 11, tzinfo=timezone.utc).timestamp() * 1_000_000_000)


def _bar(bar_type: BarType, o: str, h: str, low: str, c: str, i: int = 0) -> Bar:
    """One bar; every price string must carry the same decimals."""
    px = Price.from_str
    ts = _TS + i * 86_400_000_000_000
    return Bar(bar_type, px(o), px(h), px(low), px(c), Quantity.from_int(1000), ts, ts)


def _flat(bar_type: BarType, *prices: str) -> list[Bar]:
    return [_bar(bar_type, p, p, p, p, i) for i, p in enumerate(prices)]


def _build(bar_type: BarType, bars: list[Bar]) -> Equity:
    iid = bar_type.instrument_id
    return build_equity(str(iid), iid.symbol.value, bars=bars)


@pytest.mark.unit
class TestEquityTickRule:
    @pytest.mark.parametrize(
        ("min_low", "tick"),
        [
            (0.1771, US_SUB_DOLLAR_TICK),  # TQQQ's split-adjusted low (2010)
            (0.9999, US_SUB_DOLLAR_TICK),
            (1.0, US_EQUITY_TICK),  # exactly $1.00 quotes in cents
            (1.0001, US_EQUITY_TICK),
            (471.12, US_EQUITY_TICK),
            (None, US_EQUITY_TICK),  # no price to judge by: the cent
        ],
    )
    def test_tick_by_lowest_price(self, min_low, tick):
        assert equity_tick(min_low) == tick

    @pytest.mark.parametrize("bars", [[], [MagicMock()], [MagicMock(), MagicMock()]])
    def test_bars_without_readable_lows_have_no_min(self, bars):
        assert window_min_low(bars) is None

    def test_increment_pads_the_sub_dollar_tick(self):
        assert window_price_increment(_flat(TQQQ_DAY, "0.177100"), 6) == Price.from_str("0.000100")


@pytest.mark.unit
class TestBuildEquityPerLoadWindow:
    def test_early_split_adjusted_tqqq_ticks_at_a_hundredth_of_a_cent(self):
        """TQQQ 2010-2013 (lows from 0.1771) crosses $1; the whole window gets 0.0001."""
        bars = _flat(TQQQ_DAY, "0.1771", "0.5123", "1.2345")

        result = _build(TQQQ_DAY, bars)

        assert result.price_increment == Price.from_str("0.0001")
        assert result.price_precision == 4

    def test_tqqq_window_entirely_above_a_dollar_ticks_in_cents(self):
        result = _build(TQQQ_DAY, _flat(TQQQ_DAY, "41.2345", "52.1234"))

        assert result.price_increment == Price.from_str("0.0100")

    def test_series_entirely_above_a_dollar_ticks_in_cents(self):
        result = _build(SPY_DAY, _flat(SPY_DAY, "67.10", "471.12", "720.47"))

        assert result.price_increment == Price.from_str("0.01")

    def test_boundary_low_of_exactly_one_dollar_ticks_in_cents(self):
        result = _build(TQQQ_DAY, _flat(TQQQ_DAY, "1.0000", "1.2345"))

        assert result.price_increment == Price.from_str("0.0100")

    def test_boundary_low_just_under_one_dollar_ticks_sub_cent(self):
        result = _build(TQQQ_DAY, _flat(TQQQ_DAY, "0.9999", "1.2345"))

        assert result.price_increment == Price.from_str("0.0001")

    def test_the_bar_low_decides_not_the_close(self):
        """A bar that dips to 0.99 intrabar and closes at 1.05 traded under $1."""
        bars = [_bar(TQQQ_DAY, "1.0200", "1.0600", "0.9900", "1.0500")]

        assert _build(TQQQ_DAY, bars).price_increment == Price.from_str("0.0001")

    def test_low_in_a_later_bar_counts(self):
        bars = _flat(TQQQ_DAY, "1.5000", "1.2000", "0.8000")

        assert _build(TQQQ_DAY, bars).price_increment == Price.from_str("0.0001")

    @pytest.mark.parametrize(("price", "increment"), [("0.45", "0.01"), ("0.451", "0.001")])
    def test_sub_dollar_bars_under_4_decimals_use_their_finest_step(self, price, increment):
        """0.0001 cannot be written at 2 or 3 decimals; the bars' own step is the finest."""
        result = _build(TQQQ_DAY, _flat(TQQQ_DAY, price))

        assert result.price_increment == Price.from_str(increment)
        assert result.price_precision == len(price.split(".")[1])

    def test_snapped_sub_dollar_price_stays_on_the_fine_grid(self):
        result = _build(TQQQ_DAY, _flat(TQQQ_DAY, "0.4567"))

        assert result.make_price(Decimal("0.4475")) == Price.from_str("0.4475")


@pytest.mark.unit
class TestDefaultPathSubDollar:
    def _stored(self, increment: str) -> Equity:
        return Equity(
            instrument_id=InstrumentId.from_str("TQQQ.NASDAQ"),
            raw_symbol=Symbol("TQQQ"),
            currency=USD,
            price_precision=4,
            price_increment=Price.from_str(increment),
            lot_size=Quantity.from_int(1),
            isin=None,
            ts_event=0,
            ts_init=0,
        )

    def test_cent_tick_is_rebuilt_for_a_sub_dollar_window(self):
        bars = _flat(TQQQ_DAY, "0.1771", "1.2345")

        result = reconcile_equity_price_precision(self._stored("0.0100"), bars)

        assert result.price_increment == Price.from_str("0.0001")

    def test_matching_sub_dollar_tick_is_kept(self):
        stored = self._stored("0.0001")

        assert reconcile_equity_price_precision(stored, _flat(TQQQ_DAY, "0.1771")) is stored

    def test_sub_cent_tick_is_rebuilt_for_a_window_above_a_dollar(self):
        result = reconcile_equity_price_precision(
            self._stored("0.0001"), _flat(TQQQ_DAY, "41.2345")
        )

        assert result.price_increment == Price.from_str("0.0100")


def _rich_usd(precision: int, increment: str) -> Equity:
    """A stored USD equity with every optional constructor field set to a non-default."""
    return Equity(
        instrument_id=InstrumentId.from_str("TQQQ.NASDAQ"),
        raw_symbol=Symbol("TQQQ"),
        currency=USD,
        price_precision=precision,
        price_increment=Price.from_str(increment),
        lot_size=Quantity.from_int(100),
        ts_event=1,
        ts_init=2,
        max_quantity=Quantity.from_int(5000),
        min_quantity=Quantity.from_int(10),
        margin_init=Decimal("0.25"),
        margin_maint=Decimal("0.125"),
        maker_fee=Decimal("0.0001"),
        taker_fee=Decimal("0.0002"),
        isin="US74347X8314",
        tick_scheme_name="FOREX_3DECIMAL",
        info={"source": "ib", "con_id": 72539702},
    )


_TICK_FIELDS = ("price_precision", "price_increment", "tick_scheme_name")


def _all_but_tick(instrument: Equity) -> dict:
    """Every field Nautilus serialises, less the tick fields a correction moves or drops."""
    return {k: v for k, v in Equity.to_dict(instrument).items() if k not in _TICK_FIELDS}


@pytest.mark.unit
class TestDefaultPathKeepsStoredUsdFields:
    """A USD tick or precision correction re-pads the stored equity; nothing else changes."""

    @pytest.mark.parametrize(
        ("precision", "stored_tick", "prices", "want"),
        [
            (4, "0.0100", ("0.1771", "1.2345"), "0.0001"),  # sub-dollar window, same dp
            (4, "0.0001", ("41.2345",), "0.0100"),  # above a dollar, same dp
            (2, "0.01", ("41.2345", "0.5123"), "0.0001"),  # 2 dp stored, 4 dp sub-dollar bars
            (2, "0.01", ("187.1500",), "0.0100"),  # 2 dp stored, 4 dp bars above a dollar
        ],
    )
    def test_correction_changes_only_the_tick(self, precision, stored_tick, prices, want):
        stored = _rich_usd(precision, stored_tick)

        result = reconcile_equity_price_precision(stored, _flat(TQQQ_DAY, *prices))

        assert result.price_increment == Price.from_str(want)
        assert result.price_precision == 4
        assert result.tick_scheme_name is None  # the scheme would step on the stale grid
        assert _all_but_tick(result) == _all_but_tick(stored)

    @pytest.mark.parametrize(
        ("precision", "tick", "prices"),
        [(4, "0.0001", ("0.1771", "1.2345")), (4, "0.0100", ("41.2345",)), (2, "0.01", ("41.23",))],
    )
    def test_already_correct_equity_is_returned_unchanged(self, precision, tick, prices):
        stored = _rich_usd(precision, tick)

        assert reconcile_equity_price_precision(stored, _flat(TQQQ_DAY, *prices)) is stored


@pytest.mark.unit
class TestDefaultPathLeavesNonUsdEquities:
    """The US tick rule applies to USD equities only; a foreign listing keeps its own tick."""

    def _gbp(self, precision: int, increment: str) -> Equity:
        return Equity(
            instrument_id=InstrumentId.from_str("VOD.LSE"),
            raw_symbol=Symbol("VOD"),
            currency=GBP,
            price_precision=precision,
            price_increment=Price.from_str(increment),
            lot_size=Quantity.from_int(1),
            isin=None,
            ts_event=0,
            ts_init=0,
        )

    def test_matching_precision_non_usd_equity_is_kept(self):
        stored = self._gbp(2, "0.05")
        bars = _flat(BarType.from_str("VOD.LSE-1-DAY-LAST-EXTERNAL"), "72.15", "0.95")

        assert reconcile_equity_price_precision(stored, bars) is stored

    def test_precision_mismatched_non_usd_equity_keeps_its_currency_and_tick(self):
        stored = self._gbp(2, "0.05")
        bars = _flat(BarType.from_str("VOD.LSE-1-DAY-LAST-EXTERNAL"), "72.1500", "0.9500")

        result = reconcile_equity_price_precision(stored, bars)

        assert result.price_precision == 4
        assert result.price_increment == Price.from_str("0.0500")
        assert result.quote_currency == GBP
        assert result.id == stored.id

    def test_non_usd_tick_too_fine_for_the_bars_is_refused(self):
        stored = self._gbp(4, "0.0005")
        bars = _flat(BarType.from_str("VOD.LSE-1-DAY-LAST-EXTERNAL"), "72.15")

        with pytest.raises(ValueError, match="0.0005"):
            reconcile_equity_price_precision(stored, bars)

    def test_repad_keeps_every_other_field(self):
        stored = Equity(
            instrument_id=InstrumentId.from_str("VOD.LSE"),
            raw_symbol=Symbol("VOD"),
            currency=GBP,
            price_precision=2,
            price_increment=Price.from_str("0.05"),
            lot_size=Quantity.from_int(1),
            isin="GB00BH4HKS39",
            ts_event=1,
            ts_init=2,
            margin_init=Decimal("0.1"),
            margin_maint=Decimal("0.05"),
            maker_fee=Decimal("0.001"),
            taker_fee=Decimal("0.002"),
            max_quantity=Quantity.from_int(5000),
            min_quantity=Quantity.from_int(10),
            tick_scheme_name="FOREX_3DECIMAL",
            info={"source": "ib"},
        )

        result = repad_equity(stored, 4)

        assert result.price_precision == 4
        assert result.price_increment == Price.from_str("0.0500")
        assert result.tick_scheme_name is None
        assert _all_but_tick(result) == _all_but_tick(stored)


@pytest.mark.unit
class TestRepadEquityWithAnIncrement:
    def test_given_increment_replaces_the_tick_and_keeps_the_rest(self):
        stored = _rich_usd(4, "0.0100")

        result = repad_equity(stored, 4, Price.from_str("0.0001"))

        assert result.price_increment == Price.from_str("0.0001")
        assert _all_but_tick(result) == _all_but_tick(stored)

    def test_info_is_copied_not_shared(self):
        stored = _rich_usd(4, "0.0100")

        result = repad_equity(stored, 4, Price.from_str("0.0001"))
        result.info["added"] = True

        assert "added" not in stored.info
