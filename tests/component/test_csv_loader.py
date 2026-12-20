"""Tests for CSV loader service."""

import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from nautilus_trader.model.data import Bar

from src.services.csv_loader import CSVLoader, ValidationError


class TestCSVLoader:
    """Test cases for CSVLoader service."""

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_init_default(self, mock_catalog_service_class):
        """Test CSV loader initialization with defaults."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()
        assert loader.conflict_mode == "skip"
        assert loader.catalog_service is not None

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_init_with_conflict_mode(self, mock_catalog_service_class):
        """Test CSV loader initialization with custom conflict mode."""
        mock_catalog_service = MagicMock()
        loader = CSVLoader(catalog_service=mock_catalog_service, conflict_mode="overwrite")
        assert loader.conflict_mode == "overwrite"
        assert loader.catalog_service == mock_catalog_service

    @pytest.mark.asyncio
    @patch("src.services.csv_loader.DataCatalogService")
    async def test_load_file_not_exists(self, mock_catalog_service_class):
        """Test load_file with non-existent file."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()
        non_existent_file = Path("/non/existent/file.csv")

        with pytest.raises(FileNotFoundError, match="CSV file not found"):
            await loader.load_file(non_existent_file, "AAPL", "NASDAQ")

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_validate_columns_valid(self, mock_catalog_service_class):
        """Test _validate_columns with valid DataFrame."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()
        df = pd.DataFrame(
            {
                "timestamp": ["2024-01-01"],
                "open": [100.0],
                "high": [101.0],
                "low": [99.0],
                "close": [100.5],
                "volume": [1000],
            }
        )

        # Should not raise any exception
        loader._validate_columns(df)

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_validate_columns_missing_required(self, mock_catalog_service_class):
        """Test _validate_columns with missing required columns."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()
        df = pd.DataFrame(
            {
                "timestamp": ["2024-01-01"],
                "open": [100.0],
                "high": [101.0],
                # Missing 'low', 'close', 'volume'
            }
        )

        with pytest.raises(ValidationError, match="Missing required columns"):
            loader._validate_columns(df)

    @pytest.mark.asyncio
    @patch("src.services.csv_loader.DataCatalogService")
    async def test_convert_to_bars_valid(self, mock_catalog_service_class):
        """Test _convert_to_bars with valid data."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()
        df = pd.DataFrame(
            {
                "timestamp": ["2024-01-01 09:30:00"],
                "open": [100.50],
                "high": [101.00],
                "low": [100.25],
                "close": [100.75],
                "volume": [10000],
            }
        )

        bars, errors = await loader._convert_to_bars(df, "AAPL", "NASDAQ", "1-MINUTE-LAST")

        assert len(bars) == 1
        assert len(errors) == 0
        bar = bars[0]
        assert isinstance(bar, Bar)
        assert bar.open.as_double() == 100.50
        assert bar.high.as_double() == 101.00
        assert bar.low.as_double() == 100.25
        assert bar.close.as_double() == 100.75
        assert bar.volume.as_double() == 10000.0

    @pytest.mark.asyncio
    @patch("src.services.csv_loader.DataCatalogService")
    async def test_convert_to_bars_invalid_data(self, mock_catalog_service_class):
        """Test _convert_to_bars with invalid data."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()
        df = pd.DataFrame(
            {
                "timestamp": ["invalid-date"],
                "open": ["not-a-number"],
                "high": [101.00],
                "low": [100.25],
                "close": [100.75],
                "volume": [10000],
            }
        )

        bars, errors = await loader._convert_to_bars(df, "AAPL", "NASDAQ", "1-MINUTE-LAST")

        # Should collect validation errors rather than raising
        assert len(bars) == 0
        assert len(errors) > 0
        assert "Invalid timestamp format" in errors[0] or "Invalid OHLCV data" in errors[0]

    @pytest.mark.asyncio
    @patch("src.services.csv_loader.DataCatalogService")
    async def test_convert_to_bars_timezone_handling(self, mock_catalog_service_class):
        """Test _convert_to_bars handles timezone correctly."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()
        df = pd.DataFrame(
            {
                "timestamp": ["2024-01-01 09:30:00"],
                "open": [100.50],
                "high": [101.00],
                "low": [100.25],
                "close": [100.75],
                "volume": [10000],
            }
        )

        bars, errors = await loader._convert_to_bars(df, "AAPL", "NASDAQ", "1-MINUTE-LAST")

        assert len(bars) == 1
        assert len(errors) == 0
        # Bar timestamps are in nanoseconds (UTC)
        bar = bars[0]
        assert bar.ts_event > 0  # Should have valid timestamp

    @pytest.mark.asyncio
    @patch("src.services.csv_loader.DataCatalogService")
    async def test_convert_to_bars_ohlc_validation(self, mock_catalog_service_class):
        """Test _convert_to_bars validates OHLC relationships."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()

        # Invalid: high < low
        df = pd.DataFrame(
            {
                "timestamp": ["2024-01-01 09:30:00"],
                "open": [100.50],
                "high": [99.00],  # high less than low - invalid
                "low": [100.25],
                "close": [100.75],
                "volume": [10000],
            }
        )

        bars, errors = await loader._convert_to_bars(df, "AAPL", "NASDAQ", "1-MINUTE-LAST")

        # Should have validation error
        assert len(bars) == 0
        assert len(errors) > 0
        assert "high" in errors[0].lower() and "low" in errors[0].lower()

    @pytest.mark.asyncio
    @patch("src.services.csv_loader.pd.read_csv")
    @patch("src.services.csv_loader.DataCatalogService")
    async def test_load_file_success(self, mock_catalog_service_class, mock_read_csv):
        """Test successful load_file workflow."""
        # Create a temporary file for testing
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_file = Path(f.name)

        try:
            # Mock pandas read_csv
            mock_df = pd.DataFrame(
                {
                    "timestamp": ["2024-01-01 09:30:00"],
                    "open": [100.50],
                    "high": [101.00],
                    "low": [100.25],
                    "close": [100.75],
                    "volume": [10000],
                }
            )
            mock_read_csv.return_value = mock_df

            # Mock catalog service
            mock_catalog_service = MagicMock()
            mock_catalog_service.get_availability.return_value = None  # No existing data
            mock_catalog_service.write_bars = MagicMock()
            mock_catalog_service.catalog_path = Path("/tmp/catalog")
            mock_catalog_service_class.return_value = mock_catalog_service

            # Mock glob to return no files initially
            with patch.object(Path, "glob", return_value=[]):
                loader = CSVLoader(catalog_service=mock_catalog_service)
                result = await loader.load_file(csv_file, "AAPL", "NASDAQ", "1-MINUTE-LAST")

            # Verify result structure
            assert result["file"] == str(csv_file)
            assert result["instrument_id"] == "AAPL.NASDAQ"
            assert result["bar_type_spec"] == "1-MINUTE-LAST"
            assert result["rows_processed"] == 1
            assert result["bars_written"] == 1
            assert result["conflicts_skipped"] == 0
            assert len(result["validation_errors"]) == 0

            # Verify pandas was called
            mock_read_csv.assert_called_once_with(csv_file)

            # Verify catalog write was called
            mock_catalog_service.write_bars.assert_called_once()

        finally:
            # Clean up temp file
            csv_file.unlink(missing_ok=True)

    @pytest.mark.asyncio
    @patch("src.services.csv_loader.pd.read_csv")
    @patch("src.services.csv_loader.DataCatalogService")
    async def test_load_file_with_validation_error(self, mock_catalog_service_class, mock_read_csv):
        """Test load_file with CSV validation error."""
        # Create a temporary file for testing
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_file = Path(f.name)

        try:
            # Mock pandas read_csv with invalid DataFrame
            mock_df = pd.DataFrame(
                {
                    "timestamp": ["2024-01-01 09:30:00"],
                    "open": [100.50],
                    # Missing required columns
                }
            )
            mock_read_csv.return_value = mock_df

            mock_catalog_service_class.return_value = MagicMock()
            loader = CSVLoader()

            with pytest.raises(ValidationError, match="Missing required columns"):
                await loader.load_file(csv_file, "AAPL", "NASDAQ", "1-MINUTE-LAST")

        finally:
            # Clean up temp file
            csv_file.unlink(missing_ok=True)

    @pytest.mark.asyncio
    @patch("src.services.csv_loader.pd.read_csv")
    @patch("src.services.csv_loader.DataCatalogService")
    async def test_load_file_skip_conflicts(self, mock_catalog_service_class, mock_read_csv):
        """Test load_file with conflict_mode='skip'."""
        # Create a temporary file
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_file = Path(f.name)

        try:
            # Mock pandas read_csv
            mock_df = pd.DataFrame(
                {
                    "timestamp": ["2024-01-01 09:30:00"],
                    "open": [100.50],
                    "high": [101.00],
                    "low": [100.25],
                    "close": [100.75],
                    "volume": [10000],
                }
            )
            mock_read_csv.return_value = mock_df

            # Mock catalog service with existing data
            mock_catalog_service = MagicMock()
            mock_availability = MagicMock()
            mock_availability.start_date = datetime(2024, 1, 1, tzinfo=timezone.utc)
            mock_availability.end_date = datetime(2024, 1, 2, tzinfo=timezone.utc)
            mock_catalog_service.get_availability.return_value = mock_availability
            mock_catalog_service.catalog_path = Path("/tmp/catalog")
            mock_catalog_service_class.return_value = mock_catalog_service

            # Mock glob to return no files
            with patch.object(Path, "glob", return_value=[]):
                loader = CSVLoader(catalog_service=mock_catalog_service, conflict_mode="skip")
                result = await loader.load_file(csv_file, "AAPL", "NASDAQ", "1-MINUTE-LAST")

            # Should skip all bars due to existing data
            assert result["bars_written"] == 0
            assert result["conflicts_skipped"] == 1  # 1 bar in the CSV
            mock_catalog_service.write_bars.assert_not_called()

        finally:
            csv_file.unlink(missing_ok=True)

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_parse_timestamp_valid(self, mock_catalog_service_class):
        """Test _parse_timestamp with valid timestamp."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()

        timestamp = loader._parse_timestamp("2024-01-01 09:30:00", 1)

        assert isinstance(timestamp, pd.Timestamp)
        assert timestamp.tz is not None  # Should be timezone-aware

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_parse_timestamp_invalid(self, mock_catalog_service_class):
        """Test _parse_timestamp with invalid timestamp."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()

        with pytest.raises(ValidationError, match="Invalid timestamp format"):
            loader._parse_timestamp("not-a-date", 1)

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_validate_ohlcv_valid(self, mock_catalog_service_class):
        """Test _validate_ohlcv with valid OHLCV data."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()

        row = pd.Series(
            {
                "open": 100.50,
                "high": 101.00,
                "low": 100.25,
                "close": 100.75,
                "volume": 10000,
            }
        )

        # Should not raise
        open_p, high_p, low_p, close_p, volume = loader._validate_ohlcv(row, 1)

        assert open_p.as_double() == 100.50
        assert high_p.as_double() == 101.00
        assert low_p.as_double() == 100.25
        assert close_p.as_double() == 100.75
        assert volume.as_double() == 10000.0

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_validate_ohlcv_negative_price(self, mock_catalog_service_class):
        """Test _validate_ohlcv rejects negative prices."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()

        row = pd.Series(
            {
                "open": -100.50,  # Negative price
                "high": 101.00,
                "low": 100.25,
                "close": 100.75,
                "volume": 10000,
            }
        )

        with pytest.raises(ValidationError, match="open must be > 0"):
            loader._validate_ohlcv(row, 1)

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_validate_ohlcv_high_less_than_low(self, mock_catalog_service_class):
        """Test _validate_ohlcv rejects high < low."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()

        row = pd.Series(
            {
                "open": 100.50,
                "high": 100.00,  # High less than low
                "low": 100.25,
                "close": 100.75,
                "volume": 10000,
            }
        )

        with pytest.raises(ValidationError, match="high.*must be.*low"):
            loader._validate_ohlcv(row, 1)

    @patch("src.services.csv_loader.DataCatalogService")
    @pytest.mark.component
    def test_validate_ohlcv_negative_volume(self, mock_catalog_service_class):
        """Test _validate_ohlcv rejects negative volume."""
        mock_catalog_service_class.return_value = MagicMock()
        loader = CSVLoader()

        row = pd.Series(
            {
                "open": 100.50,
                "high": 101.00,
                "low": 100.25,
                "close": 100.75,
                "volume": -1000,  # Negative volume
            }
        )

        with pytest.raises(ValidationError, match="volume must be >= 0"):
            loader._validate_ohlcv(row, 1)


def _one_row(timestamp: str) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "timestamp": [timestamp],
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.5],
            "volume": [1000],
        }
    )


@pytest.mark.component
@pytest.mark.parametrize(
    ("spec", "mode", "stored"),
    [
        ("1-MINUTE-LAST", "open", "2024-01-02 14:31"),  # opens 14:30, stored at its close
        ("1-HOUR-LAST", "open", "2024-01-02 15:30"),
        ("1-DAY-LAST", "open", "2024-01-02 23:59:59.999999"),  # the end of its UTC day
        ("1-MINUTE-LAST", "close", "2024-01-02 14:30"),  # already a close: never shifted
        ("1-DAY-LAST", "close", "2024-01-02 14:30"),
    ],
)
async def test_csv_bars_are_stored_at_their_close_and_never_shifted_twice(spec, mode, stored):
    with patch("src.services.csv_loader.DataCatalogService"):
        loader = CSVLoader(bar_timestamp=mode)
    stamp = "2024-01-02 14:30:00" if spec != "1-DAY-LAST" or mode == "close" else "2024-01-02"
    bars, errors = await loader._convert_to_bars(_one_row(stamp), "AAPL", "NASDAQ", spec)
    assert errors == []
    expected = pd.Timestamp(stored, tz="UTC")
    assert bars[0].ts_event == bars[0].ts_init == expected.value
    assert bars[0].open.as_double() == 100.0 and bars[0].close.as_double() == 100.5


@pytest.mark.component
def test_csv_loader_refuses_an_unknown_bar_timestamp():
    with patch("src.services.csv_loader.DataCatalogService"):
        with pytest.raises(ValueError, match="bar_timestamp"):
            CSVLoader(bar_timestamp="middle")  # type: ignore[arg-type]


@pytest.mark.component
async def test_an_open_labelled_spec_with_no_close_rule_is_refused():
    with patch("src.services.csv_loader.DataCatalogService"):
        loader = CSVLoader()
    with pytest.raises(ValueError, match="no close-stamp rule"):
        await loader._convert_to_bars(_one_row("2024-01-02"), "AAPL", "NASDAQ", "1-WEEK-LAST")


def _catalog_with(tmp_path, stamps: list[int]):
    """A real catalog holding 1-minute AAPL bars at ``stamps`` (price 100.00)."""
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.objects import Price, Quantity

    from src.services.data_catalog import DataCatalogService

    service = DataCatalogService(catalog_path=tmp_path / "catalog")
    bar_type = BarType.from_str("AAPL.NASDAQ-1-MINUTE-LAST-EXTERNAL")
    px = Price.from_str("100.00")
    service.catalog.write_data(
        [Bar(bar_type, px, px, px, px, Quantity.from_int(1), t, t) for t in stamps]
    )
    return service, str(bar_type)


def _minute_csv(tmp_path, minutes: range):
    csv = tmp_path / "aapl.csv"
    rows = [f"2024-01-02 14:3{m}:00,100,101,99,100.5,1000" for m in minutes]
    csv.write_text("timestamp,open,high,low,close,volume\n" + "\n".join(rows) + "\n")
    return csv


MINUTE = 60_000_000_000
OPENS = [pd.Timestamp(f"2024-01-02 14:3{m}", tz="UTC").value for m in range(4)]


@pytest.mark.component
async def test_replace_rebuilds_a_series_stored_at_its_opens(tmp_path):
    """Re-importing the same file with ``replace`` swaps an open-stamped series whole."""
    service, bar_type = _catalog_with(tmp_path, OPENS[:3])  # stored before close stamps
    loader = CSVLoader(catalog_service=service, conflict_mode="replace")

    result = await loader.load_file(
        _minute_csv(tmp_path, range(3)), "AAPL", "NASDAQ", "1-MINUTE-LAST"
    )

    assert result["bars_written"] == 3
    stored = service.catalog.bars(bar_types=[bar_type])
    assert [b.ts_init for b in stored] == [t + MINUTE for t in OPENS[:3]]  # closes only


@pytest.mark.component
async def test_a_partial_overwrite_keeps_the_close_stamped_bar_before_it(tmp_path):
    """Overwriting rows 14:32-14:33 must not delete the 14:31 row's bar (closing 14:32)."""
    service, bar_type = _catalog_with(tmp_path, [t + MINUTE for t in OPENS])  # close-stamped
    loader = CSVLoader(catalog_service=service, conflict_mode="overwrite")

    await loader.load_file(_minute_csv(tmp_path, range(2, 4)), "AAPL", "NASDAQ", "1-MINUTE-LAST")

    stored = service.catalog.bars(bar_types=[bar_type])
    assert [b.ts_init for b in stored] == [t + MINUTE for t in OPENS]
    assert [b.close.as_double() for b in stored] == [100.0, 100.0, 100.5, 100.5]


