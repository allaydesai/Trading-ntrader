"""Unit tests for ImportService — per-ticker import orchestration."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from src.models.catalog import AssetClass, ImportResult
from src.services.firstrate.import_service import (
    ImportService,
    _bar_count_field_for_timeframe,
    _date_range_end_field_for_timeframe,
)
from src.services.firstrate.parsers.base import BarChunk
from src.services.firstrate.series_writer import INCOMPLETE_MARKER, SeriesTally, bar_directory

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

CATALOG_NAME = "firstrate-etf"


DAILY = BarType.from_str("SPY.ARCA-1-DAY-LAST-EXTERNAL")


@pytest.fixture()
def catalog(tmp_path):
    """A real Parquet catalog: the streamed write and its footer checks need a directory."""
    return ParquetDataCatalog(str(tmp_path / "catalog"))


@pytest.fixture()
def mock_catalog_manager(catalog):
    """Return a mock CatalogManager that resolves every name to the real ``catalog``."""
    manager = MagicMock()
    manager.resolve_catalog.return_value = catalog
    return manager


class FakeParser:
    """A chunked parser over prepared bars (``chunk_rows`` bars per Parquet part)."""

    def __init__(self, bars, chunk_rows=2, validation=None):
        self.bars = list(bars)
        self.chunk_rows = chunk_rows
        self.last_validation = validation

    def iter_chunks(self, file_path, bar_type, price_precision=None):
        for i in range(0, len(self.bars), self.chunk_rows):
            part = self.bars[i : i + self.chunk_rows]
            yield BarChunk(bars=part, row_count=len(part))


def use_parser(mock_get_parser, bars, **kwargs):
    """Make the patched ``get_parser`` return a :class:`FakeParser` over ``bars``."""
    mock_get_parser.return_value = FakeParser(bars, **kwargs)


def _fresh_instrument_row() -> MagicMock:
    """Return a mock CatalogInstrument in a fresh/new state.

    Story 1-7's classifier reads ``date_range_end`` and the
    ``bar_count_<tf>`` fields with real comparison operators, so tests
    that want the "new" branch must supply concrete values (not bare
    ``MagicMock`` auto-attrs that raise ``TypeError`` on ``<=``).
    """
    instrument = MagicMock()
    instrument.date_range_end = None
    instrument.date_range_start = None
    instrument.bar_count_daily = 0
    instrument.bar_count_hourly = 0
    instrument.bar_count_minute = 0
    return instrument


@pytest.fixture()
def mock_metadata_service():
    """Return a mock MetadataService.

    Defaults ``get_instrument_sync`` to a fresh/new instrument row so
    the story 1-7 classifier routes tickers through the full import
    path (outcome ``"new"``). Tests that want the skipped/reimported
    branches override this on a case-by-case basis.
    """
    service = MagicMock()
    service.get_instrument_sync.return_value = _fresh_instrument_row()
    return service


@pytest.fixture()
def mock_instrument_mapper():
    """Return a mock InstrumentMapper."""
    mapper = MagicMock()
    mapper.is_loaded.return_value = True
    return mapper


@pytest.fixture()
def service(mock_catalog_manager, mock_metadata_service, mock_instrument_mapper):
    """Return an ImportService with mocked dependencies."""
    return ImportService(
        catalog_manager=mock_catalog_manager,
        metadata_service=mock_metadata_service,
        instrument_mapper=mock_instrument_mapper,
    )


# ---------------------------------------------------------------------------
# Task 1: Constructor and method signature
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestImportServiceInit:
    """Test ImportService constructor accepts dependencies."""

    def test_accepts_all_dependencies(
        self,
        mock_catalog_manager,
        mock_metadata_service,
        mock_instrument_mapper,
    ):
        svc = ImportService(
            catalog_manager=mock_catalog_manager,
            metadata_service=mock_metadata_service,
            instrument_mapper=mock_instrument_mapper,
        )
        assert svc._catalog_manager is mock_catalog_manager
        assert svc._metadata_service is mock_metadata_service
        assert svc._instrument_mapper is mock_instrument_mapper

    def test_import_directory_returns_list_of_import_results(self, service, tmp_path):
        """import_directory returns list[ImportResult]."""
        results = service.import_directory(
            source_dir=tmp_path,
            catalog_name=CATALOG_NAME,
            asset_class=AssetClass.ETF,
        )
        assert isinstance(results, list)

    def test_raises_on_missing_source_dir(self, service, tmp_path):
        """import_directory raises FileNotFoundError for nonexistent dir."""
        missing = tmp_path / "nonexistent"
        with pytest.raises(FileNotFoundError, match="does not exist"):
            service.import_directory(
                source_dir=missing,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )

    def test_raises_when_mapper_not_loaded(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, tmp_path
    ):
        """import_directory raises ValueError if instrument mapper not loaded."""
        mock_instrument_mapper.is_loaded.return_value = False
        svc = ImportService(
            catalog_manager=mock_catalog_manager,
            metadata_service=mock_metadata_service,
            instrument_mapper=mock_instrument_mapper,
        )
        with pytest.raises(ValueError, match="not loaded"):
            svc.import_directory(
                source_dir=tmp_path,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )


# ---------------------------------------------------------------------------
# Task 2: Directory traversal and ticker discovery
# ---------------------------------------------------------------------------


@pytest.fixture()
def source_dir_with_tickers(tmp_path):
    """Create a directory structure with alphabetical subdirs and .txt files."""
    a_dir = tmp_path / "A"
    a_dir.mkdir()
    (a_dir / "AAPL.txt").write_text("data")
    (a_dir / "ARKK.txt").write_text("data")

    s_dir = tmp_path / "S"
    s_dir.mkdir()
    (s_dir / "SPY.txt").write_text("data")

    return tmp_path


@pytest.mark.unit
class TestDiscoverTickers:
    """Test _discover_tickers directory traversal."""

    def test_discovers_tickers_from_alpha_subdirs(self, service, source_dir_with_tickers):
        result = service._discover_tickers(source_dir_with_tickers)
        tickers = [t for t, _ in result]
        assert tickers == ["AAPL", "ARKK", "SPY"]

    def test_returns_correct_file_paths(self, service, source_dir_with_tickers):
        result = service._discover_tickers(source_dir_with_tickers)
        paths = [p for _, p in result]
        assert all(p.suffix == ".txt" for p in paths)
        assert paths[0].name == "AAPL.txt"
        assert paths[2].name == "SPY.txt"

    def test_empty_directory(self, service, tmp_path):
        result = service._discover_tickers(tmp_path)
        assert result == []

    def test_no_txt_files_in_subdirs(self, service, tmp_path):
        (tmp_path / "A").mkdir()
        (tmp_path / "A" / "readme.md").write_text("not data")
        result = service._discover_tickers(tmp_path)
        assert result == []

    def test_skips_files_in_root(self, service, tmp_path):
        """Files directly in source_dir (not in subdirs) are skipped."""
        (tmp_path / "loose.txt").write_text("data")
        (tmp_path / "A").mkdir()
        (tmp_path / "A" / "AAPL.txt").write_text("data")
        result = service._discover_tickers(tmp_path)
        assert len(result) == 1
        assert result[0][0] == "AAPL"

    def test_extracts_ticker_from_firstrate_filename_pattern(self, service, tmp_path):
        """FirstRate filenames ({TICKER}_full_{tf}_adjsplitdiv.txt) yield just {TICKER}."""
        stock_a = tmp_path / "stock_A_full_1day_adjsplitdiv_abc123"
        stock_a.mkdir()
        (stock_a / "AAPL_full_1day_adjsplitdiv.txt").write_text("data")
        (stock_a / "A_full_1day_adjsplitdiv.txt").write_text("data")

        result = service._discover_tickers(tmp_path)
        tickers = [t for t, _ in result]
        assert "AAPL" in tickers
        assert "A" in tickers
        # Must NOT contain the full stem
        assert "AAPL_full_1day_adjsplitdiv" not in tickers

    def test_firstrate_multiple_timeframes_in_stem(self, service, tmp_path):
        """Different timeframe suffixes all resolve to the same ticker."""
        hourly = tmp_path / "stock_S_full_1hour_adjsplitdiv_xyz789"
        hourly.mkdir()
        (hourly / "SPY_full_1hour_adjsplitdiv.txt").write_text("data")

        minute = tmp_path / "stock_S_full_1min_adjsplitdiv_qrs456"
        minute.mkdir()
        (minute / "SPY_full_1min_adjsplitdiv.txt").write_text("data")

        result = service._discover_tickers(tmp_path)
        tickers = [t for t, _ in result]
        assert tickers == ["SPY", "SPY"]

    def test_non_firstrate_filename_falls_back_to_stem(self, service, tmp_path):
        """Filenames without '_full_' marker keep using file.stem."""
        subdir = tmp_path / "A"
        subdir.mkdir()
        (subdir / "AAPL.txt").write_text("data")
        result = service._discover_tickers(tmp_path)
        assert result[0][0] == "AAPL"

    def test_filters_tokenized_files_by_requested_timeframe(self, service, tmp_path):
        """Story 2.4: a per-timeframe pass only sees files of that timeframe.

        Guards against the all-5 ETF default re-parsing every timeframe's file
        under the wrong BarType when the source mixes timeframes in one tree.
        """
        s_dir = tmp_path / "S"
        s_dir.mkdir()
        (s_dir / "SPY_full_1day_adjsplitdiv.txt").write_text("data")
        (s_dir / "SPY_full_1hour_adjsplitdiv.txt").write_text("data")
        (s_dir / "SPY_full_30min_adjsplitdiv.txt").write_text("data")

        day = service._discover_tickers(tmp_path, "1-DAY-LAST")
        assert [p.name for _, p in day] == ["SPY_full_1day_adjsplitdiv.txt"]

        hour = service._discover_tickers(tmp_path, "1-HOUR-LAST")
        assert [p.name for _, p in hour] == ["SPY_full_1hour_adjsplitdiv.txt"]

        thirty = service._discover_tickers(tmp_path, "30-MINUTE-LAST")
        assert [p.name for _, p in thirty] == ["SPY_full_30min_adjsplitdiv.txt"]

    def test_untokenized_files_included_for_any_timeframe(self, service, tmp_path):
        """Plain filenames (no tf token) are timeframe-agnostic and always kept."""
        a_dir = tmp_path / "A"
        a_dir.mkdir()
        (a_dir / "AAPL.txt").write_text("data")

        result = service._discover_tickers(tmp_path, "30-MINUTE-LAST")
        assert [t for t, _ in result] == ["AAPL"]


# ---------------------------------------------------------------------------
# Task 3: Per-ticker import orchestration
# ---------------------------------------------------------------------------


def _make_bar(ts_init: int = 1_577_836_800_000_000_000, bar_type: BarType = DAILY) -> Bar:
    """A real daily bar at ``ts_init`` (what Parquet footers and read-back need)."""
    return Bar(
        bar_type=bar_type,
        open=Price.from_str("100.00"),
        high=Price.from_str("105.00"),
        low=Price.from_str("95.00"),
        close=Price.from_str("102.00"),
        volume=Quantity.from_str("1000"),
        ts_event=ts_init,
        ts_init=ts_init,
    )


@pytest.fixture()
def mock_bars():
    """Return a list of 3 bars with ascending timestamps."""
    return [
        _make_bar(1_577_836_800_000_000_000),  # 2020-01-01
        _make_bar(1_577_923_200_000_000_000),  # 2020-01-02
        _make_bar(1_578_009_600_000_000_000),  # 2020-01-03
    ]


def _tally(bars) -> SeriesTally:
    tally = SeriesTally()
    tally.add(list(bars), 0)
    return tally


@pytest.fixture()
def configured_service(
    mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, mock_bars
):
    """ImportService with dependencies configured for a successful import."""
    instrument_id = InstrumentId.from_str("SPY.ARCA")
    mock_instrument_mapper.resolve_instrument_id.return_value = instrument_id

    # Fresh instrument row → classifier picks "new", full import path runs.
    mock_metadata_service.get_instrument_sync.return_value = _fresh_instrument_row()

    return ImportService(
        catalog_manager=mock_catalog_manager,
        metadata_service=mock_metadata_service,
        instrument_mapper=mock_instrument_mapper,
    )


@pytest.mark.unit
class TestImportTicker:
    """Test _import_ticker per-ticker orchestration."""

    def test_successful_import_returns_success_result(
        self, configured_service, mock_bars, tmp_path
    ):
        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            use_parser(mock_get_parser, mock_bars)

            result = configured_service._import_ticker(
                ticker="SPY",
                file_path=csv_file,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )

        assert isinstance(result, ImportResult)
        assert result.status == "success"
        assert result.ticker == "SPY"
        assert result.row_count == 3
        assert result.duration >= 0

    def test_import_writes_every_bar_to_the_catalog(
        self, configured_service, catalog, mock_bars, tmp_path
    ):
        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            use_parser(mock_get_parser, mock_bars)

            configured_service._import_ticker(
                ticker="SPY",
                file_path=csv_file,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )

        assert catalog.bars(bar_types=[str(DAILY)]) == mock_bars

    def test_import_writes_one_parquet_part_per_chunk(
        self, configured_service, catalog, mock_bars, tmp_path
    ):
        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            use_parser(mock_get_parser, mock_bars, chunk_rows=2)
            configured_service._import_ticker(
                ticker="SPY",
                file_path=csv_file,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )

        parts = list(bar_directory(catalog, DAILY).glob("*.parquet"))
        assert len(parts) == 2  # 3 bars at 2 per chunk
        assert not (bar_directory(catalog, DAILY) / INCOMPLETE_MARKER).exists()

    def test_the_parser_is_built_with_the_configured_chunk_size(
        self,
        mock_catalog_manager,
        mock_metadata_service,
        mock_instrument_mapper,
        mock_bars,
        tmp_path,
    ):
        mock_instrument_mapper.resolve_instrument_id.return_value = InstrumentId.from_str(
            "SPY.ARCA"
        )
        service = ImportService(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, chunk_rows=1234
        )
        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            use_parser(mock_get_parser, mock_bars)
            service._import_ticker("SPY", csv_file, CATALOG_NAME, AssetClass.ETF)

        assert mock_get_parser.call_args.kwargs == {"chunk_rows": 1234}

    def test_import_deletes_existing_partition_before_write(
        self, configured_service, mock_catalog_manager, mock_bars, tmp_path
    ):
        """Re-import must clear the bar_type partition before writing.

        Code review finding #1: Nautilus ``write_data`` appends a new parquet
        part. Without a delete first, a re-import (or orphan-heal) duplicates
        every bar on disk and corrupts downstream PnL/drawdown. The delete must
        target the full bar_type identifier and happen *before* the write.
        """
        from nautilus_trader.model.data import Bar

        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")

        catalog = mock_catalog_manager.resolve_catalog.return_value
        call_order: list[str] = []
        real_delete, real_write = catalog.delete_data_range, catalog.write_data

        def delete(*a, **k):
            call_order.append("delete")
            return real_delete(*a, **k)

        def write(*a, **k):
            call_order.append("write")
            return real_write(*a, **k)

        with (
            patch.object(catalog, "delete_data_range", side_effect=delete) as mock_delete,
            patch.object(catalog, "write_data", side_effect=write),
            patch("src.services.firstrate.import_service.get_parser") as mock_get_parser,
        ):
            use_parser(mock_get_parser, mock_bars, chunk_rows=10)

            configured_service._import_ticker(
                ticker="SPY",
                file_path=csv_file,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
                timeframe="1-DAY-LAST",
            )

        assert call_order == ["delete", "write"]
        delete_kwargs = mock_delete.call_args.kwargs
        assert delete_kwargs["data_cls"] is Bar
        assert delete_kwargs["identifier"] == "SPY.ARCA-1-DAY-LAST-EXTERNAL"

    def test_import_tracks_duration(self, configured_service, mock_bars, tmp_path):
        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            use_parser(mock_get_parser, mock_bars)

            result = configured_service._import_ticker(
                ticker="SPY",
                file_path=csv_file,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )

        assert result.duration >= 0


# ---------------------------------------------------------------------------
# Task 6: Metadata upsert after verification
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestUpsertMetadata:
    """Test _upsert_metadata updates correct fields."""

    def test_updates_date_range_and_bar_count(
        self, configured_service, mock_metadata_service, mock_bars
    ):
        existing = MagicMock()
        existing.bar_count_daily = 0
        mock_metadata_service.get_instrument_sync.return_value = existing

        result = configured_service._upsert_metadata(
            ticker="SPY",
            catalog_name=CATALOG_NAME,
            tally=_tally(mock_bars),
            timeframe="1-DAY-LAST",
        )

        assert result is True
        assert existing.date_range_start is not None
        assert existing.date_range_end is not None
        assert existing.bar_count_daily == 3
        mock_metadata_service.upsert_instrument_sync.assert_called_once_with(existing)

    def test_each_timeframe_records_its_own_start_and_the_shared_start_is_the_earliest(
        self, configured_service, mock_metadata_service, mock_bars
    ):
        """The shared start used to be whichever timeframe was imported last."""
        from datetime import datetime, timezone
        from types import SimpleNamespace

        from src.services.firstrate.coverage import TIMEFRAME_START_FIELDS

        earlier = datetime(1990, 1, 2, tzinfo=timezone.utc)
        existing = SimpleNamespace(
            date_range_start=None,
            **{name: None for name in TIMEFRAME_START_FIELDS.values()},
        )
        existing.date_range_start_daily = earlier
        mock_metadata_service.get_instrument_sync.return_value = existing

        configured_service._upsert_metadata(
            ticker="SPY",
            catalog_name=CATALOG_NAME,
            tally=_tally(mock_bars),
            timeframe="1-MINUTE-LAST",
        )

        first_bar = datetime.fromtimestamp(mock_bars[0].ts_init / 1e9, tz=timezone.utc)
        assert existing.date_range_start_minute == first_bar
        assert existing.date_range_start_daily == earlier
        assert existing.date_range_start == earlier

    def test_hourly_timeframe_sets_bar_count_hourly(
        self, configured_service, mock_metadata_service, mock_bars
    ):
        existing = MagicMock()
        existing.bar_count_hourly = 0
        mock_metadata_service.get_instrument_sync.return_value = existing

        result = configured_service._upsert_metadata(
            ticker="SPY",
            catalog_name=CATALOG_NAME,
            tally=_tally(mock_bars),
            timeframe="1-HOUR-LAST",
        )

        assert result is True
        assert existing.bar_count_hourly == 3
        # Idempotency fix: the per-timeframe end is stamped from this
        # timeframe's last bar, independent of the shared date_range_end.
        assert existing.date_range_end_hourly is not None
        assert existing.date_range_end_hourly == existing.date_range_end

    def test_5min_timeframe_sets_bar_count_5min(
        self, configured_service, mock_metadata_service, mock_bars
    ):
        existing = MagicMock()
        existing.bar_count_5min = 0
        mock_metadata_service.get_instrument_sync.return_value = existing

        result = configured_service._upsert_metadata(
            ticker="SPY",
            catalog_name=CATALOG_NAME,
            tally=_tally(mock_bars),
            timeframe="5-MINUTE-LAST",
        )

        assert result is True
        assert existing.bar_count_5min == 3

    def test_returns_false_when_no_existing_instrument(
        self, configured_service, mock_metadata_service, mock_bars
    ):
        mock_metadata_service.get_instrument_sync.return_value = None

        result = configured_service._upsert_metadata(
            ticker="MISSING",
            catalog_name=CATALOG_NAME,
            tally=_tally(mock_bars),
        )

        assert result is False
        mock_metadata_service.upsert_instrument_sync.assert_not_called()


# ---------------------------------------------------------------------------
# Task 7: Error isolation and continuation
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestErrorIsolation:
    """Test error handling in _import_ticker."""

    def test_parse_failure_returns_failed_result(self, configured_service, tmp_path):
        csv_file = tmp_path / "BAD.txt"
        csv_file.write_text("data")

        class Failing(FakeParser):
            def iter_chunks(self, file_path, bar_type, price_precision=None):
                raise ValueError("Bad CSV format")
                yield  # pragma: no cover

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            mock_get_parser.return_value = Failing([])

            result = configured_service._import_ticker(
                ticker="BAD",
                file_path=csv_file,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )

        assert result.status == "failed"
        assert "Bad CSV format" in result.error
        assert result.duration >= 0

    def test_a_file_with_no_bars_fails_and_leaves_the_existing_series(
        self, configured_service, catalog, mock_bars, tmp_path
    ):
        """An empty or unreadable file must not delete what is already imported."""
        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")
        catalog.write_data(mock_bars)  # the series from an earlier import

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            use_parser(mock_get_parser, [])
            result = configured_service._import_ticker(
                ticker="SPY",
                file_path=csv_file,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )

        assert result.status == "failed"
        assert result.error == "No bars parsed from file"
        assert result.row_count == 0
        assert catalog.bars(bar_types=[str(DAILY)]) == mock_bars
        assert not (bar_directory(catalog, DAILY) / INCOMPLETE_MARKER).exists()

    def test_a_source_that_changed_between_passes_fails_the_import(
        self, configured_service, catalog, mock_bars, tmp_path
    ):
        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")

        class Dropping(FakeParser):
            def iter_chunks(self, file_path, bar_type, price_precision=None):
                for chunk in super().iter_chunks(file_path, bar_type, price_precision):
                    chunk.out_of_order = 1
                    yield chunk

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            mock_get_parser.return_value = Dropping(mock_bars)
            result = configured_service._import_ticker(
                "SPY", csv_file, CATALOG_NAME, AssetClass.ETF
            )

        assert result.status == "failed"
        assert "source changed during the import" in result.error
        assert (bar_directory(catalog, DAILY) / INCOMPLETE_MARKER).exists()

    def test_write_failure_returns_failed_result_and_leaves_the_marker(
        self, configured_service, catalog, mock_bars, tmp_path
    ):
        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")

        with (
            patch.object(catalog, "write_data", side_effect=OSError("Disk full")),
            patch("src.services.firstrate.import_service.get_parser") as mock_get_parser,
        ):
            use_parser(mock_get_parser, mock_bars)
            result = configured_service._import_ticker(
                ticker="SPY",
                file_path=csv_file,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )

        assert result.status == "failed"
        assert "Disk full" in result.error
        # the next run must re-import rather than trust a partial series
        assert (bar_directory(catalog, DAILY) / INCOMPLETE_MARKER).exists()

    def test_instrument_mapping_failure_returns_failed(
        self,
        mock_catalog_manager,
        mock_metadata_service,
        mock_instrument_mapper,
        tmp_path,
    ):
        from src.db.exceptions import InstrumentMappingError

        mock_instrument_mapper.resolve_instrument_id.side_effect = InstrumentMappingError(
            "Not found"
        )
        svc = ImportService(
            catalog_manager=mock_catalog_manager,
            metadata_service=mock_metadata_service,
            instrument_mapper=mock_instrument_mapper,
        )
        csv_file = tmp_path / "UNKNOWN.txt"
        csv_file.write_text("data")

        result = svc._import_ticker(
            ticker="UNKNOWN",
            file_path=csv_file,
            catalog_name=CATALOG_NAME,
            asset_class=AssetClass.ETF,
        )

        assert result.status == "failed"
        assert "Not found" in result.error

    def test_verification_failure_skips_metadata_upsert(
        self,
        configured_service,
        catalog,
        mock_metadata_service,
        mock_bars,
        tmp_path,
    ):
        csv_file = tmp_path / "SPY.txt"
        csv_file.write_text("data")

        with (
            patch(
                "src.services.firstrate.import_service.verify_series",
                return_value="Row count mismatch: wrote 3, Parquet footers hold 1",
            ),
            patch("src.services.firstrate.import_service.get_parser") as mock_get_parser,
        ):
            use_parser(mock_get_parser, mock_bars)
            result = configured_service._import_ticker(
                ticker="SPY",
                file_path=csv_file,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
            )

        assert result.status == "failed"
        assert "Row count mismatch" in result.error
        assert result.row_count == 3
        # Metadata gatekeeper: no upsert on failure, and the series stays marked incomplete
        mock_metadata_service.upsert_instrument_sync.assert_not_called()
        assert (bar_directory(catalog, DAILY) / INCOMPLETE_MARKER).exists()


# ---------------------------------------------------------------------------
# Story 1-7 — Idempotent classifier
# ---------------------------------------------------------------------------


def _metadata_with(
    date_range_end: datetime | None,
    bar_count_daily: int = 0,
    bar_count_hourly: int = 0,
    bar_count_minute: int = 0,
    bar_count_5min: int = 0,
    bar_count_30min: int = 0,
) -> MagicMock:
    """Build a mock CatalogInstrument with explicit classifier-relevant fields.

    The idempotent classifier reads the *per-timeframe* ``date_range_end_<tf>``
    columns, so broadcast the single ``date_range_end`` to all of them (the
    common case where every timeframe shares one end). Tests that need a
    per-timeframe skew set the individual attributes themselves.
    """
    instrument = MagicMock()
    instrument.date_range_end = date_range_end
    instrument.date_range_end_daily = date_range_end
    instrument.date_range_end_hourly = date_range_end
    instrument.date_range_end_minute = date_range_end
    instrument.date_range_end_5min = date_range_end
    instrument.date_range_end_30min = date_range_end
    instrument.bar_count_daily = bar_count_daily
    instrument.bar_count_hourly = bar_count_hourly
    instrument.bar_count_minute = bar_count_minute
    instrument.bar_count_5min = bar_count_5min
    instrument.bar_count_30min = bar_count_30min
    return instrument


def _write_daily_csv(path, last_day: str) -> None:
    """Write a single-row daily FirstRate CSV ending on ``last_day``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"2000-01-01,100,101,99,100,1000\n{last_day},101,102,100,101,1100\n",
        encoding="utf-8",
    )


