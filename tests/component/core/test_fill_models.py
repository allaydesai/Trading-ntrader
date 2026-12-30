"""Unit tests for GapAwareFillModel pure decision helpers.

The model corrects two L1 bar-data artifacts of the Nautilus SimulatedExchange:

1. A stop-market order gapped through overnight fills at the bar's open, not at
   its trigger price (the engine default, which overstates stop protection).
2. A market order tagged ``NEXT_OPEN_TAG`` (or its alias ``MOO_EXIT_TAG``) fills at the open
   of the bar it executes on. With next-bar execution (``NextBarExecutionModule``) that is the
   bar after the signal, emulating a market-on-open order (unsupported by the sim with bar
   data).
3. A limit order already marketable at the bar's open fills at that open, not at its limit price.
4. Every repriced fill sits on the instrument's ``price_increment``, not just its precision.

These tests exercise the decision helpers without running the Nautilus engine.
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from types import SimpleNamespace

import pandas as pd
import pytest
from nautilus_trader.backtest.models import FillModel
from nautilus_trader.model.enums import (
    LiquiditySide,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from src.core.fill_models import (
    MOO_EXIT_TAG,
    NEXT_OPEN_TAG,
    NEXT_OPEN_TAGS,
    RUN_END_TAG,
    GapAwareFillModel,
    _due_at_run_end,
    bind_fill_model,
    snap_against,
    snap_to_tick,
)


@pytest.mark.component
class TestStopFillPrice:
    """Stop fills at the trigger intrabar, but at the open on a gap through."""

    def test_sell_stop_gap_below_trigger_fills_at_open(self):
        # Overnight gap: bar opens at 90, far below the 110.39 trigger.
        assert GapAwareFillModel._stop_fill_price(OrderSide.SELL, 110.39, 90.0) == 90.0

    def test_sell_stop_intrabar_fills_at_trigger(self):
        # Bar opens above the trigger; the intrabar decline fills at the trigger.
        assert GapAwareFillModel._stop_fill_price(OrderSide.SELL, 110.39, 116.0) == 110.39

    def test_sell_stop_open_exactly_at_trigger(self):
        assert GapAwareFillModel._stop_fill_price(OrderSide.SELL, 110.39, 110.39) == 110.39

    def test_buy_stop_gap_above_trigger_fills_at_open(self):
        assert GapAwareFillModel._stop_fill_price(OrderSide.BUY, 105.0, 112.0) == 112.0

    def test_buy_stop_intrabar_fills_at_trigger(self):
        assert GapAwareFillModel._stop_fill_price(OrderSide.BUY, 105.0, 100.0) == 105.0


@pytest.mark.component
class TestBarOpenLookup:
    """Current-bar and next-bar open lookups against sorted (ts, open) series."""

    TS = [100, 200, 300]
    OPENS = [10.0, 11.0, 12.0]

    def test_open_at_exact_ts(self):
        assert GapAwareFillModel._open_at(self.TS, self.OPENS, 200) == 11.0

    def test_open_at_unknown_ts_is_none(self):
        assert GapAwareFillModel._open_at(self.TS, self.OPENS, 150) is None

    def test_empty_series(self):
        assert GapAwareFillModel._open_at([], [], 100) is None


@pytest.mark.component
def test_moo_exit_tag_is_stable():
    """Strategies tag exit orders with this constant; it must not drift."""
    assert MOO_EXIT_TAG == "MOO_EXIT"


@pytest.mark.component
def test_next_open_tag_is_stable():
    """Strategies tag next-open entries (and exits) with this constant; it must not drift."""
    assert NEXT_OPEN_TAG == "NEXT_OPEN"
    assert NEXT_OPEN_TAGS == frozenset({NEXT_OPEN_TAG, MOO_EXIT_TAG})


class _Clock:
    def __init__(self, ts: int) -> None:
        self.ts = ts

    def timestamp_ns(self) -> int:
        return self.ts


def _bar(
    ts: int, open_: float, instrument: str = "AAPL.NASDAQ", ts_event: int | None = None
) -> SimpleNamespace:
    """A duck-typed bar; the engine clock reads ``ts_init``, which may differ from ts_event."""
    bar_type = SimpleNamespace(instrument_id=InstrumentId.from_str(instrument))
    return SimpleNamespace(
        bar_type=bar_type,
        ts_init=ts,
        ts_event=ts if ts_event is None else ts_event,
        open=Price.from_str(f"{open_}") if isinstance(open_, str) else _price_like(open_),
    )


def _price_like(value: float) -> SimpleNamespace:
    return SimpleNamespace(as_double=lambda: value, as_decimal=lambda: Decimal(str(value)))


def _market(tags: list[str] | None) -> SimpleNamespace:
    return SimpleNamespace(order_type=OrderType.MARKET, tags=tags, instrument_id="AAPL.NASDAQ")


@pytest.mark.component
class TestMooExitPrice:
    """An MOO exit fills at the open of the bar being processed when it executes.

    Next-bar execution releases the order at the start of the bar after the signal, so the
    clock then reads that bar's timestamp. Repricing to the bar *after* the clock (the old
    behaviour) would fill a bar late; repricing on the signal bar would fill a bar early.
    """

    @staticmethod
    def _model(now: int) -> GapAwareFillModel:
        model = GapAwareFillModel()
        model.register_clock(_Clock(now))
        model.register_bars([_bar(100, 10.0), _bar(200, 11.0), _bar(300, 12.0)])
        return model

    def test_fills_at_the_open_of_the_bar_it_executes_on(self):
        assert self._model(200)._fill_price_for(_market([MOO_EXIT_TAG])) == 11.0

    def test_no_bar_at_the_clock_uses_the_default_fill(self):
        assert self._model(250)._fill_price_for(_market([MOO_EXIT_TAG])) is None

    def test_bars_are_keyed_by_ts_init_the_clock_reads(self):
        # The engine clock is set to each bar's ts_init; a ts_event lookup would miss.
        model = GapAwareFillModel()
        model.register_clock(_Clock(200))
        model.register_bars([_bar(100, 10.0, ts_event=99), _bar(200, 11.0, ts_event=199)])
        assert model._fill_price_for(_market([MOO_EXIT_TAG])) == 11.0

    def test_a_next_open_order_fills_at_the_open_of_the_bar_it_executes_on(self):
        # Entries and exits share the generic tag; side does not matter.
        assert self._model(200)._fill_price_for(_market([NEXT_OPEN_TAG])) == 11.0
        assert self._model(300)._fill_price_for(_market(["X", NEXT_OPEN_TAG])) == 12.0

    def test_a_next_open_order_with_no_bar_at_the_clock_uses_the_default_fill(self):
        assert self._model(250)._fill_price_for(_market([NEXT_OPEN_TAG])) is None

    def test_an_untagged_market_order_uses_the_default_fill(self):
        assert self._model(200)._fill_price_for(_market(None)) is None
        assert self._model(200)._fill_price_for(_market(["OTHER"])) is None


@pytest.mark.component
class TestBindFillModel:
    """In-flight commands are released by any bar in the engine.

    Nautilus processes every venue after each data point, so a bar on one venue releases
    another venue's commands too. Every instrument in a gap-aware run must therefore have
    bars at the same timestamps, or an MOO exit would be released, and filled at a stale
    price, on another instrument's bar.
    """

    @staticmethod
    def _engine() -> SimpleNamespace:
        return SimpleNamespace(kernel=SimpleNamespace(clock=_Clock(0)))

    def test_aligned_series_on_one_venue_are_accepted(self):
        bars = [_bar(ts, 1.0, sym) for ts in (100, 200) for sym in ("AAPL.NASDAQ", "MSFT.NASDAQ")]
        model = GapAwareFillModel()
        bind_fill_model(model, self._engine(), bars)
        assert model._bar_ts["MSFT.NASDAQ"] == [100, 200]

    def test_misaligned_series_on_one_venue_are_rejected(self):
        bars = [_bar(100, 1.0), _bar(200, 1.0), _bar(100, 1.0, "MSFT.NASDAQ")]
        with pytest.raises(ValueError, match="same timestamps"):
            bind_fill_model(GapAwareFillModel(), self._engine(), bars)

    def test_misaligned_series_on_different_venues_are_rejected(self):
        # An ES bar at 150 would release an AAPL exit sent at 100 before AAPL's 200 bar.
        bars = [_bar(100, 1.0), _bar(200, 1.0), _bar(150, 1.0, "ES.CME")]
        with pytest.raises(ValueError, match="same timestamps"):
            bind_fill_model(GapAwareFillModel(), self._engine(), bars)

    def test_aligned_series_on_different_venues_are_accepted(self):
        bars = [_bar(ts, 1.0, sym) for ts in (100, 200) for sym in ("AAPL.NASDAQ", "ES.CME")]
        bind_fill_model(GapAwareFillModel(), self._engine(), bars)

    def test_a_default_model_is_not_checked(self):
        bars = [_bar(100, 1.0), _bar(200, 1.0), _bar(100, 1.0, "MSFT.NASDAQ")]
        bind_fill_model(FillModel(), self._engine(), bars)


def _equity(increment: str):
    """A test equity whose tick is ``increment`` (precision follows the increment)."""
    base = TestInstrumentProvider.equity(symbol="AAPL", venue="NASDAQ")
    tick = Price.from_str(increment)
    return type(base)(
        instrument_id=base.id,
        raw_symbol=base.raw_symbol,
        currency=base.quote_currency,
        price_precision=tick.precision,
        price_increment=tick,
        lot_size=base.lot_size,
        ts_event=0,
        ts_init=0,
    )


@pytest.mark.component
class TestSnapToTick:
    """Fill, stop and target prices sit on ``price_increment``, not just ``price_precision``."""

    TICK = Price.from_str("0.05")

    def test_a_price_on_the_tick_is_unchanged(self):
        assert snap_to_tick(101.05, self.TICK) == Price.from_str("101.05")
        assert snap_to_tick(Decimal("100"), Price.from_str("0.25")) == Price.from_str("100.00")

    def test_rounds_to_the_nearest_tick_by_default(self):
        assert snap_to_tick(101.03, self.TICK) == Price.from_str("101.05")
        assert snap_to_tick(101.02, self.TICK) == Price.from_str("101.00")

    def test_explicit_rounding_modes(self):
        assert snap_to_tick(101.01, self.TICK, ROUND_CEILING) == Price.from_str("101.05")
        assert snap_to_tick(101.04, self.TICK, ROUND_FLOOR) == Price.from_str("101.00")

    def test_keeps_the_increment_precision(self):
        snapped = snap_to_tick(4500.1, Price.from_str("0.25"))
        assert snapped == Price.from_str("4500.00")
        assert snapped.precision == 2

    def test_a_padded_tick_keeps_its_precision(self):
        # Price.as_decimal() drops the padded zero of 0.010; the engine needs precision 3.
        snapped = snap_to_tick(78.523, Price.from_str("0.010"))
        assert snapped == Price.from_str("78.520")
        assert snapped.precision == 3

    def test_float_noise_does_not_move_an_on_tick_price(self):
        # 0.1 + 0.2 is 0.30000000000000004 in binary floating point.
        assert snap_to_tick(0.1 + 0.2, Price.from_str("0.01")) == Price.from_str("0.30")


@pytest.mark.component
class TestSnapAgainstTheOrder:
    """Nearest tick; an exact half tick goes against the order, whatever the price's sign."""

    TICK = Price.from_str("0.01")

    @pytest.mark.parametrize(
        "value, buy, sell",
        [
            (37.635, "37.64", "37.63"),
            (-37.635, "-37.63", "-37.64"),  # a buy still pays more, a sell still gets less
            (37.634, "37.63", "37.63"),
            (-37.636, "-37.64", "-37.64"),
        ],
    )
    def test_rounding(self, value, buy, sell):
        assert snap_against(value, self.TICK, OrderSide.BUY) == Price.from_str(buy)
        assert snap_against(value, self.TICK, OrderSide.SELL) == Price.from_str(sell)


