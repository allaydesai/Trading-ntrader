"""Streamed writing and verification of one FirstRate bar series (shared by every importer).

A series is never held whole. A parser yields bar batches (``iter_chunks``) and
:func:`write_series` writes one Parquet part per batch, so peak memory depends on the batch
size, not the file size. The futures, FX, crypto and stock/ETF importers all write and verify
through here:

1. :func:`write_series` reads the source up to its first valid bar *before* anything on disk
   changes (an unreadable or bar-less file leaves the existing series untouched), then drops
   the bar type's existing parts and writes the new ones, leaving :data:`INCOMPLETE_MARKER`
   behind until the caller has verified and recorded the series;
2. :func:`verify_series` checks the row count from the Parquet footers and a handful of bars
   read back by timestamp, never the whole series;
3. :func:`record_timeframe` (and :func:`record_coverage` for the shared range end) stamp the
   verified counts and first/last bar onto the ``catalog_instruments`` row.

A series therefore has one Parquet part per batch (a 1-minute ETF of 4.6M rows is ~19 parts at
the default 250k rows): readers must list the bar type's directory, never assume a single file.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import pyarrow.parquet as pq  # type: ignore[import-untyped]  # pyarrow ships no stubs
from nautilus_trader.model.data import Bar, BarType

from src.db.models.catalog_instrument import CatalogInstrument
from src.models.catalog import ValidationResult
from src.services.firstrate.coverage import (
    TIMEFRAME_END_FIELDS,
    bar_count_field_for_timeframe,
    date_range_end_field_for_timeframe,
    earliest_start,
    from_ns,
    start_field_for_timeframe,
)
from src.services.firstrate.parsers.base import BarChunk

if TYPE_CHECKING:
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

#: Bars read back by timestamp to verify a write (first and last always included).
DEFAULT_SAMPLE_SIZE = 12

#: Touched in a bar type's directory before its parts are deleted and removed only once the
#: rewrite is verified and recorded. Nautilus only lists ``*.parquet``, so it is ignored there.
INCOMPLETE_MARKER = ".import-incomplete"


class ChunkedParser(Protocol):
    """What :func:`write_series` needs of a parser: ascending, non-overlapping batches.

    ``last_validation`` totals the raw-row integrity checks of every batch yielded so far.
    """

    last_validation: ValidationResult | None

    def iter_chunks(
        self, file_path: Path, bar_type: BarType, price_precision: int | None = None
    ) -> Iterator[BarChunk]: ...


@dataclass
class SeriesTally:
    """What a streamed write produced, without holding the bars."""

    count: int = 0
    first_ns: int | None = None
    last_ns: int | None = None
    out_of_order: int = 0
    edges: list[Bar] = field(default_factory=list)

    def add(self, bars: list[Bar], out_of_order: int) -> None:
        self.out_of_order += out_of_order
        if not bars:
            return
        self.count += len(bars)
        self.first_ns = bars[0].ts_init if self.first_ns is None else self.first_ns
        self.last_ns = bars[-1].ts_init
        self.edges.extend([bars[0], bars[-1]] if len(bars) > 1 else [bars[0]])

    def samples(self, limit: int) -> list[Bar]:
        """Up to ``limit`` chunk-edge bars spread evenly, always the first and last."""
        if len(self.edges) <= limit:
            return list(self.edges)
        if limit < 2:
            return [self.edges[0]]
        step = (len(self.edges) - 1) / (limit - 1)
        return [self.edges[round(i * step)] for i in range(limit)]


def urisafe(identifier: BarType | str) -> str:
    """The directory name Nautilus' catalog uses for an id: ``/`` removed.

    Mirrors ``nautilus_trader.persistence.funcs.urisafe_identifier`` (1.219+), which older
    Nautilus versions allowed by ``pyproject.toml`` do not export.
    """
    return str(identifier).replace("/", "")


def bar_directory(catalog: ParquetDataCatalog, bar_type: BarType | str) -> Path:
    """``{catalog}/data/bar/{bar_type}`` where Nautilus writes a bar type's parts.

    Nautilus drops ``/`` from the directory name (``EUR/USD.IDEALPRO-...`` is written to
    ``EURUSD.IDEALPRO-...``, see :func:`urisafe`); futures ids carry none, so their path is
    unchanged.
    """
    return Path(catalog.path) / "data" / "bar" / urisafe(bar_type)


def rows_on_disk(directory: Path) -> int:
    """Total rows across a bar type's Parquet parts, read from the footers only."""
    if not directory.is_dir():
        return 0
    return sum(pq.read_metadata(part).num_rows for part in directory.glob("*.parquet"))


