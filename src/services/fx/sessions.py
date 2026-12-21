"""The FX trading day: the New York 17:00 cutoff (design section 9, decision D5).

The spot FX week runs Sunday 17:00 to Friday 17:00 America/New_York, and a trade date ``D``
covers ``D-1 17:00`` to ``D 17:00`` New York time. The interval is left-open,
``(D-1 17:00, D 17:00]``: bars are stamped at their close (``src.services.bar_timestamps``),
so a stamp at exactly 17:00 is the close of the trade date ending then (Friday's last bar and
every daily bar closing ``D 17:00`` are ``D``), and Sunday's first bar, closing after 17:00,
is Monday. The rule is ``(New York wall clock + 7 hours - 1 ns).date()``, the same dates the
FirstRate daily rows carry. Pure pandas: reporting, mark-to-market (M3) and strategies (M6)
share it.
"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

NEW_YORK = "America/New_York"
#: 17:00 New York + 7h = the next calendar day's 00:00; less 1 ns, so 17:00 itself closes D.
_ROLL = pd.Timedelta(hours=7) - pd.Timedelta(1, unit="ns")


def fx_trade_date(ts_ns: int) -> date:
    """The FX trade date of the UTC nanosecond timestamp ``ts_ns``."""
    wall = pd.Timestamp(ts_ns, unit="ns", tz="UTC").tz_convert(NEW_YORK).tz_localize(None)
    return (wall + _ROLL).date()


def fx_trade_days(ts_ns: np.ndarray) -> pd.DatetimeIndex:
    """:func:`fx_trade_date` of each timestamp, as UTC midnight of that date (vectorised)."""
    wall = pd.to_datetime(ts_ns, unit="ns", utc=True).tz_convert(NEW_YORK).tz_localize(None)
    return (wall + _ROLL).normalize().tz_localize("UTC")