@pytest.mark.component
async def test_replace_stops_when_the_old_series_cannot_be_deleted(tmp_path):
    """Writing anyway would leave open-stamped bars beside close-stamped ones."""
    service, bar_type = _catalog_with(tmp_path, OPENS[:3])
    loader = CSVLoader(catalog_service=service, conflict_mode="replace")
    service.write_bars = MagicMock()  # type: ignore[method-assign]
    with patch.object(service.catalog, "delete_data_range", side_effect=OSError("read-only")):
        with pytest.raises(OSError, match="read-only"):
            await loader.load_file(
                _minute_csv(tmp_path, range(3)), "AAPL", "NASDAQ", "1-MINUTE-LAST"
            )
    service.write_bars.assert_not_called()
    assert [b.ts_init for b in service.catalog.bars(bar_types=[bar_type])] == OPENS[:3]


@pytest.mark.component
async def test_replace_writes_a_reverse_ordered_file_in_time_order(tmp_path):
    """Rows newest-first: the series is replaced (sorted), never deleted and then refused."""
    service, bar_type = _catalog_with(tmp_path, OPENS[:3])
    csv = tmp_path / "aapl.csv"
    rows = [f"2024-01-02 14:3{m}:00,100,101,99,100.5,1000" for m in (2, 1, 0)]
    csv.write_text("timestamp,open,high,low,close,volume\n" + "\n".join(rows) + "\n")
    loader = CSVLoader(catalog_service=service, conflict_mode="replace")

    result = await loader.load_file(csv, "AAPL", "NASDAQ", "1-MINUTE-LAST")

    assert result["bars_written"] == 3
    stored = service.catalog.bars(bar_types=[bar_type])
    assert [b.ts_init for b in stored] == [t + MINUTE for t in OPENS[:3]]


@pytest.mark.component
async def test_replace_into_an_empty_catalog_writes_the_series(tmp_path):
    from src.services.data_catalog import DataCatalogService

    service = DataCatalogService(catalog_path=tmp_path / "catalog")
    loader = CSVLoader(catalog_service=service, conflict_mode="replace")
    result = await loader.load_file(
        _minute_csv(tmp_path, range(2)), "AAPL", "NASDAQ", "1-MINUTE-LAST"
    )
    assert result["bars_written"] == 2
