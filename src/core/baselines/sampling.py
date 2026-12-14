"""What each random trade mirrors: a strategy trade's holding period and entry notional.

Pairs are drawn jointly, with replacement, so short holds keep their own sizes (design D5).
Notional, not share count, is mirrored: a fixed share count on a stock whose price moved 5x
over the window would weight random trades by when they happened to land.
"""

import numpy as np


def draw_pairs(
    holding: np.ndarray, notional: np.ndarray, *, iterations: int, n: int, rng: np.random.Generator
) -> tuple[np.ndarray, np.ndarray]:
    """``(iterations, n)`` arrays of holding bars and entry notionals, drawn as pairs."""
    picks = rng.integers(0, len(holding), size=(iterations, n))
    return np.asarray(holding, dtype=np.int64)[picks], np.asarray(notional, dtype=float)[picks]


def quantities(notional: np.ndarray, entry_price: np.ndarray, increment: float) -> np.ndarray:
    """Shares bought by ``notional`` at ``entry_price``, floored to the size increment."""
    raw = np.asarray(notional, dtype=float) / np.asarray(entry_price, dtype=float) / increment
    # A hair of tolerance so 1000 / 10 = 99.99999... still buys 100 shares.
    return np.floor(raw + 1e-9) * increment