@pytest.mark.component
class TestSimulatedBookOnTheTick:
    """The one-level book the model fills against is snapped to the instrument's tick.

    Nautilus builds the level at ``price_precision`` only, so an open of 101.03 on a 0.05-tick
    instrument would fill off-tick. A half tick rounds against the order.
    """

    def _level(self, side: OrderSide, price: float, increment: str = "0.05") -> Price:
        book = GapAwareFillModel._single_level_book(_equity(increment), side, price, snap=True)
        level_side = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY
        return book.best_ask_price() if level_side == OrderSide.SELL else book.best_bid_price()

    def test_an_off_tick_open_snaps_to_the_nearest_tick(self):
        assert self._level(OrderSide.BUY, 101.03) == Price.from_str("101.05")
        assert self._level(OrderSide.SELL, 101.01) == Price.from_str("101.00")

    def test_a_half_tick_rounds_against_the_order(self):
        assert self._level(OrderSide.BUY, 101.025) == Price.from_str("101.05")
        assert self._level(OrderSide.SELL, 101.025) == Price.from_str("101.00")

    def test_an_on_tick_open_is_unchanged(self):
        assert self._level(OrderSide.BUY, 110.0, "0.01") == Price.from_str("110.00")


#: Daily closes a day apart: an order sent at one close is sent before the next bar's open
#: (``GapAwareFillModel.opened_by``: a US equity daily bar opens 6h30m before its close).
DAY_CLOSE = 86_400_000_000_000