@pytest.mark.unit
class TestBarCountFieldForTimeframe:
    """Sanity-check the module-level helper used by the classifier."""

    @pytest.mark.parametrize(
        ("timeframe", "field"),
        [
            ("1-DAY-LAST", "bar_count_daily"),
            ("1-HOUR-LAST", "bar_count_hourly"),
            ("1-MINUTE-LAST", "bar_count_minute"),
            ("5-MINUTE-LAST", "bar_count_5min"),
            ("30-MINUTE-LAST", "bar_count_30min"),
            # Unknown aggregations degrade to daily to match _upsert_metadata.
            ("1-SECOND-LAST", "bar_count_daily"),
            ("noop", "bar_count_daily"),
        ],
    )
    def test_maps_timeframe_to_bar_count_field(self, timeframe, field):
        assert _bar_count_field_for_timeframe(timeframe) == field


@pytest.mark.unit
class TestDateRangeEndFieldForTimeframe:
    """The per-timeframe ``date_range_end_*`` map that fixes idempotency."""

    @pytest.mark.parametrize(
        ("timeframe", "field"),
        [
            ("1-DAY-LAST", "date_range_end_daily"),
            ("1-HOUR-LAST", "date_range_end_hourly"),
            ("1-MINUTE-LAST", "date_range_end_minute"),
            ("5-MINUTE-LAST", "date_range_end_5min"),
            ("30-MINUTE-LAST", "date_range_end_30min"),
            # Unknown aggregations degrade to daily, mirroring the bar_count map.
            ("1-SECOND-LAST", "date_range_end_daily"),
            ("noop", "date_range_end_daily"),
        ],
    )
    def test_maps_timeframe_to_end_field(self, timeframe, field):
        assert _date_range_end_field_for_timeframe(timeframe) == field


