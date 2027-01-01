"""A series whose files differ in price precision can be read (nautilus 1.231)."""

import pytest
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from src.services.bar_catalog import BarCatalog

pytestmark = pytest.mark.component

BAR_TYPE = BarType.from_str("AAPL.NASDAQ-1-MINUTE-LAST-EXTERNAL")
MINUTE = 60_000_000_000


def _bar(minute: int, price: str) -> Bar:
    px = Price.from_str(price)
    return Bar(BAR_TYPE, px, px, px, px, Quantity.from_int(1), minute * MINUTE, minute * MINUTE)


@pytest.fixture
def mixed(tmp_path) -> str:
    """Two files: minutes 1-2 at two decimals, minutes 3-4 at one."""
    catalog = ParquetDataCatalog(str(tmp_path))
    catalog.write_data([_bar(1, "100.25"), _bar(2, "100.50")])
    catalog.write_data([_bar(3, "101.5"), _bar(4, "102.5")])
    return str(tmp_path)


def test_the_stock_catalog_refuses_the_series(mixed):
    """The canary: when this reads, ``BarCatalog`` can go."""
    with pytest.raises(RuntimeError, match="price_precision"):
        ParquetDataCatalog(mixed).bars(bar_types=[str(BAR_TYPE)])


def test_every_bar_comes_back_in_time_order_at_its_own_precision(mixed):
    bars = BarCatalog(mixed).bars(bar_types=[str(BAR_TYPE)])

    assert [(b.ts_init // MINUTE, str(b.close)) for b in bars] == [
        (1, "100.25"),
        (2, "100.50"),
        (3, "101.5"),
        (4, "102.5"),
    ]


def test_a_range_still_limits_the_read(mixed):
    bars = BarCatalog(mixed).bars(bar_types=[str(BAR_TYPE)], start=2 * MINUTE, end=3 * MINUTE)

    assert [b.ts_init // MINUTE for b in bars] == [2, 3]


def test_a_series_that_is_not_there_is_empty(mixed):
    assert BarCatalog(mixed).bars(bar_types=["MSFT.NASDAQ-1-MINUTE-LAST-EXTERNAL"]) == []