@pytest.mark.component
class TestOnlyNextOpenFillsAreSnapped:
    """Snapping belongs to the new ``NEXT_OPEN`` opt-in; existing consumers keep their fills.

    An order tagged only with the older ``MOO_EXIT`` alias, and a gapped stop, still fill at
    the bar's open at ``price_precision`` (as before), so existing strategies and their
    off-tick test bars see identical fills.
    """

    @staticmethod
    def _price(tags: list[str]) -> Price:
        model = GapAwareFillModel()
        model.register_clock(_Clock(2 * DAY_CLOSE))
        model.register_bars([_bar(DAY_CLOSE, 101.5), _bar(2 * DAY_CLOSE, 101.03)])
        order = SimpleNamespace(  # sent on one daily close, released on the next
            **vars(_market(tags)),
            is_closed=False,
            side=OrderSide.BUY,
            status=None,
            events=[],
            ts_init=DAY_CLOSE,
        )
        book = model.get_orderbook_for_fill_simulation(_equity("0.05"), order, None, None)
        assert book is not None
        return book.best_ask_price()

    def test_a_next_open_fill_is_snapped(self):
        assert self._price([NEXT_OPEN_TAG]) == Price.from_str("101.05")

    def test_a_moo_exit_only_fill_keeps_its_previous_price(self):
        assert self._price([MOO_EXIT_TAG]) == Price.from_str("101.03")

    def test_an_exact_half_tick_open_is_not_moved_by_float_conversion(self):
        # Price("7379.125").as_double() is 7379.124999999999: a buy on a 0.250 tick must
        # still round the exact half tick up, to 7379.250.
        model = GapAwareFillModel()
        model.register_clock(_Clock(2 * DAY_CLOSE))
        model.register_bars([_bar(DAY_CLOSE, "7379.000"), _bar(2 * DAY_CLOSE, "7379.125")])
        order = SimpleNamespace(
            **vars(_market([NEXT_OPEN_TAG])),
            is_closed=False,
            side=OrderSide.BUY,
            status=None,
            events=[],
            ts_init=DAY_CLOSE,
        )
        book = model.get_orderbook_for_fill_simulation(_equity("0.250"), order, None, None)
        assert book is not None
        assert book.best_ask_price() == Price.from_str("7379.250")

    def test_both_tags_snap(self):
        assert self._price([MOO_EXIT_TAG, NEXT_OPEN_TAG]) == Price.from_str("101.05")

    def test_a_next_open_tagged_gapped_stop_keeps_its_previous_price(self):
        # Only next-open *market* orders are snapped; a stop carrying the tag is a stop.
        model = GapAwareFillModel()
        model.register_clock(_Clock(2 * DAY_CLOSE))
        model.register_bars([_bar(DAY_CLOSE, 102.0), _bar(2 * DAY_CLOSE, 101.03)])
        stop = SimpleNamespace(
            order_type=OrderType.STOP_MARKET,
            tags=[NEXT_OPEN_TAG],
            instrument_id="AAPL.NASDAQ",
            trigger_price=Price.from_str("101.50"),
            is_closed=False,
            side=OrderSide.SELL,
            status=None,
            events=[],
            ts_init=DAY_CLOSE,
        )
        book = model.get_orderbook_for_fill_simulation(_equity("0.05"), stop, None, None)
        assert book is not None
        assert book.best_bid_price() == Price.from_str("101.03")