@pytest.mark.unit
class TestClassifyTicker:
    """Per-edge-case coverage for ``ImportService._classify_ticker``."""

    def test_complete_ticker_is_skipped(self, service, mock_metadata_service, tmp_path):
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-01-15")
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            # The stored end is the last daily bar's close: 16:00 EST = 21:00 UTC.
            date_range_end=datetime(2025, 1, 15, 21, tzinfo=timezone.utc),
            bar_count_daily=42,
        )

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-DAY-LAST",
        )

        assert decision == "skipped"

    def test_a_rewrite_that_never_finished_is_reimported_not_skipped(
        self, service, catalog, mock_metadata_service, tmp_path
    ):
        """A streamed write that died after deleting the old parts leaves the marker behind.

        The metadata row still says "complete" and the source is unchanged, so only the marker
        tells the classifier the series on disk is partial.
        """
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-01-15")
        row = _metadata_with(
            date_range_end=datetime(2025, 1, 15, 21, tzinfo=timezone.utc), bar_count_daily=42
        )
        row.nautilus_id = "SPY.ARCA"
        mock_metadata_service.get_instrument_sync.return_value = row
        classify = lambda: service._classify_ticker("SPY", csv, CATALOG_NAME, "1-DAY-LAST")  # noqa: E731

        assert classify() == "skipped"
        directory = bar_directory(catalog, DAILY)
        directory.mkdir(parents=True)
        (directory / INCOMPLETE_MARKER).touch()
        assert classify() == "reimported"

    @pytest.mark.parametrize(
        ("timeframe", "rows", "open_stamped_end", "count_field"),
        [
            (
                "1-DAY-LAST",
                "2000-01-01,100,101,99,100,1000\n2025-01-15,101,102,100,101,1100\n",
                datetime(2025, 1, 15, 5, tzinfo=timezone.utc),  # 00:00 EST, the old stamp
                "bar_count_daily",
            ),
            (
                "1-MINUTE-LAST",
                "2025-01-15 15:59:00,101,102,100,101,1100\n",
                datetime(2025, 1, 15, 20, 59, tzinfo=timezone.utc),  # the last bar's open
                "bar_count_minute",
            ),
        ],
        ids=["daily", "minute"],
    )
    def test_a_series_stored_at_its_open_is_reimported_at_its_close(
        self,
        service,
        mock_metadata_service,
        tmp_path,
        timeframe,
        rows,
        open_stamped_end,
        count_field,
    ):
        """A catalog imported before close stamps is rebuilt by re-running the import."""
        csv = tmp_path / "SPY.txt"
        csv.write_text(rows, encoding="utf-8")
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=open_stamped_end, **{count_field: 42}
        )

        decision = service._classify_ticker(
            ticker="SPY", file_path=csv, catalog_name=CATALOG_NAME, timeframe=timeframe
        )

        assert decision == "reimported"

    def test_source_ahead_of_metadata_is_reimported(self, service, mock_metadata_service, tmp_path):
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-01-20")
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=datetime(2025, 1, 15, tzinfo=timezone.utc),
            bar_count_daily=42,
        )

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-DAY-LAST",
        )

        assert decision == "reimported"

    def test_source_behind_metadata_is_reimported_with_warning(
        self, service, mock_metadata_service, tmp_path
    ):
        """Stale/regressed source must never be silently skipped."""
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-01-10")
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=datetime(2025, 1, 15, tzinfo=timezone.utc),
            bar_count_daily=42,
        )

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-DAY-LAST",
        )

        assert decision == "reimported"

    def test_orphan_metadata_row_is_new(self, service, mock_metadata_service, tmp_path):
        """date_range_end IS NULL AND bar_count == 0 -> orphan, classify new."""
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-01-15")
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=None,
            bar_count_daily=0,
        )

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-DAY-LAST",
        )

        assert decision == "new"

    def test_other_timeframe_imported_this_one_new(self, service, mock_metadata_service, tmp_path):
        """bar_count for *this* timeframe is 0 even though another tf has rows."""
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-01-15")
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=datetime(2025, 1, 15, tzinfo=timezone.utc),
            bar_count_daily=999,  # daily already done
            bar_count_hourly=0,  # but hourly never ran
        )

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-HOUR-LAST",
        )

        assert decision == "new"

    def test_empty_source_returns_new_not_skipped(self, service, mock_metadata_service, tmp_path):
        """Empty/malformed source must fall through to the real import path."""
        csv = tmp_path / "SPY.txt"
        csv.write_text("", encoding="utf-8")
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=datetime(2025, 1, 15, tzinfo=timezone.utc),
            bar_count_daily=42,
        )

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-DAY-LAST",
        )

        assert decision == "new"

    def test_missing_metadata_row_is_new(self, service, mock_metadata_service, tmp_path):
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-01-15")
        mock_metadata_service.get_instrument_sync.return_value = None

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-DAY-LAST",
        )

        assert decision == "new"

    def test_intraday_same_day_new_bars_is_reimported(
        self, service, mock_metadata_service, tmp_path
    ):
        """Hourly re-run of a morning import must pick up afternoon bars.

        Code review finding: day-granularity comparison silently skipped
        intraday re-runs on the same UTC day. For HOUR/MINUTE aggregations
        the classifier must compare at full datetime precision.
        """
        csv = tmp_path / "SPY.txt"
        csv.write_text(
            "2025-01-15 09:00:00,100,101,99,100,1000\n2025-01-15 15:00:00,101,102,100,101,1100\n",
            encoding="utf-8",
        )
        # Metadata reflects the morning import ending at 09:00 UTC.
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=datetime(2025, 1, 15, 9, 0, 0, tzinfo=timezone.utc),
            bar_count_hourly=1,
        )

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-HOUR-LAST",
        )

        assert decision == "reimported"

    def test_intraday_exact_datetime_match_is_skipped(
        self, service, mock_metadata_service, tmp_path
    ):
        """Intraday re-run where source and metadata share the same last bar.

        FirstRate timestamps are ET; metadata is stored in UTC. The CSV
        row ``2025-01-15 15:00:00`` is 15:00 EST = 20:00 UTC, so the
        metadata's ``date_range_end`` must be in UTC at the matching
        time for the classifier to skip the reimport.
        """
        csv = tmp_path / "SPY.txt"
        csv.write_text(
            "2025-01-15 09:00:00,100,101,99,100,1000\n2025-01-15 15:00:00,101,102,100,101,1100\n",
            encoding="utf-8",
        )
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            # 2025-01-15 15:00 EST = 20:00 UTC opens the bar; it is stored at its close
            date_range_end=datetime(2025, 1, 15, 21, 0, 0, tzinfo=timezone.utc),
            bar_count_hourly=2,
        )

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-HOUR-LAST",
        )

        assert decision == "skipped"

    def test_per_timeframe_end_drives_skip_independent_of_shared_end(
        self, service, mock_metadata_service, tmp_path
    ):
        """Multi-timeframe idempotency regression.

        After a full import, the single shared ``date_range_end`` holds the
        finest timeframe's last bar (1-minute). The classifier must compare an
        hourly re-run against the *hourly* per-timeframe end, not that shared
        value — otherwise every coarser timeframe reads as "behind" and
        re-imports on every run. Here the shared end is 59 min ahead of the
        hourly end, but the hourly source matches the hourly end exactly.
        """
        csv = tmp_path / "SPY.txt"
        # Hourly source last bar: 2025-01-15 15:00 EST = 20:00 UTC.
        csv.write_text(
            "2025-01-15 09:00:00,100,101,99,100,1000\n2025-01-15 15:00:00,101,102,100,101,1100\n",
            encoding="utf-8",
        )
        instrument = MagicMock()
        # Shared end holds the 1-minute last bar's close, 59 min past the hourly end.
        instrument.date_range_end = datetime(2025, 1, 15, 21, 59, 0, tzinfo=timezone.utc)
        # Per-timeframe hourly end matches the hourly source's close (20:00 + 1h) exactly.
        instrument.date_range_end_hourly = datetime(2025, 1, 15, 21, 0, 0, tzinfo=timezone.utc)
        instrument.bar_count_hourly = 7
        mock_metadata_service.get_instrument_sync.return_value = instrument

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-HOUR-LAST",
        )

        assert decision == "skipped"

    def test_intraday_source_behind_metadata_is_reimported(
        self, service, mock_metadata_service, tmp_path
    ):
        """Minute-timeframe source with an earlier last bar still warns + reimports."""
        csv = tmp_path / "SPY.txt"
        csv.write_text(
            "2025-01-15 09:30:00,100,101,99,100,1000\n",
            encoding="utf-8",
        )
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=datetime(2025, 1, 15, 15, 45, 0, tzinfo=timezone.utc),
            bar_count_minute=100,
        )

        decision = service._classify_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            timeframe="1-MINUTE-LAST",
        )

        assert decision == "reimported"


