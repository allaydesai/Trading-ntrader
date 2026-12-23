"""The streamed series writer's checks: the tally, the footer count and sampled read-back."""

import pytest
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from src.services.firstrate.series_writer import (
    INCOMPLETE_MARKER,
    SeriesTally,
    bar_directory,
    rewrite_pending,
    series_complete,
    verify_series,
)

pytestmark = pytest.mark.unit

BAR_TYPE = BarType.from_str("SPY.ARCA-1-MINUTE-LAST-EXTERNAL")
MINUTE_NS = 60 * 1_000_000_000


def bar(index: int, close: str = "10.00") -> Bar:
    ts = 1_700_000_000_000_000_000 + index * MINUTE_NS
    price = Price.from_str(close)
    return Bar(BAR_TYPE, price, price, price, price, Quantity.from_str("5"), ts, ts)


@pytest.fixture()
def catalog(tmp_path):
    return ParquetDataCatalog(str(tmp_path / "catalog"))


def tally_of(*chunks: list[Bar]) -> SeriesTally:
    tally = SeriesTally()
    for chunk in chunks:
        tally.add(chunk, 0)
    return tally


class TestTally:
    def test_counts_and_ends_without_holding_the_bars(self):
        tally = tally_of([bar(0), bar(1), bar(2)], [bar(3)])
        assert (tally.count, tally.first_ns, tally.last_ns) == (4, bar(0).ts_init, bar(3).ts_init)
        assert len(tally.edges) == 3  # each chunk's first and last bar only

    def test_samples_spread_across_chunks_and_keep_both_ends(self):
        tally = tally_of(*([bar(i * 10), bar(i * 10 + 9)] for i in range(10)))
        picked = tally.samples(5)
        assert len(picked) == 5
        assert picked[0].ts_init == tally.first_ns and picked[-1].ts_init == tally.last_ns

    def test_out_of_order_rows_are_totalled(self):
        tally = SeriesTally()
        tally.add([], 2)
        tally.add([bar(0)], 3)
        assert tally.out_of_order == 5


class TestVerifySeries:
    def write(self, catalog, *chunks):
        for chunk in chunks:
            catalog.write_data(chunk)

    def test_a_faithful_series_verifies(self, catalog):
        chunks = [[bar(0), bar(1)], [bar(2), bar(3)]]
        self.write(catalog, *chunks)
        assert verify_series(catalog, BAR_TYPE, tally_of(*chunks), 12) is None

    def test_a_missing_part_fails_the_footer_count(self, catalog):
        chunks = [[bar(0), bar(1)], [bar(2), bar(3)]]
        self.write(catalog, *chunks)
        sorted(bar_directory(catalog, BAR_TYPE).glob("*.parquet"))[-1].unlink()
        reason = verify_series(catalog, BAR_TYPE, tally_of(*chunks), 12)
        assert reason == "Row count mismatch: wrote 4, Parquet footers hold 2"

    def test_a_changed_bar_fails_the_sampled_read_back(self, catalog):
        self.write(catalog, [bar(0, "10.00"), bar(1, "10.00")])
        expected = tally_of([bar(0, "10.00"), bar(1, "11.00")])  # the last bar differs on disk
        assert "Sample point validation failed" in verify_series(catalog, BAR_TYPE, expected, 12)

    def test_a_precision_change_is_caught_even_when_the_values_are_equal(self, catalog):
        self.write(catalog, [bar(0, "10.00")])
        reason = verify_series(catalog, BAR_TYPE, tally_of([bar(0, "10.000")]), 12)
        assert reason is not None and reason.startswith("Precision mismatch")


class TestSeriesComplete:
    def test_marker_footers_and_recorded_count(self, tmp_path, catalog):
        directory = bar_directory(catalog, BAR_TYPE)
        catalog.write_data([bar(0), bar(1)])
        assert series_complete(directory, 2) and not rewrite_pending(directory)
        assert not series_complete(directory, 3)  # the recorded count disagrees
        (directory / INCOMPLETE_MARKER).touch()
        assert rewrite_pending(directory) and not series_complete(directory, 2)

    def test_a_damaged_footer_is_incomplete_not_an_error(self, catalog):
        catalog.write_data([bar(0)])
        directory = bar_directory(catalog, BAR_TYPE)
        next(directory.glob("*.parquet")).write_bytes(b"not parquet")
        assert not series_complete(directory, 1)


def test_a_sample_size_of_one_keeps_the_first_edge():
    tally = tally_of([bar(0), bar(1)], [bar(2), bar(3)])
    assert [b.ts_init for b in tally.samples(1)] == [bar(0).ts_init]
