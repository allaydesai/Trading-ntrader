"""``DataCatalogService.query_bars`` bounds in exact nanoseconds (a real temp catalog)."""

from datetime import datetime, timezone

import pytest
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.objects import Price, Quantity

from src.services.data_catalog import DataCatalogService

pytestmark = pytest.mark.component

#: A daily bar closing at the last microsecond of 2024-01-01 UTC (a crypto or CSV daily bar).
CLOSE = datetime(2024, 1, 1, 23, 59, 59, 999999, tzinfo=timezone.utc)
CLOSE_NS = 1_704_153_599_999_999_000


@pytest.fixture
def service(tmp_path) -> DataCatalogService:
    service = DataCatalogService(catalog_path=tmp_path / "catalog")
    bar_type = BarType.from_str("AAPL.NASDAQ-1-DAY-LAST-EXTERNAL")
    px = Price.from_str("100.00")
    bar = Bar(bar_type, px, px, px, px, Quantity.from_int(1), CLOSE_NS, CLOSE_NS)
    service.catalog.write_data([bar])
    return service


def test_a_window_ending_at_the_close_holds_it(service):
    """``int(end.timestamp() * 1e9)`` lands below the close and used to drop the bar."""
    day = CLOSE.replace(hour=0, minute=0, second=0, microsecond=0)
    bars = service.query_bars("AAPL.NASDAQ", day, CLOSE, "1-DAY-LAST")
    assert [b.ts_init for b in bars] == [CLOSE_NS]


def test_a_window_starting_at_the_close_holds_it(service):
    bars = service.query_bars("AAPL.NASDAQ", CLOSE, CLOSE.replace(year=2025), "1-DAY-LAST")
    assert [b.ts_init for b in bars] == [CLOSE_NS]