@pytest.mark.unit
class TestImportTickerOutcomes:
    """End-to-end wiring from classifier → ``_import_ticker`` outcome."""

    def test_skipped_short_circuits_full_import_path(
        self,
        configured_service,
        mock_catalog_manager,
        mock_metadata_service,
        mock_instrument_mapper,
        tmp_path,
    ):
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-01-15")
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=datetime(2025, 1, 15, 21, tzinfo=timezone.utc),  # 16:00 EST close
            bar_count_daily=42,
        )

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            result = configured_service._import_ticker(
                ticker="SPY",
                file_path=csv,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
                timeframe="1-DAY-LAST",
            )
            # Parser never fetched — classifier short-circuited.
            mock_get_parser.assert_not_called()

        assert result.status == "skipped"
        assert result.outcome == "skipped"
        assert result.row_count == 0
        assert result.error is None
        # Downstream services untouched: nothing was written (the catalog is only asked where
        # the series lives, to see whether a rewrite is still pending).
        catalog = mock_catalog_manager.resolve_catalog.return_value
        assert not bar_directory(catalog, DAILY).exists()
        mock_instrument_mapper.resolve_instrument_id.assert_not_called()
        mock_metadata_service.upsert_instrument_sync.assert_not_called()

    def test_reimported_tags_outcome_and_runs_full_path(
        self,
        configured_service,
        mock_catalog_manager,
        mock_metadata_service,
        mock_bars,
        tmp_path,
    ):
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-02-01")
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=datetime(2025, 1, 15, tzinfo=timezone.utc),
            bar_count_daily=42,
        )

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            use_parser(mock_get_parser, mock_bars)

            result = configured_service._import_ticker(
                ticker="SPY",
                file_path=csv,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
                timeframe="1-DAY-LAST",
            )

        assert result.status == "success"
        assert result.outcome == "reimported"
        assert result.row_count == 3
        catalog = mock_catalog_manager.resolve_catalog.return_value
        assert catalog.bars(bar_types=[str(DAILY)]) == mock_bars

    def test_new_tags_outcome_new(
        self, configured_service, mock_metadata_service, mock_bars, tmp_path
    ):
        csv = tmp_path / "SPY.txt"
        _write_daily_csv(csv, "2025-02-01")
        # Default fixture already points at a fresh instrument row, but make
        # it explicit here for readability.
        mock_metadata_service.get_instrument_sync.return_value = _metadata_with(
            date_range_end=None,
            bar_count_daily=0,
        )

        with patch("src.services.firstrate.import_service.get_parser") as mock_get_parser:
            use_parser(mock_get_parser, mock_bars)

            result = configured_service._import_ticker(
                ticker="SPY",
                file_path=csv,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
                timeframe="1-DAY-LAST",
            )

        assert result.status == "success"
        assert result.outcome == "new"
        assert result.row_count == 3

    def test_classifier_exception_becomes_failed_result(
        self, configured_service, mock_metadata_service, tmp_path
    ):
        csv = tmp_path / "SPY.txt"
        csv.write_text("noop", encoding="utf-8")
        mock_metadata_service.get_instrument_sync.side_effect = RuntimeError("db down")

        result = configured_service._import_ticker(
            ticker="SPY",
            file_path=csv,
            catalog_name=CATALOG_NAME,
            asset_class=AssetClass.ETF,
            timeframe="1-DAY-LAST",
        )

        assert result.status == "failed"
        assert result.outcome is None
        assert "db down" in (result.error or "")