def _withheld(**model_kwargs):
    """A next-open order already closed when it arrives, and the book it is offered."""
    model = GapAwareFillModel(**model_kwargs)
    model.register_clock(_Clock(200))
    model.register_bars([_bar(100, 10.0), _bar(200, 11.0)])
    order = SimpleNamespace(**vars(_market([NEXT_OPEN_TAG])), is_closed=True, side=OrderSide.BUY)
    return model, model.get_orderbook_for_fill_simulation(_equity("0.01"), order, None, None)


@pytest.mark.component
def test_a_withheld_market_order_gets_one_fill_of_nothing():
    """Since nautilus_trader 1.221 a market order whose simulated book yields no fill at all is
    filled from the venue's own book: the stale price the model refuses. A single fill of zero
    is what the engine still rejects as "no market"."""
    _model, book = _withheld()

    fills = book.simulate_fills(None, price_prec=2, size_prec=0, is_aggressive=True)

    assert fills == [(Price.from_str("0.00"), Quantity.from_int(0))]


@pytest.mark.component
def test_a_withheld_order_draws_no_slippage():
    """The engine asks for slippage before it sees the zero quantity. A draw there would move
    every later one of a seeded run."""
    model, _book = _withheld(prob_slippage=1.0, random_seed=1)
    assert model.is_slipped() is False

    untagged = SimpleNamespace(**vars(_market(None)), is_closed=False, side=OrderSide.BUY)
    model.get_orderbook_for_fill_simulation(_equity("0.01"), untagged, None, None)
    assert model.is_slipped() is True


