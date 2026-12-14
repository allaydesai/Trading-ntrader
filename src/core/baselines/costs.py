"""What every simulated fill costs: the engine's IBKR equity commission and its fill slippage.

``commission`` reproduces ``IBKRCommissionModel.get_commission`` (``src/core/fee_models.py``)
with every term scaled by the run's cost multiplier, as ``IBKRCommissionModel.from_settings``
scales it: ``max(min, min(qty x per_share, notional x max_rate)) + qty x slippage_per_share``,
in dollars rounded to the cent like the engine's ``Money``. A unit test pins the two together.

**The one-tick slippage draw (task 1.3, settled by a component test).** The fill model is
built with ``prob_slippage=0.01`` (``make_fill_model``), and the engine *does* apply it to a
market order matched against bar data: on the default venue about 1 % of bar-driven market
fills land one tick worse than the bar's close (a buy one tick above, a sell one tick
below). ``CostSpec.slippage_prob`` therefore defaults to 0.01, and ``fill_prices`` makes the
same adverse one-tick move with that probability, from the baseline's own seeded generator
(never Python's ``random``, which the engine's fill model seeds).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

#: The engine's fill-model slippage probability for bar-driven market orders (task 1.3).
ENGINE_SLIPPAGE_PROB = 0.01


@dataclass(frozen=True)
class CostSpec:
    """The run's equity cost terms at a multiplier of 1, and the multiplier to scale them."""

    per_share: float = 0.005
    min_per_order: float = 1.0
    max_rate: float = 0.005
    slippage_per_share: float = 0.0
    multiplier: float = 1.0
    slippage_prob: float = ENGINE_SLIPPAGE_PROB
    tick_size: float = 0.01
    size_increment: float = 1.0

    def to_dict(self) -> dict[str, float]:
        return {k: float(v) for k, v in self.__dict__.items()}


def commission(qty: np.ndarray, price: np.ndarray, spec: CostSpec) -> np.ndarray:
    """Commission plus per-share slippage drag of each fill, in dollars (0 for no shares)."""
    qty = np.asarray(qty, dtype=float)
    price = np.asarray(price, dtype=float)
    m = spec.multiplier
    capped = np.minimum(qty * spec.per_share * m, qty * price * spec.max_rate * m)
    charged = np.maximum(spec.min_per_order * m, capped) + qty * spec.slippage_per_share * m
    # The engine's ``Money`` rounds the *float* of the exact decimal amount half away from
    # zero: $1.005 is the float 1.00499..., charged $1.00, while $61.725 is 61.72500...01,
    # charged $61.73. Rounding to 9 places first lands on that same float.
    cents = np.floor(np.round(charged, 9) * 100 + 0.5)
    return np.where(qty > 0, cents / 100, 0.0)


def fill_prices(
    raw: np.ndarray, *, buy: bool, spec: CostSpec, rng: np.random.Generator
) -> np.ndarray:
    """``raw`` prices moved one tick against the order with probability ``slippage_prob``."""
    raw = np.asarray(raw, dtype=float)
    if spec.slippage_prob <= 0:
        return raw.copy()
    slipped = rng.random(raw.shape) < spec.slippage_prob
    tick = spec.tick_size if buy else -spec.tick_size
    return raw + slipped * tick