@pytest.mark.unit
class TestImportDirectoryCompleteLogLine:
    """Story 1-7: import_directory_complete must count skip/reimport/new."""

    def test_log_line_includes_outcome_buckets(
        self, configured_service, mock_metadata_service, mock_bars, tmp_path
    ):
        # Build a tree with two tickers — SPY will be skipped, AAPL will be new.
        spy_dir = tmp_path / "S"
        spy_dir.mkdir()
        _write_daily_csv(spy_dir / "SPY.txt", "2025-01-15")
        aapl_dir = tmp_path / "A"
        aapl_dir.mkdir()
        _write_daily_csv(aapl_dir / "AAPL.txt", "2025-02-01")

        def _fake_lookup(_catalog: str, ticker: str):
            if ticker == "SPY":
                return _metadata_with(
                    date_range_end=datetime(
                        2025, 1, 15, 21, tzinfo=timezone.utc
                    ),  # 16:00 EST close
                    bar_count_daily=42,
                )
            return _metadata_with(date_range_end=None, bar_count_daily=0)

        mock_metadata_service.get_instrument_sync.side_effect = _fake_lookup

        with (
            patch("src.services.firstrate.import_service.get_parser") as mock_get_parser,
            patch("src.services.firstrate.import_service.logger") as mock_logger,
        ):
            use_parser(mock_get_parser, mock_bars)

            results = configured_service.import_directory(
                source_dir=tmp_path,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
                timeframe="1-DAY-LAST",
            )

        assert len(results) == 2
        outcomes = sorted(r.outcome or "" for r in results)
        assert outcomes == ["new", "skipped"]

        complete_calls = [
            call.kwargs
            for call in mock_logger.info.call_args_list
            if call.args and call.args[0] == "import_directory_complete"
        ]
        assert len(complete_calls) == 1
        payload = complete_calls[0]
        assert payload["total"] == 2
        assert payload["skipped"] == 1
        assert payload["new"] == 1
        assert payload["reimported"] == 0
        assert payload["failed"] == 0