@pytest.mark.component
def test_a_closed_order_gets_an_empty_book():
    """A next-open order cancelled before release is closed when its submit arrives.

    ``NextBarExecutionModule`` cancels it at the matching engine first; the empty book keeps
    the queued submit from filling it.
    """
    model = GapAwareFillModel()
    model.register_clock(_Clock(200))
    model.register_bars([_bar(100, 10.0), _bar(200, 11.0)])
    order = SimpleNamespace(**vars(_market([NEXT_OPEN_TAG])), is_closed=True, side=OrderSide.BUY)
    book = model.get_orderbook_for_fill_simulation(_equity("0.01"), order, None, None)
    assert book is not None
    assert book.best_ask_price() is None and book.best_bid_price() is None


HOUR = 3_600_000_000_000


@pytest.mark.component
class TestBarOpenTime:
    """``opened_by``: a bar stamped at its close opened one step (intraday) or one session
    (daily, by asset class) earlier; a NEXT_OPEN order sent later cannot fill at that open."""

    HOUR = HOUR

    @staticmethod
    def _model_with(spec: str, instrument, ts: int) -> GapAwareFillModel:
        from nautilus_trader.model.data import BarType

        bar_type = BarType.from_str(f"{instrument.id}-{spec}-EXTERNAL")
        model = GapAwareFillModel()
        model.register_bars([SimpleNamespace(**{**vars(_bar(ts, 100.0)), "bar_type": bar_type})])
        return model

    def test_an_intraday_bar_opened_one_step_before_its_close(self):
        equity = _equity("0.01")
        model = self._model_with("30-MINUTE-LAST", equity, 10 * self.HOUR)
        assert model.opened_by(equity, 10 * self.HOUR) == 10 * self.HOUR - self.HOUR // 2

    @pytest.mark.parametrize(
        ("info", "session_ns"),
        [({"asset_class": "CRYPTO"}, 24 * HOUR - 1_000), ({"asset_class": "FX"}, 24 * HOUR)],
        ids=["crypto-utc-day", "fx-24h"],
    )
    def test_a_daily_bar_session_by_asset_class(self, info, session_ns):
        from src.core.fill_models import _daily_rule

        assert _daily_rule(SimpleNamespace(info=info)).session.value == session_ns

    def test_equity_and_futures_daily_sessions(self):
        from nautilus_trader.test_kit.providers import TestInstrumentProvider

        from src.core.fill_models import _daily_rule

        assert _daily_rule(_equity("0.01")).session.value == 6.5 * self.HOUR
        assert (
            _daily_rule(TestInstrumentProvider.es_future(2024, 3)).session.value == 23 * self.HOUR
        )

    def test_an_unknown_instrument_takes_the_longest_session(self):
        from src.core.fill_models import _daily_lead

        assert _daily_lead(SimpleNamespace(info={}), 20 * self.HOUR) == 24 * self.HOUR

    def test_a_daily_equity_bar_opened_at_09_30(self):
        equity = _equity("0.01")
        close = 21 * self.HOUR + 86_400_000_000_000  # 1970-01-02 16:00 New York (EST)
        model = self._model_with("1-DAY-LAST", equity, close)
        assert model.opened_by(equity, close) == close - int(6.5 * self.HOUR)