def rewrite_pending(directory: Path) -> bool:
    """True when a rewrite of this bar type started and was never recorded as complete."""
    return (directory / INCOMPLETE_MARKER).exists()


def series_complete(directory: Path, recorded: int) -> bool:
    """True when no rewrite is pending and the readable footers hold ``recorded`` rows.

    A rewrite that died after the delete leaves the marker behind (even if the parts it
    managed to write happen to add up to the old count); a damaged footer counts as
    incomplete so the series is rewritten instead of failing on every run.
    """
    if rewrite_pending(directory):
        return False
    try:
        return rows_on_disk(directory) == recorded
    except (OSError, ValueError):  # pyarrow.ArrowInvalid is a ValueError
        return False


def read_until_first_bar(chunks: Iterator[BarChunk]) -> list[BarChunk]:
    """Chunks consumed up to and including the first that holds a bar.

    Never empty: a source with no bar yields one empty stand-in chunk, so the caller's
    ``head[-1].bars`` is falsy exactly when the whole source parsed to nothing.
    """
    head: list[BarChunk] = []
    for chunk in chunks:
        head.append(chunk)
        if chunk.bars:
            return head
    return head or [BarChunk(bars=[], row_count=0)]


def write_series(
    catalog: ParquetDataCatalog,
    parser: ChunkedParser,
    file_path: Path,
    bar_type: BarType,
    precision: int | None,
) -> SeriesTally:
    """Replace ``bar_type``'s parts with the file's bars, one Parquet part per chunk.

    The source is read up to its first valid bar before anything on disk changes: a missing
    or unreadable file raises, and one with no valid bar returns an empty tally, both with
    the existing parts (and no marker) left in place. Otherwise leaves
    :data:`INCOMPLETE_MARKER` in place; the caller removes it once verified.

    ``precision`` fixes the price precision of every bar; ``None`` lets the parser derive it
    from the file (the stock/ETF parser emits the widest precision the file carries).
    """
    chunks = parser.iter_chunks(file_path, bar_type, precision)
    head = read_until_first_bar(chunks)
    tally = SeriesTally()
    if not head[-1].bars:  # nothing to write: refuse before the delete below
        for chunk in head:
            tally.add(chunk.bars, chunk.out_of_order)
        return tally
    directory = bar_directory(catalog, bar_type)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / INCOMPLETE_MARKER).touch()
    catalog.delete_data_range(data_cls=Bar, identifier=str(bar_type))
    for chunk in chain(head, chunks):
        if chunk.bars:
            catalog.write_data(chunk.bars)
        tally.add(chunk.bars, chunk.out_of_order)
    return tally


def bars_match(a: Bar, b: Bar) -> bool:
    """Check if two bars have identical OHLCV and timestamp values."""
    return (
        a.ts_init == b.ts_init
        and a.open == b.open
        and a.high == b.high
        and a.low == b.low
        and a.close == b.close
        and a.volume == b.volume
    )


def verify_series(
    catalog: ParquetDataCatalog, bar_type: BarType, tally: SeriesTally, sample_size: int
) -> str | None:
    """``None`` when the written series checks out, else the failure reason."""
    on_disk = rows_on_disk(bar_directory(catalog, bar_type))
    if on_disk != tally.count:
        return f"Row count mismatch: wrote {tally.count}, Parquet footers hold {on_disk}"
    for expected in tally.samples(sample_size):
        ts = expected.ts_init
        found = catalog.bars(bar_types=[str(bar_type)], start=ts, end=ts)
        if len(found) != 1 or not bars_match(expected, found[0]):
            return f"Sample point validation failed at ts={ts}"
        if found[0].open.precision != expected.open.precision:
            return f"Precision mismatch at ts={ts}: {found[0].open.precision}"
    return None


def record_timeframe(row: CatalogInstrument, timeframe: str, tally: SeriesTally) -> None:
    """Stamp this timeframe's count, first bar (and the shared start) and last bar on the row."""
    assert tally.first_ns is not None and tally.last_ns is not None
    setattr(row, start_field_for_timeframe(timeframe), from_ns(tally.first_ns))
    row.date_range_start = earliest_start(row)
    setattr(row, date_range_end_field_for_timeframe(timeframe), from_ns(tally.last_ns))
    setattr(row, bar_count_field_for_timeframe(timeframe), tally.count)


def record_coverage(row: CatalogInstrument, timeframe: str, tally: SeriesTally) -> None:
    """:func:`record_timeframe`, and the shared end is the latest of the timeframes' ends."""
    record_timeframe(row, timeframe, tally)
    ends = [getattr(row, name) for name in TIMEFRAME_END_FIELDS.values()]
    row.date_range_end = max(end for end in ends if end is not None)
