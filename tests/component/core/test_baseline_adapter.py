"""``baseline_for_run``: a finished run's engine objects turned into baseline inputs.

Component tier: real Nautilus ``Bar`` and instrument objects, and a test-double engine whose
cache holds hand-built positions (no ``BacktestEngine`` run).
"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from src.core.baselines import adapter
from src.core.baselines.adapter import asset_class, baseline_for_run, build_inputs
from src.models.backtest_request import BacktestRequest
from src.services.crypto.coin_specs import get_coin_spec
from src.services.crypto.instrument_builder import build_crypto_pair
from src.services.fx.instrument_builder import build_fx_pair
from src.services.fx.pair_specs import get_pair_spec

pytestmark = pytest.mark.component

EQUITY = TestInstrumentProvider.equity("SPY", "XNAS")
DAY = 86_400 * 10**9
T0 = pd.Timestamp("2020-01-01", tz="UTC").value


def _bars(n: int = 300) -> list[Bar]:
    bar_type = BarType.from_str(f"{EQUITY.id}-1-DAY-LAST-EXTERNAL")
    out = []
    for i in range(n):
        close = 100 + (i % 11) + i * 0.05
        open_ = close - 0.3
        ts = T0 + i * DAY
        out.append(
            Bar(
                bar_type,
                Price.from_str(f"{open_:.2f}"),
                Price.from_str(f"{close + 1:.2f}"),
                Price.from_str(f"{open_ - 1:.2f}"),
                Price.from_str(f"{close:.2f}"),
                Quantity.from_int(1_000_000),
                ts,
                ts,
            )
        )
    return out


def _position(bars, entry, exit_, *, side=OrderSide.BUY, exit_at_open=False, qty=100):
    px_in = bars[entry].close.as_double()
    closed = exit_ is not None
    if closed:
        fill_bar = exit_ + 1 if exit_at_open else exit_
        px_out = (bars[fill_bar].open if exit_at_open else bars[fill_bar].close).as_double()
    return SimpleNamespace(
        instrument_id=EQUITY.id,
        entry=side,
        is_closed=closed,
        ts_opened=bars[entry].ts_init,
        ts_closed=bars[fill_bar].ts_init if closed else 0,
        avg_px_open=px_in,
        avg_px_close=px_out if closed else None,
        peak_qty=Quantity.from_int(qty),
        realized_pnl=Money(qty * (px_out - px_in) - 4 if closed else -2, USD),  # $2 a fill
    )


def _engine(positions):
    return SimpleNamespace(cache=SimpleNamespace(positions=lambda: positions))


def _request(**kw) -> BacktestRequest:
    fields = dict(
        strategy_type="connors_rsi_mean_rev",
        strategy_path="x:Y",
        symbol="SPY",
        instrument_id=str(EQUITY.id),
        start_date=pd.Timestamp("2020-01-01", tz="UTC").to_pydatetime(),
        end_date=pd.Timestamp("2020-12-31", tz="UTC").to_pydatetime(),
        bar_type="1-DAY-LAST",
        baseline_iterations=50,
        baseline_seed=3,
    )
    fields.update(kw)
    return BacktestRequest(**fields)


SETTINGS = SimpleNamespace(
    commission_per_share=Decimal("0.005"),
    commission_min_per_order=Decimal("1.00"),
    commission_max_rate=Decimal("0.005"),
    slippage_per_share=Decimal("0.01"),
)


def test_builds_bars_trades_and_costs_from_the_run():
    bars = _bars()
    positions = [
        _position(bars, 10, 14),
        _position(bars, 30, 31),
        _position(bars, 50, None),
        _position(bars, 60, 62, side=OrderSide.SELL),
    ]
    request = _request(cost_multiplier=2.0, fill_model="gap_aware")
    inputs = build_inputs(_engine(positions), request, bars, EQUITY, SETTINGS)
    assert len(inputs.bars) == 300
    assert inputs.bars.close[10] == pytest.approx(bars[10].close.as_double())
    assert inputs.bars.ts_ns[0] == T0
    trades = inputs.trades
    assert [(t.entry_bar, t.exit_bar, t.side) for t in trades] == [
        (10, 14, "LONG"),
        (30, 31, "LONG"),
        (50, None, "LONG"),
        (60, 62, "SHORT"),
    ]
    assert trades[0].qty == 100 and trades[0].realized_pnl == pytest.approx(
        positions[0].realized_pnl.as_double()
    )
    spec = inputs.costs
    assert spec.multiplier == 2.0
    assert spec.slippage_per_share == pytest.approx(0.01)
    assert spec.slippage_prob == 0.01
    assert spec.tick_size == pytest.approx(0.01) and spec.size_increment == 1.0
    assert inputs.fill_model == "gap_aware"


def test_next_open_exits_are_recognised_and_mapped_to_their_signal_bars():
    bars = _bars()
    positions = [_position(bars, e, e + 3, exit_at_open=True) for e in (10, 40, 70, 100)]
    inputs = build_inputs(_engine(positions), _request(), bars, EQUITY, SETTINGS)
    assert inputs.conventions.exit == "next_open" and inputs.conventions.entry == "close"
    assert [t.exit_bar for t in inputs.trades] == [13, 43, 73, 103]


def test_baseline_for_run_returns_the_simulated_comparison():
    bars = _bars()
    positions = [_position(bars, e, e + 2) for e in range(10, 250, 12)]
    result = baseline_for_run(
        _engine(positions), _request(holdout_start=date(2020, 6, 1)), bars, EQUITY, SETTINGS
    )
    assert result["iterations"] == 50 and result["seed"] == 3
    assert [p["part"] for p in result["parts"]] == ["in_sample", "out_of_sample"]
    assert result["fill_model"] == "default"
    gap = result["parts"][0]["reconciliation"]["gap_pct"]
    assert gap is not None and gap < 1.0


def test_baseline_is_off_at_zero_iterations():
    assert baseline_for_run(_engine([]), _request(baseline_iterations=0), _bars(5), EQUITY) is None


@pytest.mark.parametrize(
    "instrument,label",
    [
        (TestInstrumentProvider.es_future(2024, 3), "futures"),
        (build_fx_pair(get_pair_spec("EURUSD")), "spot FX"),
        (build_crypto_pair(get_coin_spec("BTC")), "spot crypto"),
    ],
)
def test_futures_fx_and_crypto_runs_are_not_supported_with_the_asset_class_named(instrument, label):
    assert asset_class(instrument) == label
    result = baseline_for_run(_engine([]), _request(), _bars(5), instrument, SETTINGS)
    (part,) = result["parts"]
    assert part["status"] == "not_supported"
    assert label in part["reason"]


def test_equities_are_supported():
    assert asset_class(EQUITY) is None


def test_adapter_has_no_custom_strategy_imports():
    source = open(adapter.__file__).read()
    assert "strategies.custom" not in source