@pytest.mark.component
class TestDailyOpenFollowsTheStampConvention:
    """The session rule applies only to a bar stamped at its session close (importers); any
    other daily stamp (a generic CSV's end of UTC day, a legacy open stamp) takes a full day,
    so no inferred open can fall after the real one."""

    @staticmethod
    def _opened(ts: int) -> int:
        from nautilus_trader.model.data import BarType

        equity = _equity("0.01")
        bar_type = BarType.from_str(f"{equity.id}-1-DAY-LAST-EXTERNAL")
        model = GapAwareFillModel()
        model.register_bars([SimpleNamespace(**{**vars(_bar(ts, 100.0)), "bar_type": bar_type})])
        return model.opened_by(equity, ts)

    def test_an_importer_stamp_at_16_00_new_york_opened_at_09_30(self):
        close = pd.Timestamp("2024-01-08 16:00", tz="America/New_York").value
        assert self._opened(close) == pd.Timestamp("2024-01-08 09:30", tz="America/New_York").value

    def test_a_csv_stamp_at_the_end_of_the_utc_day_takes_a_full_day(self):
        close = pd.Timestamp("2024-01-08 23:59:59.999999", tz="UTC").value
        opened = self._opened(close)
        assert opened == close - 24 * HOUR
        # never after the real 09:30 New York open (14:30 UTC in winter)
        assert opened <= pd.Timestamp("2024-01-08 14:30", tz="UTC").value


@pytest.mark.component
class TestCoincidentTimeframes:
    """A 16:00 daily close and the 15:59 minute bar share a stamp: the finer bar executes."""

    CLOSE = pd.Timestamp("2024-01-08 16:00", tz="America/New_York").value

    @classmethod
    def _bars(cls):
        from nautilus_trader.model.data import BarType

        equity = _equity("0.01")
        minute = SimpleNamespace(
            **{
                **vars(_bar(cls.CLOSE, 110.0)),
                "bar_type": BarType.from_str(f"{equity.id}-1-MINUTE-LAST-EXTERNAL"),
            }
        )
        daily = SimpleNamespace(
            **{
                **vars(_bar(cls.CLOSE, 100.0)),
                "bar_type": BarType.from_str(f"{equity.id}-1-DAY-LAST-EXTERNAL"),
            }
        )
        return equity, minute, daily

    @pytest.mark.parametrize("daily_last", [True, False], ids=["daily-last", "daily-first"])
    def test_the_minute_bar_keeps_its_open_and_step(self, daily_last):
        equity, minute, daily = self._bars()
        model = GapAwareFillModel()
        model.register_bars([minute, daily] if daily_last else [daily, minute])
        assert model.open_at(equity.id, self.CLOSE) == Decimal("110.0")
        assert model.opened_by(equity, self.CLOSE) == self.CLOSE - 60_000_000_000

    @pytest.mark.parametrize("daily_first", [True, False], ids=["daily-first", "minute-first"])
    def test_a_limit_sent_after_the_open_takes_the_minute_bars_worst_price(self, daily_first):
        equity, minute, daily = self._bars()
        minute.low, daily.low = Price.from_str("109.00"), Price.from_str("99.00")
        model = GapAwareFillModel()
        model.register_clock(_Clock(self.CLOSE))
        model.register_bars([daily, minute])
        order = SimpleNamespace(
            order_type=OrderType.LIMIT, client_order_id="O-1", instrument_id=equity.id,
            side=OrderSide.SELL, price=Price.from_str("98.00"), tags=None, events=[],
            ts_init=self.CLOSE - 30_000_000_000, time_in_force=TimeInForce.GTC,
        )  # fmt: skip
        model.start_bar(daily if daily_first else minute, [order])
        book = model.get_orderbook_for_fill_simulation(equity, order, None, None)
        assert book is not None and book.best_bid_price() == Price.from_str("109.00")

    def test_registering_the_series_separately_keeps_the_finer_one(self):
        equity, minute, daily = self._bars()
        model = GapAwareFillModel()
        model.register_bars([minute])
        model.register_bars([daily])
        assert model.open_at(equity.id, self.CLOSE) == Decimal("110.0")


