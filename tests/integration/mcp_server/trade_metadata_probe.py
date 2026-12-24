"""A stub strategy that annotates its trades, and the data to run it, for the metadata tests.

Positions (a hedging venue gives each its own opening order), by bar index:

* bar 1: buys; annotated with a mixed-type object (the first trade)
* bar 3: a far-below-market limit buy annotated ``{"never": True}``, cancelled on bar 4
* bar 4: closes the first position
* bar 5: buys; annotated ``{}`` (the second trade); closed on bar 8
* bar 9: buys with no annotation; still open at the end (the third trade)

Modes make ``trade_annotations()`` return something invalid, bypassing the recorder.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pandas as pd
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.trading.strategy import Strategy

from src.core.trade_annotations import AnnotationError, TradeAnnotations

FIRST_ANNOTATION = {
    "setup": "breakout",
    "signal_score": Decimal("2.50"),
    "flags": {"momentum": True, "regime": "trend"},
    "small": 1e-05,
    "level": 123456.789,
    "tags": ["a", "b"],
    "seen": datetime(2024, 1, 2, 14, 30, tzinfo=timezone.utc),
    "missing": None,
}
STORED_FIRST_ANNOTATION = {
    "setup": "breakout",
    "signal_score": "2.5",
    "flags": {"momentum": True, "regime": "trend"},
    "small": 1e-05,
    "level": 123456.789,
    "tags": ["a", "b"],
    "seen": "2024-01-02T14:30:00+00:00",
    "missing": None,
}
BAD_MODES = ("nan", "native_key", "nul_key", "not_a_mapping", "raises_nul")


class ProbeConfig(StrategyConfig, frozen=True):
    instrument_id: str
    bar_type: str
    mode: str = "ok"


class AnnotatingProbe(Strategy):
    def __init__(self, config: ProbeConfig, instrument: Instrument) -> None:
        super().__init__(config)
        self.instrument = instrument
        self.recorder = TradeAnnotations()
        self.bars_seen = 0
        self.resting = None

    def on_start(self) -> None:
        self.subscribe_bars(BarType.from_str(self.config.bar_type))

    def _buy(self, metadata=None):
        order = self.order_factory.market(self.instrument.id, OrderSide.BUY, Quantity.from_int(100))
        self.submit_order(order)
        if metadata is not None:
            self.recorder.record(str(order.client_order_id), metadata)

    def on_bar(self, bar: Bar) -> None:
        n = self.bars_seen
        self.bars_seen += 1
        if n == 1:
            self._buy(FIRST_ANNOTATION)
        elif n == 3:
            self.resting = self.order_factory.limit(
                self.instrument.id, OrderSide.BUY, Quantity.from_int(100), Price.from_str("1.00")
            )
            self.submit_order(self.resting)
            self.recorder.record(str(self.resting.client_order_id), {"never": True})
        elif n == 4:
            self.cancel_order(self.resting)
            self.close_all_positions(self.instrument.id)
        elif n == 5:
            self._buy({})
        elif n == 8:
            self.close_all_positions(self.instrument.id)
        elif n == 9:
            self._buy()

    def trade_annotations(self):
        mode = self.config.mode
        if mode == "nan":
            return {"O-1": {"flags": {"momentum": float("nan")}}}
        if mode == "native_key":
            return {self.cache.orders()[0].client_order_id: {"a": 1}}
        if mode == "nul_key":
            return {"O-1": {"bad\x00key": 1}}
        if mode == "not_a_mapping":
            return [("O-1", {})]
        if mode == "raises_nul":  # the strategy's own error, with text PostgreSQL cannot store
            raise AnnotationError("bad\x00key")
        return self.recorder.snapshot()


def make_instrument() -> Instrument:
    return TestInstrumentProvider.equity(symbol="AAPL", venue="NASDAQ")


def make_bars(instrument: Instrument, count: int = 12, *, zigzag: bool = False) -> list[Bar]:
    """Daily bars stamped at the 21:00 UTC close: drifting up from 100.00, or a zigzag."""
    bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
    start = pd.Timestamp("2024-01-01 21:00", tz="UTC")
    bars = []
    for i in range(count):
        close = 100.0 + (abs(i % 8 - 4) * 2 if zigzag else i)
        stamp = int((start + pd.Timedelta(days=i)).value)
        bars.append(
            Bar(
                bar_type,
                Price.from_str(f"{close - 0.5:.2f}"),
                Price.from_str(f"{close + 1:.2f}"),
                Price.from_str(f"{close - 1:.2f}"),
                Price.from_str(f"{close:.2f}"),
                Quantity.from_int(1_000_000),
                stamp,
                stamp,
            )
        )
    return bars


def probe(instrument: Instrument, mode: str = "ok") -> AnnotatingProbe:
    bar_type = f"{instrument.id}-1-DAY-LAST-EXTERNAL"
    config = ProbeConfig(
        instrument_id=str(InstrumentId.from_str(str(instrument.id))), bar_type=bar_type, mode=mode
    )
    return AnnotatingProbe(config, instrument)