# ---------------------------------------------------------------------------
# Story 2.7: resolved-metadata collection + progress logging
# ---------------------------------------------------------------------------


def _domain_metadata(ticker: str, status=None):
    """Build a domain InstrumentMetadata for resolver-return stubbing."""
    from src.models.instrument_metadata import (
        InstrumentMetadata,
        ResolutionStatus,
    )

    return InstrumentMetadata(
        ticker=ticker,
        metadata_provider="FAKE",
        venue="ARCA",
        currency="USD",
        company_name="Fake Co",
        sector="Funds",
        industry="ETF",
        country="US",
        resolution_status=status or ResolutionStatus.RESOLVED,
    )


@pytest.mark.unit
class TestResolvedMetadataCollection:
    """Story 2.7 AC2: the resolver's domain results are captured per run."""

    def _service_with_resolver(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
    ):
        return ImportService(
            catalog_manager=mock_catalog_manager,
            metadata_service=mock_metadata_service,
            instrument_mapper=mock_instrument_mapper,
            metadata_resolver=resolver,
        )

    def test_resolve_metadata_collects_domain_result(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper
    ):
        resolver = MagicMock()
        resolver.resolve.return_value = _domain_metadata("SPY")
        svc = self._service_with_resolver(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
        )

        svc._resolve_metadata("SPY")

        collected = svc.resolved_metadata
        assert [m.ticker for m in collected] == ["SPY"]

    def test_resolved_metadata_deduped_per_ticker(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper
    ):
        resolver = MagicMock()
        resolver.resolve.return_value = _domain_metadata("SPY")
        svc = self._service_with_resolver(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
        )

        svc._resolve_metadata("SPY")
        svc._resolve_metadata("SPY")  # second pass (e.g. another timeframe)

        assert resolver.resolve.call_count == 1  # in-run dedup
        assert [m.ticker for m in svc.resolved_metadata] == ["SPY"]

    def test_resolver_fault_records_nothing(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper
    ):
        resolver = MagicMock()
        resolver.resolve.side_effect = RuntimeError("provider down")
        svc = self._service_with_resolver(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
        )

        svc._resolve_metadata("SPY")  # must not raise

        assert svc.resolved_metadata == []

    def test_no_resolver_means_empty_collection(self, service):
        # The Phase-1 stocks path injects no resolver — nothing collected.
        service._resolve_metadata("SPY")
        assert service.resolved_metadata == []


