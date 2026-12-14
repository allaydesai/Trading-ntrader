"""Where the random trades go inside the window (design D6).

A trade holding ``L`` bars occupies ``L + 1`` bars, its entry signal bar through its exit
signal bar; trades never share a bar. ``usable`` is the number of bars a trade may occupy:
the window, less its final bar when a side fills at the next bar's open.

- ``random_long``: exact uniform placement over all non-overlapping arrangements (stars and
  bars), vectorized. With ``G`` free bars and ``k`` trades, choose ``k`` distinct slots out
  of ``G + k`` and subtract each slot's rank: the gaps before each trade. Trades keep their
  drawn order, so columns come out in entry order.
- ``random_long_trend``: a greedy random fill per iteration. The eligible bars are shuffled
  and each in turn is tried for the next unplaced trade; it is taken when the trade's bars
  are all free. Uniform placement under an eligibility mask has no closed form. The two
  variants' placement differs slightly; each is only ever compared with the strategy.

Either way an iteration that cannot fit every trade keeps the ones it placed and records the
rest as a shortfall (start ``-1``) instead of silently placing fewer.
"""

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Placement:
    """Entry signal bar per trade (``-1`` when unplaced) and the unplaced count per iteration."""

    starts: np.ndarray
    shortfall: np.ndarray


#: Random keys drawn at once: an intraday window is ~100k+ bars wide, so 1000 iterations in
#: one array would take gigabytes. Rows are drawn in order, so chunking changes no result.
_MAX_KEYS = 20_000_000


def _chunks(iterations: int, width: int) -> list[tuple[int, int]]:
    step = max(1, _MAX_KEYS // max(width, 1))
    return [(lo, step) for lo in range(0, iterations, step)]


def _choose(slots: np.ndarray, width: int, n: int, rng: np.random.Generator) -> np.ndarray:
    """Per row, ``n`` distinct slots below its ``slots`` bound, in random (key) order."""
    keys = rng.random((len(slots), width))
    keys[np.arange(width)[None, :] >= slots[:, None]] = np.inf
    chosen = (
        np.argpartition(keys, n - 1, axis=1)[:, :n]
        if width > n
        else np.tile(np.arange(width), (len(slots), 1))
    )
    order = np.argsort(np.take_along_axis(keys, chosen, axis=1), axis=1)
    return np.take_along_axis(chosen, order, axis=1)


def random_long(lengths: np.ndarray, *, usable: int, rng: np.random.Generator) -> Placement:
    """Uniform non-overlapping placement of ``(iterations, n)`` trades of ``lengths`` bars."""
    lengths = np.asarray(lengths, dtype=np.int64)
    iterations, n = lengths.shape
    if n == 0:
        return Placement(np.zeros((iterations, 0), np.int64), np.zeros(iterations, np.int64))
    occupied = np.cumsum(lengths + 1, axis=1)
    fits = np.sum(occupied <= usable, axis=1)  # the leading trades that fit
    used = np.where(fits > 0, occupied[np.arange(iterations), np.maximum(fits - 1, 0)], 0)
    slots = usable - used + fits  # G + k per iteration
    width = max(int(slots.max()), n)
    chosen = np.concatenate(
        [_choose(slots[lo : lo + step], width, n, rng) for lo, step in _chunks(iterations, width)]
    )
    placed = np.arange(n)[None, :] < fits[:, None]
    slot = np.sort(np.where(placed, chosen, np.iinfo(np.int64).max), axis=1)
    gaps = slot - np.arange(n)[None, :]
    starts = np.where(placed, gaps + occupied - (lengths + 1), -1)
    return Placement(starts, n - fits)


def random_long_trend(
    lengths: np.ndarray, eligible: np.ndarray, *, usable: int, rng: np.random.Generator
) -> Placement:
    """Greedy random placement of trades whose entry bar must be ``eligible``."""
    lengths = np.asarray(lengths, dtype=np.int64)
    iterations, n = lengths.shape
    candidates = np.flatnonzero(np.asarray(eligible[:usable], dtype=bool))
    starts = np.full((iterations, n), -1, dtype=np.int64)
    shortfall = np.zeros(iterations, dtype=np.int64)
    for i in range(iterations):
        row = lengths[i].tolist()
        taken = bytearray(usable)
        out = starts[i]
        k = 0
        for c in rng.permutation(candidates).tolist():
            if k == n:
                break
            end = c + row[k] + 1
            if end <= usable and taken.find(1, c, end) == -1:
                taken[c:end] = b"\x01" * (end - c)
                out[k] = c
                k += 1
        shortfall[i] = n - k
    return Placement(starts, shortfall)
