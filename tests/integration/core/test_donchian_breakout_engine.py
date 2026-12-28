"""``donchian_breakout`` through NTrader's production backtest path, one run per asset class.

The strategy's own rules (channels, stop, sizing arithmetic, tick snapping of the stop level)
are tested in the private strategies submodule on synthetic bars. These tests cover what only
NTrader wires up: the ``BacktestOrchestrator`` with the production venue for each asset class
(IBKR equity costs, the futures margin gate, FX spot with its modelled spread, Kraken spot
crypto with its no-short guard), the default fill model the research server uses, and real
FirstRate daily bars:

- every order is a MARKET order sent on the signal bar, so it fills on that bar (design D3);
  no order carries a price, so there is no limit or stop price to put on the tick;
- nothing is denied or rejected (margin, crypto ``CRYPTO_SPOT_NO_SHORT``, precision);
- entries are sized in the instrument's own unit: whole shares, whole contracts, whole FX
  base units, fractional coins;
- shorts are taken on futures and FX with ``allow_short`` on, and never on spot crypto.

The bars are excerpts of ``/path/to/market-data/raw`` under ``tests/fixtures/donchian_breakout/``
(EURUSD reuses the FX M6 excerpt). The strategy lives in the private submodule, so the tests
skip without it (CI). Run with ``--forked`` (C extensions).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from itertools import chain
from pathlib import Path

import pandas as pd
import pytest
import yaml
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType
from nautilus_trader.model.events import OrderDenied, OrderRejected
from nautilus_trader.model.identifiers import InstrumentId

from src.models.backtest_request import BacktestRequest
from src.services.crypto.coin_specs import get_coin_spec
from src.services.crypto.instrument_builder import build_crypto_pair
from src.services.firstrate.backtest_loader import build_equity
from src.services.firstrate.parsers.firstrate_crypto_parser import FirstRateCryptoParser
from src.services.firstrate.parsers.firstrate_csv_parser import FirstRateCsvParser
from src.services.firstrate.parsers.firstrate_futures_parser import FirstRateFuturesParser
from src.services.firstrate.parsers.firstrate_fx_parser import FirstRateFxParser
from src.services.futures.contract_specs import get_contract_spec
from src.services.futures.instrument_builder import build_futures_contract
from src.services.fx.instrument_builder import build_fx_pair
from src.services.fx.pair_specs import get_pair_spec

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
MODULE = "src.core.strategies.custom.donchian_breakout"
BALANCE = Decimal("1000000")


@dataclass
class Run:
    instrument: object
    bars: list[Bar]
    orders: list
    positions: list
    total_trades: int
    shorts_skipped: int  # spot crypto's skipped short breakouts (``_crypto.CryptoNotes``)


def _aapl():
    bar_type = BarType.from_str("AAPL.NASDAQ-1-DAY-LAST-EXTERNAL")
    path = FIXTURES / "donchian_breakout" / "AAPL_2019_1day_adjsplit.txt"
    bars = FirstRateCsvParser().parse_file(path, bar_type.instrument_id, bar_type)
    return build_equity("AAPL.NASDAQ", "AAPL", bars), bars


def _cl():
    contract = build_futures_contract(get_contract_spec("CL"))
    bar_type = BarType.from_str(f"{contract.id}-1-DAY-LAST-EXTERNAL")
    path = FIXTURES / "donchian_breakout" / "CL_2014-03_2015-03_1day_continuous_ratio_adjusted.txt"
    return contract, FirstRateFuturesParser().parse_file(path, contract.id, bar_type)


def _eurusd():
    pair = build_fx_pair(get_pair_spec("EURUSD"))
    bar_type = BarType.from_str(f"{pair.id}-1-DAY-MID-EXTERNAL")
    path = FIXTURES / "firstrate_fx" / "strategies" / "EURUSD_2023-07_2024-03_1day.txt"
    return pair, list(
        chain.from_iterable(c.bars for c in FirstRateFxParser().iter_chunks(path, bar_type))
    )


def _btc():
    pair = build_crypto_pair(get_coin_spec("BTC"))
    bar_type = BarType.from_str(f"{pair.id}-1-DAY-LAST-EXTERNAL")
    path = FIXTURES / "donchian_breakout" / "BTC_2020-09_2021-07_1day.txt"
    chunks = FirstRateCryptoParser().iter_chunks(path, bar_type)
    return pair, list(chain.from_iterable(c.bars for c in chunks))


async def _run(instrument, bars: list[Bar], symbol: str, **config) -> Run:
    pytest.importorskip(MODULE, reason="private strategies submodule not checked out")
    from src.core.backtest_orchestrator import BacktestOrchestrator

    spec = str(bars[0].bar_type.spec)  # "1-DAY-LAST"
    request = BacktestRequest(
        strategy_type="donchian_breakout",
        strategy_path=f"{MODULE}:DonchianBreakout",
        config_path=f"{MODULE}:DonchianBreakoutConfig",
        strategy_config={"portfolio_value": BALANCE, **config},
        symbol=symbol,
        instrument_id=str(instrument.id),
        start_date=pd.Timestamp(bars[0].ts_event, tz="UTC").to_pydatetime(),
        end_date=pd.Timestamp(bars[-1].ts_event, tz="UTC").to_pydatetime(),
        bar_type=spec,
        persist=False,
        starting_balance=BALANCE,
    )
    assert request.fill_model == "default"  # design D3: fills on the signal bar
    orchestrator = BacktestOrchestrator()
    try:
        result, _ = await orchestrator.execute(request, bars, instrument)
        cache = orchestrator.engine.cache
        (strategy,) = orchestrator.engine.trader.strategies()
        notes = getattr(strategy, "_crypto", None)
        return Run(
            instrument,
            bars,
            list(cache.orders()),
            list(cache.positions()),
            result.total_trades,
            notes.shorts_skipped if notes else 0,
        )
    finally:
        orchestrator.dispose()


def _assert_market_orders_filled_on_the_signal_bar(run: Run) -> None:
    """Every order is a MARKET order (no price to snap), filled whole, on the bar it was sent."""
    assert run.orders, "the excerpt should produce at least one order"
    assert {o.order_type for o in run.orders} == {OrderType.MARKET}
    assert {o.status for o in run.orders} == {OrderStatus.FILLED}
    bar_ts = {b.ts_event for b in run.bars}
    for order in run.orders:
        events = order.events
        assert not [e for e in events if isinstance(e, OrderDenied | OrderRejected)]
        assert order.ts_init in bar_ts  # submitted from on_bar
        assert order.ts_last == order.ts_init  # filled on that same bar, not the next


def _closes(run: Run) -> dict[int, Decimal]:
    return {b.ts_event: b.close.as_decimal() for b in run.bars}


def _entries(run: Run) -> list:
    opening = {p.opening_order_id for p in run.positions}
    return [o for o in run.orders if o.client_order_id in opening]


async def test_aapl_long_only_whole_shares_at_the_close() -> None:
    instrument, bars = _aapl()
    run = await _run(instrument, bars, "AAPL")

    _assert_market_orders_filled_on_the_signal_bar(run)
    closes = _closes(run)
    for order in run.orders:
        assert order.avg_px == pytest.approx(float(closes[order.ts_init]))
    entries = _entries(run)
    assert entries and {o.side for o in entries} == {OrderSide.BUY}
    for order in entries:
        qty = order.quantity.as_decimal()
        assert qty == int(qty) and qty >= 1
        assert qty * closes[order.ts_init] <= BALANCE  # max_position_pct 100
    assert run.total_trades >= 1


async def test_cl_shorts_whole_contracts_with_shorts_on() -> None:
    contract, bars = _cl()
    run = await _run(contract, bars, "CL", allow_short=True)

    _assert_market_orders_filled_on_the_signal_bar(run)
    closes = _closes(run)
    for order in run.orders:
        assert order.avg_px == pytest.approx(float(closes[order.ts_init]))
    entries = _entries(run)
    assert OrderSide.SELL in {o.side for o in entries}, "2014's crude collapse breaks down"
    multiplier = contract.multiplier.as_decimal()
    for order in entries:
        qty = order.quantity.as_decimal()
        assert qty == int(qty) and qty >= 1
        assert qty * closes[order.ts_init] * multiplier <= BALANCE
    assert run.total_trades >= 1


async def test_eurusd_shorts_whole_base_units_with_shorts_on() -> None:
    pair, bars = _eurusd()
    run = await _run(pair, bars, "EURUSD", allow_short=True)

    _assert_market_orders_filled_on_the_signal_bar(run)
    closes = _closes(run)
    spec = get_pair_spec("EURUSD")
    half_spread = spec.typical_spread_pips * spec.pip_size / 2
    for order in run.orders:
        assert abs(Decimal(str(order.avg_px)) - closes[order.ts_init]) <= half_spread
    entries = _entries(run)
    assert OrderSide.SELL in {o.side for o in entries}, "EURUSD fell from 2023-07 to 2023-10"
    for order in entries:
        qty = order.quantity.as_decimal()
        assert qty == int(qty) and qty >= 1
        assert qty * closes[order.ts_init] <= BALANCE  # USD notional cap (EUR base)
    assert run.total_trades >= 1


async def test_btc_never_shorts_and_buys_fractional_coins() -> None:
    pair, bars = _btc()
    run = await _run(pair, bars, "BTC/USD", allow_short=True)

    _assert_market_orders_filled_on_the_signal_bar(run)
    entries = _entries(run)
    assert entries and {o.side for o in entries} == {OrderSide.BUY}
    assert all(p.entry == OrderSide.BUY for p in run.positions)
    increment = pair.size_increment.as_decimal()
    closes = _closes(run)
    fractional = False
    for order in entries:
        qty = order.quantity.as_decimal()
        assert qty > 0 and qty % increment == 0
        assert qty * closes[order.ts_init] <= BALANCE  # spot is unlevered
        fractional |= qty != int(qty)
    assert fractional, "risk-sized coins should not all be whole"
    # 2021-05's crash breaks the 55-day low while flat: skipped, never sent to be denied.
    assert run.shorts_skipped >= 1


@pytest.mark.parametrize(
    "build,config",
    [
        (_aapl, "donchian_breakout"),
        (_cl, "donchian_futures"),
        (_eurusd, "donchian_fx"),
        (_btc, "donchian_crypto"),
    ],
)
def test_fixture_ids_match_the_shipped_configs(build, config) -> None:
    """The instrument and bar type these runs use are the ones configs/donchian_*.yaml name."""
    instrument, bars = build()
    path = Path(__file__).resolve().parents[3] / "configs" / f"{config}.yaml"
    section = yaml.safe_load(path.read_text())["config"]
    assert instrument.id == InstrumentId.from_str(section["instrument_id"])
    assert str(bars[0].bar_type) == section["bar_type"]