@pytest.mark.component
class TestIbkrDailyStamp:
    """IBKR daily bars close at ``D 23:59:59.999999999`` UTC: an equity one opened no earlier
    than ``D 00:00`` UTC (its 09:30 New York open is later); other classes keep a full day."""

    @staticmethod
    def _opened(instrument, ts: int) -> int:
        from nautilus_trader.model.data import BarType

        bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
        model = GapAwareFillModel()
        model.register_bars([SimpleNamespace(**{**vars(_bar(ts, 100.0)), "bar_type": bar_type})])
        return model.opened_by(instrument, ts)

    IB_CLOSE = pd.Timestamp("2024-03-11", tz="UTC").value + 86_400_000_000_000 - 1  # Mon

    def test_an_ibkr_equity_daily_bar_opened_by_utc_midnight(self):
        monday = pd.Timestamp("2024-03-11", tz="UTC").value
        assert self._opened(_equity("0.01"), self.IB_CLOSE) == monday
        # still no later than the real 09:30 New York open (13:30 UTC, EDT)
        assert monday <= pd.Timestamp("2024-03-11 13:30", tz="UTC").value

    def test_an_ibkr_futures_daily_bar_keeps_the_full_day(self):
        """A CME trade date opened the evening before: UTC midnight is not a safe bound."""
        from nautilus_trader.test_kit.providers import TestInstrumentProvider

        future = TestInstrumentProvider.es_future(2024, 3)
        assert self._opened(future, self.IB_CLOSE) == self.IB_CLOSE - 24 * HOUR


@pytest.mark.component
class TestAMooExitSentAfterItsBarOpened:
    """A crypto hourly + daily run: the daily bar closes at 23:59:59.999999 UTC, before the
    hourly close at midnight. An ``MOO_EXIT`` sent at 23:00 and released on that daily bar must
    not fill at the daily open (00:00 that day, 23 hours before it was sent)."""

    DAY_OPEN = pd.Timestamp("2024-03-10", tz="UTC").value
    DAILY_CLOSE = DAY_OPEN + 24 * HOUR - 1_000  # 23:59:59.999999

    def _book(self, sent_at: int, tags: list[str]):
        from nautilus_trader.model.data import BarType

        daily = SimpleNamespace(
            **{
                **vars(_bar(self.DAILY_CLOSE, 100.0)),
                "bar_type": BarType.from_str("AAPL.NASDAQ-1-DAY-LAST-EXTERNAL"),
            }
        )
        model = GapAwareFillModel()
        model.register_clock(_Clock(self.DAILY_CLOSE))
        model.register_bars([daily])
        order = SimpleNamespace(
            **vars(_market(tags)), is_closed=False, side=OrderSide.SELL, status=None,
            events=[], ts_init=sent_at,
        )  # fmt: skip
        pair = _crypto_like()
        return model.get_orderbook_for_fill_simulation(pair, order, None, None)

    def test_it_is_not_repriced_to_that_earlier_open(self):
        assert self._book(self.DAY_OPEN + 23 * HOUR, [MOO_EXIT_TAG]) is None  # default fill

    def test_one_sent_before_the_bar_opened_still_fills_at_its_open(self):
        book = self._book(self.DAY_OPEN - HOUR, [MOO_EXIT_TAG])
        assert book is not None and book.best_bid_price() == Price.from_str("100.00")

    def test_a_next_open_entry_sent_then_is_still_refused(self):
        book = self._book(self.DAY_OPEN + 23 * HOUR, [NEXT_OPEN_TAG])
        assert book is not None and book.best_bid_price() is None  # empty book: rejected


def _crypto_like() -> SimpleNamespace:
    """``_equity``'s fields with crypto ``info`` (a duck-typed pair for ``is_crypto``)."""
    instrument = _equity("0.01")
    fields = ("id", "price_increment", "price_precision", "size_precision")
    return SimpleNamespace(
        **{name: getattr(instrument, name) for name in fields}, info={"asset_class": "CRYPTO"}
    )


