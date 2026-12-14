"""The baseline's cost function is the engine's IBKR commission model, to the cent."""

from decimal import Decimal
from itertools import product

import numpy as np
import pytest
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from src.core.baselines.costs import CostSpec, commission, fill_prices
from src.core.fee_models import IBKRCommissionModel

pytestmark = pytest.mark.unit

INSTRUMENT = TestInstrumentProvider.equity("SPY", "XNAS")
QTYS = [1, 7, 100, 199, 200, 201, 1_000, 12_345, 1_000_000]
PRICES = [1.0, 2.37, 10.0, 99.99, 250.5, 1000.0]


@pytest.mark.parametrize("multiplier,slip", list(product([0, 1, 2], [0, 0.01])))
def test_commission_matches_the_engine_fee_model_to_the_cent(multiplier, slip):
    scale = Decimal(str(multiplier))
    model = IBKRCommissionModel(
        commission_per_share=Decimal("0.005") * scale,
        min_per_order=Decimal("1.00") * scale,
        max_rate=Decimal("0.005") * scale,
        slippage_per_share=Decimal(str(slip)) * scale,
    )
    spec = CostSpec(slippage_per_share=slip, multiplier=float(multiplier))
    for qty, price in product(QTYS, PRICES):
        expected = model.get_commission(None, Quantity.from_int(qty), Price(price, 2), INSTRUMENT)
        got = commission(np.array([float(qty)]), np.array([price]), spec)[0]
        assert got == pytest.approx(expected.as_double(), abs=0.005 + 1e-9), (qty, price)


def test_commission_is_zero_for_a_zero_quantity():
    assert commission(np.array([0.0]), np.array([10.0]), CostSpec())[0] == 0.0


def test_cost_multiplier_doubles_every_term():
    qty, price = np.array([10_000.0]), np.array([50.0])
    one = commission(qty, price, CostSpec(slippage_per_share=0.01))
    two = commission(qty, price, CostSpec(slippage_per_share=0.01, multiplier=2.0))
    assert two[0] == pytest.approx(2 * one[0])


def test_fill_prices_slip_one_tick_against_the_order_when_drawn():
    raw = np.full(10_000, 100.0)
    rng = np.random.default_rng(1)
    spec = CostSpec(slippage_prob=0.5, tick_size=0.01)
    buys = fill_prices(raw, buy=True, spec=spec, rng=rng)
    sells = fill_prices(raw, buy=False, spec=spec, rng=rng)
    assert set(np.round(buys, 2)) == {100.0, 100.01}
    assert set(np.round(sells, 2)) == {100.0, 99.99}
    assert 0.45 < (buys > 100).mean() < 0.55


def test_no_slippage_draw_when_the_probability_is_zero():
    raw = np.full(100, 100.0)
    rng = np.random.default_rng(1)
    state = rng.bit_generator.state
    out = fill_prices(raw, buy=True, spec=CostSpec(slippage_prob=0.0), rng=rng)
    assert (out == raw).all()
    assert rng.bit_generator.state == state
