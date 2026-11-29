"""The per-window equity tick on the real FirstRate TQQQ series (read-only).

Split-adjusted TQQQ trades under $1 from 2010-02-11 to 2013-10-17 (lowest low 0.1771), so
a window over that period ticks at 0.0001 and a later one at 0.01. Skipped where the
``firstrate-etf`` catalog is not present (CI). Run with ``--forked``.
"""

from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.model.objects import Price
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from src.services.firstrate.backtest_loader import build_equity
from src.services.firstrate.equity_ticks import window_min_low

pytestmark = pytest.mark.integration

CATALOG = Path(__file__).resolve().parents[3] / "data" / "catalogs" / "firstrate-etf"
BAR_TYPE = "TQQQ.NASDAQ-1-DAY-LAST-EXTERNAL"


def _bars(start: str, end: str):
    if not (CATALOG / "data" / "bar" / BAR_TYPE).is_dir():
        pytest.skip("firstrate-etf catalog with TQQQ daily bars is not available")
    catalog = ParquetDataCatalog(str(CATALOG))
    return catalog.bars(
        bar_types=[BAR_TYPE],
        start=pd.Timestamp(start, tz="UTC"),
        end=pd.Timestamp(end, tz="UTC"),
    )


def test_early_split_adjusted_tqqq_window_ticks_sub_cent():
    bars = _bars("2010-01-01", "2013-12-31")

    equity = build_equity("TQQQ.NASDAQ", "TQQQ", bars=bars)

    assert window_min_low(bars) == pytest.approx(0.1771)
    assert equity.price_increment == Price.from_str("0.0001")
    assert equity.price_precision == 4


def test_recent_tqqq_window_ticks_in_cents():
    bars = _bars("2020-01-01", "2024-12-31")

    equity = build_equity("TQQQ.NASDAQ", "TQQQ", bars=bars)

    assert window_min_low(bars) >= 1.0
    assert equity.price_increment == Price.from_str("0.0100")