@pytest.mark.component
class TestLimitMarketableAtTheOpen:
    """The book offered to a limit order: the bar's open when it was marketable there."""

    NOW = 2 * DAY_CLOSE

    def _book(
        self,
        side: OrderSide,
        price: str,
        open_: str = "250.00",
        *,
        now: int = NOW,
        resting: bool = True,
        started: bool = True,
        sent: int = DAY_CLOSE,
        tick: str = "0.01",
    ):
        model = GapAwareFillModel()
        model.register_clock(_Clock(now))
        bar = _bar(self.NOW, open_)
        model.register_bars([bar])
        order = SimpleNamespace(
            order_type=OrderType.LIMIT,
            client_order_id="O-1",
            instrument_id="AAPL.NASDAQ",
            side=side,
            price=Price.from_str(price),
            tags=None,
            events=[],
            ts_init=sent,
            liquidity_side=LiquiditySide.MAKER,
            time_in_force=TimeInForce.GTC,
        )
        if started:
            model.start_bar(bar, [order] if resting else [])
        return model.get_orderbook_for_fill_simulation(_equity(tick), order, None, None)

    @pytest.mark.parametrize(
        "side, price",
        [
            (OrderSide.SELL, "243.50"),
            (OrderSide.SELL, "250.00"),
            (OrderSide.BUY, "256.50"),
            (OrderSide.BUY, "250.00"),
        ],
    )
    def test_marketable_at_the_open_fills_there(self, side, price):
        book = self._book(side, price)
        level = book.best_bid_price() if side == OrderSide.SELL else book.best_ask_price()
        assert level == Price.from_str("250.00")

    @pytest.mark.parametrize("side, price", [(OrderSide.SELL, "250.01"), (OrderSide.BUY, "249.99")])
    def test_passive_at_the_open_keeps_the_default_logic(self, side, price):
        assert self._book(side, price) is None

    def test_one_activated_during_the_bar_keeps_the_default_logic(self):
        assert self._book(OrderSide.SELL, "243.50", resting=False) is None

    def test_no_bar_at_the_clock_keeps_the_default_logic(self):
        assert self._book(OrderSide.SELL, "243.50", now=self.NOW - 1) is None

    def test_one_arriving_with_the_bar_fills_at_its_open(self):
        book = self._book(OrderSide.SELL, "243.50", started=False)
        assert book.best_bid_price() == Price.from_str("250.00")

    def test_one_sent_after_the_bar_opened_waits_instead_of_filling_on_arrival(self):
        # Released on a coarser bar of a mixed-timeframe run, an hour after it was sent: neither
        # that bar's earlier open nor the previous close is its price.
        book = self._book(OrderSide.SELL, "243.50", started=False, sent=self.NOW - HOUR)
        assert book is not None and book.best_bid_price() is None

    @pytest.mark.parametrize(
        "side, price, expected",
        [
            (OrderSide.SELL, "243.50", "250.00"),  # 250.02 snaps to the nearest tick
            (OrderSide.BUY, "256.50", "250.00"),
            (OrderSide.SELL, "250.01", "250.01"),  # ... but never past an off-tick limit
        ],
    )
    def test_an_off_tick_open_is_snapped_never_past_the_limit(self, side, price, expected):
        book = self._book(side, price, "250.02", tick="0.05")
        level = book.best_bid_price() if side == OrderSide.SELL else book.best_ask_price()
        assert level == Price.from_str(expected)


@pytest.mark.component
class TestDueAtRunEnd:
    """Only a live ``RUN_END`` market order is filled at the last bar's close."""

    @staticmethod
    def _due(now: int = 200, **changes) -> bool:
        model = GapAwareFillModel()
        model.register_bars([_bar(100, 10.0), _bar(200, 11.0)])
        order = {**vars(_market([RUN_END_TAG])), "status": OrderStatus.SUBMITTED, **changes}
        return _due_at_run_end(model, SimpleNamespace(**order), now)

    def test_a_submitted_market_order_on_the_last_bar(self):
        assert self._due()

    @pytest.mark.parametrize(
        "changes",
        [
            {"now": 100},
            {"tags": None},
            {"status": OrderStatus.PENDING_CANCEL},
            {"order_type": OrderType.LIMIT},
            {"order_type": OrderType.STOP_MARKET},
        ],
        ids=["earlier-bar", "untagged", "cancel-requested", "limit", "stop"],
    )
    def test_anything_else_is_not(self, changes):
        assert not self._due(**changes)
