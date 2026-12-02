"""``read_bars`` reads an FX row's MID bars and every other row's LAST bars (FX freeze fix).

A real Parquet catalog in ``tmp_path``; the instrument metadata row is a stand-in.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from src.mcp_server.analysis import bars

pytestmark = pytest.mark.component

UTC = timezone.utc
DAY_NS = 86_400 * 10**9
START_NS = 1_704_153_600 * 10**9  # 2024-01-02 00:00 UTC


def _write(catalog: ParquetDataCatalog, bar_type: str, closes: list[str]) -> None:
    kind = BarType.from_str(bar_type)
    catalog.write_data(
        [
            Bar(
                kind,
                Price.from_str(c),
                Price.from_str(c),
                Price.from_str(c),
                Price.from_str(c),
                Quantity.from_int(1),
                START_NS + i * DAY_NS,
                START_NS + i * DAY_NS,
            )
            for i, c in enumerate(closes)
        ]
    )


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    """A catalog with EUR/USD MID and LAST bars, and AAPL LAST bars; metadata from ``rows``."""
    store = ParquetDataCatalog(str(tmp_path / "catalog"))
    _write(store, "EUR/USD.IDEALPRO-1-DAY-MID-EXTERNAL", ["1.10000", "1.10500"])
    _write(store, "EUR/USD.IDEALPRO-1-DAY-LAST-EXTERNAL", ["9.00000", "9.00000"])
    _write(store, "AAPL.NASDAQ-1-DAY-LAST-EXTERNAL", ["190.00", "191.50"])
    rows = {
        "EURUSD": SimpleNamespace(nautilus_id="EUR/USD.IDEALPRO", asset_class="FX"),
        "AAPL": SimpleNamespace(nautilus_id="AAPL.NASDAQ", asset_class="EQUITY"),
    }

    class FakeMetadata:
        def __init__(self, sync_repo):
            pass

        def get_instrument_sync(self, catalog_name, ticker):
            return rows.get(ticker)

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    manager = SimpleNamespace(resolve_catalog=lambda name: store)
    monkeypatch.setattr(bars, "require_catalog", lambda name: None)
    monkeypatch.setattr(bars, "catalog_manager", lambda: manager)
    monkeypatch.setattr(bars, "get_sync_session", Session)
    monkeypatch.setattr(bars, "SyncCatalogInstrumentRepository", lambda session: None)
    monkeypatch.setattr(bars, "MetadataService", FakeMetadata)
    return store


WINDOW = (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 31, tzinfo=UTC))


@pytest.mark.parametrize("timeframe", ["1-DAY", "1-DAY-MID", "1-DAY-LAST"])
def test_an_fx_row_reads_its_mid_bars(catalog, timeframe):
    frame = bars.read_bars("firstrate-fx", "eurusd", timeframe, *WINDOW)
    assert list(frame["close"]) == [1.1, 1.105]


@pytest.mark.parametrize("symbol", ["EUR/USD", "eur.usd"])
def test_an_fx_pair_is_found_by_any_spelling(catalog, symbol):
    frame = bars.read_bars("firstrate-fx", symbol, "1-DAY", *WINDOW)
    assert list(frame["close"]) == [1.1, 1.105]


@pytest.mark.parametrize("timeframe", ["1-DAY", "1-DAY-LAST"])
def test_an_equity_row_still_reads_its_last_bars(catalog, timeframe):
    frame = bars.read_bars("firstrate-stocks", "AAPL", timeframe, *WINDOW)
    assert list(frame["close"]) == [190.0, 191.5]


def test_an_equity_asked_for_mid_bars_is_refused(catalog):
    with pytest.raises(bars.ToolFailure) as caught:
        bars.read_bars("firstrate-stocks", "AAPL", "1-DAY-MID", *WINDOW)
    assert caught.value.code == "price_type_mismatch"
