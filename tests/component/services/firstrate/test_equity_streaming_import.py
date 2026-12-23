"""The stock/ETF import streams a file into one Parquet part per chunk, with the real parser.

Peak memory depends on the chunk size, so a series is many parts: these tests pin what must
survive that (the same bars, the metadata written only after verification, the marker that
makes a crashed rewrite re-import, an empty source that leaves the series alone).
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import structlog
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.identifiers import InstrumentId

from src.models.catalog import AssetClass
from src.services.firstrate.catalog_manager import CatalogManager
from src.services.firstrate.import_service import ImportService
from src.services.firstrate.series_writer import INCOMPLETE_MARKER, bar_directory
from tests.component.services.firstrate._legacy_equity_parser import legacy_parse

pytestmark = pytest.mark.component

CATALOG = "firstrate-etf"
MINUTE = "1-MINUTE-LAST"
BAR_TYPE = BarType.from_str(f"SPY.ARCA-{MINUTE}-EXTERNAL")
CHUNK = 40


class Rows:
    """A stand-in for ``MetadataService`` that keeps one real-attribute row per ticker."""

    def __init__(self) -> None:
        self.rows: dict[str, SimpleNamespace] = {}
        self.upserts = 0

    def row(self, ticker: str) -> SimpleNamespace:
        if ticker not in self.rows:
            fields = {
                f"{kind}_{name}": None if kind != "bar_count" else 0
                for kind in ("date_range_start", "date_range_end", "bar_count")
                for name in ("daily", "hourly", "minute", "5min", "30min")
            }
            self.rows[ticker] = SimpleNamespace(
                ticker=ticker,
                catalog_name=CATALOG,
                nautilus_id=f"{ticker}.ARCA",
                exchange="ARCA",
                date_range_start=None,
                date_range_end=None,
                **fields,
            )
        return self.rows[ticker]

    def get_instrument_sync(self, catalog: str, ticker: str):
        return self.row(ticker)

    def upsert_instrument_sync(self, row):
        self.upserts += 1
        return row


def mapper() -> MagicMock:
    mock = MagicMock()
    mock.is_loaded.return_value = True
    mock.resolve_instrument_id.side_effect = lambda ticker, _c: InstrumentId.from_str(
        f"{ticker}.ARCA"
    )
    return mock


def minute_rows(first: datetime, count: int, close: str = "100.50") -> list[str]:
    return [
        f"{first + timedelta(minutes=i):%Y-%m-%d %H:%M:%S},100.25,101.5,99.75,{close},{1000 + i}"
        for i in range(count)
    ]


@pytest.fixture()
def env(tmp_path):
    base = tmp_path / "catalogs"
    base.mkdir()
    (base / CATALOG).mkdir()
    source = tmp_path / "source" / "S"
    source.mkdir(parents=True)
    metadata = Rows()
    manager = CatalogManager(base)
    service = ImportService(manager, metadata, mapper(), chunk_rows=CHUNK, sample_size=6)
    return SimpleNamespace(
        service=service,
        metadata=metadata,
        catalog=manager.resolve_catalog(CATALOG),
        file=source / "SPY_full_1min_adjsplitdiv.txt",
        root=source.parent,
    )


def run(env):
    return env.service.import_directory(env.root, CATALOG, AssetClass.ETF, MINUTE)


def parts(env) -> list:
    return sorted(bar_directory(env.catalog, BAR_TYPE).glob("*.parquet"))


def on_disk(env) -> list[Bar]:
    return env.catalog.bars(bar_types=[str(BAR_TYPE)])


def signature(bars) -> list[tuple]:
    return [
        (b.ts_init, str(b.open), str(b.high), str(b.low), str(b.close), str(b.volume)) for b in bars
    ]


class TestStreamedImport:
    def test_one_part_per_chunk_with_the_same_bars_as_a_whole_file_parse(self, env):
        rows = minute_rows(datetime(2024, 5, 6, 9, 30), 130)
        rows[10] = rows[10].replace("100.25,", "100.2,")  # mixed decimals: file precision 2
        env.file.write_text("\n".join(rows) + "\n")

        [result] = run(env)

        assert result.status == "success" and result.outcome == "new"
        assert result.row_count == 130
        assert len(parts(env)) == 4  # ceil(130 / 40)
        assert signature(on_disk(env)) == signature(legacy_parse(env.file, BAR_TYPE)[0])
        assert not (bar_directory(env.catalog, BAR_TYPE) / INCOMPLETE_MARKER).exists()

    def test_metadata_is_written_from_the_tally_once_verified(self, env):
        env.file.write_text("\n".join(minute_rows(datetime(2024, 5, 6, 9, 30), 90)) + "\n")

        run(env)

        row = env.metadata.row("SPY")
        first = datetime(2024, 5, 6, 13, 31, tzinfo=timezone.utc)  # 09:30 ET open -> 09:31 close
        last = first + timedelta(minutes=89)
        assert row.bar_count_minute == 90
        assert row.date_range_start_minute == row.date_range_start == first
        assert row.date_range_end_minute == row.date_range_end == last
        assert env.metadata.upserts == 1

    def test_a_correction_repeated_later_in_the_file_wins_across_chunks(self, env):
        rows = minute_rows(datetime(2024, 5, 6, 9, 30), 100)
        repeat = minute_rows(datetime(2024, 5, 6, 9, 30), 100, close="100.75")[60:]
        env.file.write_text("\n".join(rows + repeat) + "\n")

        [result] = run(env)

        assert result.row_count == 100
        bars = on_disk(env)
        assert [str(b.close) for b in bars[:60]] == ["100.50"] * 60
        assert [str(b.close) for b in bars[60:]] == ["100.75"] * 40

    def test_invalid_rows_are_counted_across_every_chunk(self, env):
        rows = minute_rows(datetime(2024, 5, 6, 9, 30), 120)
        for index in (5, 50, 51, 115):  # high < low, in three different chunks
            rows[index] = rows[index].replace("101.5,99.75", "99.0,100.0")
        env.file.write_text("\n".join(rows) + "\n")

        with structlog.testing.capture_logs() as logs:
            [result] = run(env)

        assert result.status == "success"
        assert result.row_count == 116
        assert result.warnings and all("high" in w for w in result.warnings[:4])
        flagged = [e for e in logs if e["event"] == "ohlc_sanity_flagged"]
        assert [e["invalid_rows"] for e in flagged] == [4]


class TestCrashSafety:
    def test_an_interrupted_write_leaves_the_marker_and_the_old_metadata(self, env):
        env.file.write_text("\n".join(minute_rows(datetime(2024, 5, 6, 9, 30), 90)) + "\n")
        calls = {"n": 0}
        real = env.catalog.write_data

        def dies_on_the_second_part(bars):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full")
            return real(bars)

        with patch.object(env.catalog, "write_data", side_effect=dies_on_the_second_part):
            [result] = run(env)

        assert result.status == "failed" and "disk full" in result.error
        assert (bar_directory(env.catalog, BAR_TYPE) / INCOMPLETE_MARKER).exists()
        assert env.metadata.upserts == 0

    def test_the_next_run_reimports_a_series_left_incomplete(self, env):
        env.file.write_text("\n".join(minute_rows(datetime(2024, 5, 6, 9, 30), 90)) + "\n")
        run(env)
        whole = signature(on_disk(env))

        # The state a crash leaves after the delete: parts missing, marker present, metadata
        # untouched and still saying "complete", source unchanged.
        directory = bar_directory(env.catalog, BAR_TYPE)
        parts(env)[-1].unlink()
        (directory / INCOMPLETE_MARKER).touch()
        assert len(on_disk(env)) < 90

        [result] = run(env)

        assert result.status == "success" and result.outcome == "reimported"
        assert signature(on_disk(env)) == whole
        assert not (directory / INCOMPLETE_MARKER).exists()
        [again] = run(env)
        assert again.outcome == "skipped"  # healed: a clean series is trusted again


class TestNothingToImport:
    @pytest.mark.parametrize("body", ["", "\n\n  \r\n", "not,a,bar,file\nx,y,z,1,2,3\n"])
    def test_a_source_with_no_bars_keeps_the_existing_series(self, env, body):
        env.file.write_text("\n".join(minute_rows(datetime(2024, 5, 6, 9, 30), 90)) + "\n")
        run(env)
        before = signature(on_disk(env))
        env.metadata.row("SPY").date_range_end_minute = None  # force a re-import attempt
        env.file.write_text(body)

        [result] = run(env)

        assert result.status == "failed"
        assert result.error == "No bars parsed from file"
        assert signature(on_disk(env)) == before
        assert not (bar_directory(env.catalog, BAR_TYPE) / INCOMPLETE_MARKER).exists()

    def test_an_undecodable_file_fails_before_the_series_is_touched(self, env):
        env.file.write_text("\n".join(minute_rows(datetime(2024, 5, 6, 9, 30), 90)) + "\n")
        run(env)
        before = signature(on_disk(env))
        env.metadata.row("SPY").date_range_end_minute = None
        env.file.write_bytes(
            ("\n".join(minute_rows(datetime(2024, 5, 7, 9, 30), 200)) + "\n").encode() + b"\xff\n"
        )

        [result] = run(env)

        assert result.status == "failed"
        assert signature(on_disk(env)) == before
        assert not (bar_directory(env.catalog, BAR_TYPE) / INCOMPLETE_MARKER).exists()