# ---------------------------------------------------------------------------
# Story 3.1: Venue qualification (nautilus_id from resolved venue + ADR-3 sync)
# ---------------------------------------------------------------------------


def _unresolved_metadata(ticker: str):
    """Build a VENUE_UNRESOLVED domain InstrumentMetadata (venue None)."""
    from src.models.instrument_metadata import (
        InstrumentMetadata,
        ResolutionStatus,
    )

    return InstrumentMetadata(
        ticker=ticker,
        metadata_provider="FAKE",
        venue=None,
        resolution_status=ResolutionStatus.VENUE_UNRESOLVED,
    )


@pytest.mark.unit
class TestVenueQualification:
    """Story 3.1: identity qualified from the resolved venue, ADR-3 sync."""

    def _service_with_resolver(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
    ):
        return ImportService(
            catalog_manager=mock_catalog_manager,
            metadata_service=mock_metadata_service,
            instrument_mapper=mock_instrument_mapper,
            metadata_resolver=resolver,
        )

    def test_qualify_ticker_uses_resolved_venue(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper
    ):
        """A resolved venue drives sync_qualification; resolve_instrument_id unused (AC1/AC2)."""
        resolver = MagicMock()
        resolver.resolve.return_value = _domain_metadata("SPY")  # venue "ARCA"
        qualified = InstrumentId.from_str("SPY.ARCA")
        mock_instrument_mapper.sync_qualification.return_value = qualified
        svc = self._service_with_resolver(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
        )

        svc._resolve_metadata("SPY")
        result = svc._qualify_ticker("SPY", CATALOG_NAME)

        assert result == qualified
        mock_instrument_mapper.sync_qualification.assert_called_once_with(
            "SPY", CATALOG_NAME, "ARCA"
        )
        mock_instrument_mapper.resolve_instrument_id.assert_not_called()

    def test_qualify_ticker_unresolved_returns_none(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper
    ):
        """VENUE_UNRESOLVED venue → sync returns None → ticker left unqualified (AC3)."""
        resolver = MagicMock()
        resolver.resolve.return_value = _unresolved_metadata("ZZZ")
        mock_instrument_mapper.sync_qualification.return_value = None
        svc = self._service_with_resolver(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
        )

        svc._resolve_metadata("ZZZ")
        result = svc._qualify_ticker("ZZZ", CATALOG_NAME)

        assert result is None
        mock_instrument_mapper.sync_qualification.assert_called_once_with("ZZZ", CATALOG_NAME, None)

    def test_qualify_ticker_no_resolver_falls_back_to_db_lookup(
        self, service, mock_instrument_mapper
    ):
        """No resolver (stocks/unconfigured) → existing DB identity lookup, unchanged (AC4)."""
        expected = InstrumentId.from_str("AAPL.XNAS")
        mock_instrument_mapper.resolve_instrument_id.return_value = expected

        result = service._qualify_ticker("AAPL", CATALOG_NAME)

        assert result == expected
        mock_instrument_mapper.resolve_instrument_id.assert_called_once_with("AAPL", CATALOG_NAME)
        mock_instrument_mapper.sync_qualification.assert_not_called()

    def test_qualify_ticker_resolver_fault_falls_back(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper
    ):
        """A provider fault captures nothing → fall back to DB identity (fault-tolerant AC4)."""
        resolver = MagicMock()
        resolver.resolve.side_effect = RuntimeError("provider down")
        expected = InstrumentId.from_str("SPY.ARCA")
        mock_instrument_mapper.resolve_instrument_id.return_value = expected
        svc = self._service_with_resolver(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
        )

        svc._resolve_metadata("SPY")  # fault swallowed, nothing captured
        result = svc._qualify_ticker("SPY", CATALOG_NAME)

        assert result == expected
        mock_instrument_mapper.sync_qualification.assert_not_called()

    def test_unqualified_ticker_skips_bar_write(
        self,
        mock_catalog_manager,
        mock_metadata_service,
        mock_instrument_mapper,
        mock_bars,
        tmp_path,
    ):
        """End-to-end: an unresolved-venue ticker is skipped — no write_data, logged (AC3)."""
        resolver = MagicMock()
        resolver.resolve.return_value = _unresolved_metadata("ZZZ")
        mock_instrument_mapper.sync_qualification.return_value = None
        mock_metadata_service.get_instrument_sync.return_value = _fresh_instrument_row()

        svc = self._service_with_resolver(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
        )

        (tmp_path / "Z").mkdir()
        _write_daily_csv(tmp_path / "Z" / "ZZZ.txt", "2025-02-01")

        with (
            patch("src.services.firstrate.import_service.get_parser") as mock_get_parser,
            patch("src.services.firstrate.import_service.logger") as mock_logger,
        ):
            use_parser(mock_get_parser, mock_bars)

            results = svc.import_directory(
                source_dir=tmp_path,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
                timeframe="1-DAY-LAST",
            )

        assert len(results) == 1
        assert results[0].status == "skipped"
        assert results[0].outcome == "skipped"
        # The skip carries a venue-unresolved reason so the progress line does
        # not falsely report "already complete" (review EdgeCase #2).
        assert results[0].error is not None
        assert "venue unresolved" in results[0].error
        assert not bar_directory(mock_catalog_manager.resolve_catalog.return_value, DAILY).exists()
        assert any(
            call.args and call.args[0] == "ticker_unqualified"
            for call in mock_logger.info.call_args_list
        )

    def test_qualification_synced_once_across_timeframes(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper
    ):
        """Qualification runs at most once per ticker per run (review EdgeCase #3)."""
        resolver = MagicMock()
        resolver.resolve.return_value = _domain_metadata("SPY")
        mock_instrument_mapper.sync_qualification.return_value = InstrumentId.from_str("SPY.ARCA")
        svc = self._service_with_resolver(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
        )

        svc._resolve_metadata("SPY")
        first = svc._qualify_ticker("SPY", CATALOG_NAME)
        second = svc._qualify_ticker("SPY", CATALOG_NAME)  # e.g. another timeframe pass

        assert first == second == InstrumentId.from_str("SPY.ARCA")
        assert mock_instrument_mapper.sync_qualification.call_count == 1  # deduped

    def test_resolved_venue_missing_row_fails_loudly(
        self, mock_catalog_manager, mock_metadata_service, mock_instrument_mapper
    ):
        """A resolved venue with no catalog_instruments row is NOT mislabeled unresolved.

        Review Blind #1: sync returns None for a missing row too, so a resolved-
        venue ticker absent from company_profiles must fall back to the loud DB
        lookup, not be silently skipped as venue-unresolved.
        """
        from src.db.exceptions import InstrumentMappingError

        resolver = MagicMock()
        resolver.resolve.return_value = _domain_metadata("SPY")  # venue "ARCA"
        mock_instrument_mapper.sync_qualification.return_value = None  # no row
        mock_instrument_mapper.resolve_instrument_id.side_effect = InstrumentMappingError("no row")
        svc = self._service_with_resolver(
            mock_catalog_manager, mock_metadata_service, mock_instrument_mapper, resolver
        )

        svc._resolve_metadata("SPY")
        with pytest.raises(InstrumentMappingError):
            svc._qualify_ticker("SPY", CATALOG_NAME)


