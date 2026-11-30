"""Continuous futures instrument construction (futures M1)."""

from decimal import Decimal

import pandas as pd
import pytest
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AssetClass
from nautilus_trader.model.instruments import FuturesContract
from nautilus_trader.model.objects import Price, Quantity

from src.services.futures.contract_specs import get_contract_spec
from src.services.futures.instrument_builder import (
    CONTINUOUS_ACTIVATION_NS,
    CONTINUOUS_EXPIRATION_NS,
    build_futures_contract,
    continuous_instrument_id,
)

pytestmark = pytest.mark.component

CASES = {
    # root: (instrument id, nautilus asset class, multiplier, increment = the exchange tick
    # at the continuous series' precision; CL's 0.01 is padded to its 3-dp data)
    "ES": ("ES.CME", AssetClass.INDEX, 50, "0.25"),
    "NQ": ("NQ.CME", AssetClass.INDEX, 20, "0.25"),
    "CL": ("CL.NYMEX", AssetClass.COMMODITY, 1000, "0.010"),
    "GC": ("GC.COMEX", AssetClass.COMMODITY, 100, "0.1"),
    "ZN": ("ZN.CBOT", AssetClass.DEBT, 1000, "0.015625"),
}

# Dollar value of one tick per contract, from the exchange contract specs (CME Group):
# ES 0.25 x $50, NQ 0.25 x $20, CL 0.01 x 1,000 bbl, GC 0.10 x 100 oz, ZN 1/64 x $1,000.
TICK_VALUE_USD = {
    "ES": Decimal("12.50"),
    "NQ": Decimal("5.00"),
    "CL": Decimal("10.00"),
    "GC": Decimal("10.00"),
    "ZN": Decimal("15.625"),
}


@pytest.mark.parametrize("root", sorted(CASES))
def test_builds_valid_continuous_contract(root):
    inst_id, asset_class, mult, increment = CASES[root]
    spec = get_contract_spec(root)

    contract = build_futures_contract(spec)

    assert isinstance(contract, FuturesContract)
    assert str(contract.id) == inst_id
    assert contract.raw_symbol.value == root
    assert contract.asset_class == asset_class
    assert contract.multiplier == Quantity.from_int(mult)
    assert contract.price_increment == Price.from_str(increment)
    assert contract.price_precision == spec.continuous_price_precision
    assert contract.quote_currency.code == "USD"
    assert contract.underlying == spec.underlying
    assert contract.lot_size == Quantity.from_int(1)
    assert contract.size_precision == 0
    assert contract.activation_ns == CONTINUOUS_ACTIVATION_NS
    assert contract.expiration_ns == CONTINUOUS_EXPIRATION_NS


@pytest.mark.parametrize("root", sorted(CASES))
def test_increment_is_the_exchange_tick(root):
    """The tick comes from the root's spec, never from the bars' decimals."""
    spec = get_contract_spec(root)
    contract = build_futures_contract(spec)
    assert contract.price_increment.as_decimal() == spec.tick_size


@pytest.mark.parametrize("root", sorted(TICK_VALUE_USD))
def test_tick_times_multiplier_is_the_exchange_tick_value(root):
    contract = build_futures_contract(get_contract_spec(root))
    tick_value = contract.price_increment.as_decimal() * contract.multiplier.as_decimal()
    assert tick_value == TICK_VALUE_USD[root]


def test_continuous_window_never_expires_on_history():
    assert CONTINUOUS_ACTIVATION_NS == 0
    assert CONTINUOUS_EXPIRATION_NS == pd.Timestamp("2100-01-01", tz="UTC").value


def test_info_records_kind_and_dollar_economics():
    spec = get_contract_spec("ES")
    info = build_futures_contract(spec).info
    assert info["contract_kind"] == "continuous"
    assert info["adjustment"] == "ratio"
    assert info["tick_size"] == "0.25"
    assert info["margin_initial_usd"] == str(spec.margin.initial_usd)
    assert info["margin_maintenance_usd"] == str(spec.margin.maintenance_usd)
    assert info["margin_as_of"] == spec.margin.as_of.isoformat()
    assert info["commission_per_contract_usd"] == str(spec.commission_per_contract_usd)
    assert info["ib"]["sec_type"] == "FUT"
    assert info["ib"]["trading_class"] == "ES"


def test_continuous_instrument_id():
    assert str(continuous_instrument_id(get_contract_spec("GC"))) == "GC.COMEX"


def test_margins_unset_without_reference_price():
    contract = build_futures_contract(get_contract_spec("ES"))
    assert contract.margin_init == Decimal(0)
    assert contract.margin_maint == Decimal(0)


def test_margins_converted_with_reference_price():
    spec = get_contract_spec("ES")
    contract = build_futures_contract(spec, reference_price=Decimal("5000"))
    notional = Decimal("5000") * spec.multiplier
    assert contract.margin_init == pytest.approx(spec.margin.initial_usd / notional)
    assert contract.margin_maint == pytest.approx(spec.margin.maintenance_usd / notional)


def test_non_positive_reference_price_rejected():
    with pytest.raises(ValueError, match="reference_price"):
        build_futures_contract(get_contract_spec("ES"), reference_price=Decimal("0"))


def test_precision_override_pads_the_tick():
    contract = build_futures_contract(get_contract_spec("ES"), price_precision=4)
    assert contract.price_precision == 4
    assert contract.price_increment == Price.from_str("0.2500")


def test_precision_too_coarse_for_the_tick_rejected():
    """ES bars at 1 dp cannot carry a 0.25 tick; refuse rather than fall back to 0.1."""
    with pytest.raises(ValueError, match=r"ES.*0\.25"):
        build_futures_contract(get_contract_spec("ES"), price_precision=1)


def test_negative_precision_rejected():
    with pytest.raises(ValueError, match="price_precision"):
        build_futures_contract(get_contract_spec("ES"), price_precision=-1)


def test_explicit_matching_nautilus_id_accepted():
    contract = build_futures_contract(get_contract_spec("CL"), nautilus_id="CL.NYMEX")
    assert str(contract.id) == "CL.NYMEX"


@pytest.mark.parametrize("bad_id", ["CL.CME", "NQ.NYMEX"])
def test_nautilus_id_disagreeing_with_spec_rejected(bad_id):
    with pytest.raises(ValueError, match="does not match"):
        build_futures_contract(get_contract_spec("CL"), nautilus_id=bad_id)


def test_bar_at_contract_precision_is_accepted():
    """A bar priced at the contract's precision matches it (what the engine checks)."""
    contract = build_futures_contract(get_contract_spec("ZN"))
    bar_type = BarType.from_str("ZN.CBOT-1-HOUR-LAST-EXTERNAL")
    px = Price.from_str("82.708329")
    bar = Bar(bar_type, px, px, px, px, Quantity.from_int(837), 0, 0)
    assert bar.open.precision == contract.price_precision
    assert bar.bar_type.instrument_id == contract.id


def test_fractional_multiplier_keeps_its_precision():
    spec = get_contract_spec("ES").model_copy(update={"multiplier": Decimal("12.5")})
    contract = build_futures_contract(spec)
    assert contract.multiplier.as_decimal() == Decimal("12.5")
