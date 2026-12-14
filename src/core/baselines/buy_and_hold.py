"""Buy-and-hold on the run's own bars: the second reference line (design D9).

Buys at the first bar's close with the strategy's median entry notional and sells at the
last bar's close, charged by the same cost function as every other simulated trade (without
the random one-tick draw: a single deterministic reference). Computed here, not as a second
engine run, so it is always present and costs nothing.
"""

import numpy as np

from src.core.baselines.costs import CostSpec
from src.core.baselines.inputs import BarSeries
from src.core.baselines.metrics import TradeBook, compute_metrics
from src.core.baselines.sampling import quantities


def buy_and_hold(
    bars: BarSeries, entry_notionals: np.ndarray, spec: CostSpec, start: float
) -> dict[str, float]:
    """The eight metrics of one trade held from the first close to the last."""
    notional = float(np.median(entry_notionals))
    first, last = bars.close[0], bars.close[-1]
    qty = quantities(np.array([notional]), np.array([first]), spec.size_increment)
    book = TradeBook(
        entry_bar=np.array([[0]]),
        exit_bar=np.array([[len(bars) - 1]]),
        qty=qty.reshape(1, 1),
        entry_px=np.array([[first]]),
        exit_px=np.array([[last]]),
    )
    return {k: float(v[0]) for k, v in compute_metrics(bars, book, spec, start).items()}