@pytest.mark.unit
class TestImportProgressLogging:
    """Story 2.7 AC1: per-ticker progress with running counts via structlog."""

    def test_progress_line_emitted_per_ticker_with_running_counts(
        self, configured_service, mock_metadata_service, mock_bars, tmp_path
    ):
        # Two tickers, both fresh → both imported as "new".
        (tmp_path / "A").mkdir()
        (tmp_path / "S").mkdir()
        _write_daily_csv(tmp_path / "A" / "AAPL.txt", "2025-02-01")
        _write_daily_csv(tmp_path / "S" / "SPY.txt", "2025-02-01")
        mock_metadata_service.get_instrument_sync.return_value = _fresh_instrument_row()

        with (
            patch("src.services.firstrate.import_service.get_parser") as mock_get_parser,
            patch("src.services.firstrate.import_service.logger") as mock_logger,
        ):
            use_parser(mock_get_parser, mock_bars)

            configured_service.import_directory(
                source_dir=tmp_path,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
                timeframe="1-DAY-LAST",
            )

        progress_calls = [
            call.kwargs
            for call in mock_logger.info.call_args_list
            if call.args and call.args[0] == "import_progress"
        ]
        # One progress line per ticker.
        assert len(progress_calls) == 2
        # Discovery is sorted: AAPL (A/) before SPY (S/).
        assert [c["ticker"] for c in progress_calls] == ["AAPL", "SPY"]
        assert [c["index"] for c in progress_calls] == [1, 2]
        assert all(c["total"] == 2 for c in progress_calls)
        # Running success count increments; the final line reflects both done.
        assert progress_calls[0]["success"] == 1
        assert progress_calls[-1]["success"] == 2
        assert progress_calls[-1]["failed"] == 0
        assert progress_calls[-1]["skipped"] == 0

    def test_progress_line_carries_error_on_failure(
        self, configured_service, mock_metadata_service, mock_instrument_mapper, mock_bars, tmp_path
    ):
        from src.db.exceptions import InstrumentMappingError

        (tmp_path / "B").mkdir()
        _write_daily_csv(tmp_path / "B" / "BAD.txt", "2025-02-01")
        mock_metadata_service.get_instrument_sync.return_value = _fresh_instrument_row()
        mock_instrument_mapper.resolve_instrument_id.side_effect = InstrumentMappingError("boom")

        with (
            patch("src.services.firstrate.import_service.get_parser") as mock_get_parser,
            patch("src.services.firstrate.import_service.logger") as mock_logger,
        ):
            use_parser(mock_get_parser, mock_bars)

            configured_service.import_directory(
                source_dir=tmp_path,
                catalog_name=CATALOG_NAME,
                asset_class=AssetClass.ETF,
                timeframe="1-DAY-LAST",
            )

        progress_calls = [
            call.kwargs
            for call in mock_logger.info.call_args_list
            if call.args and call.args[0] == "import_progress"
        ]
        assert len(progress_calls) == 1
        assert progress_calls[0]["failed"] == 1
        assert progress_calls[0]["error"] is not None
