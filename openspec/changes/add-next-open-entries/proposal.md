# Proposal: Next-bar-open entries (opt-in)

## Why

A strategy that decides on a bar's close cannot also trade at that close without a small
look-ahead: the close is only known once the bar is over. Strategies that want an honest
backtest enter at the **next** bar's open instead. NTrader's gap-aware venue already releases
commands on the bar after the signal (`NextBarExecutionModule`), but only an exit tagged
`MOO_EXIT` is repriced to that open. An entry needs the same treatment, plus four things the
exit path never had:

- **A generic tag.** `MOO_EXIT` names an exit; an entry tagged with it works by accident.
- **Tick-size snapping.** The fill is built at the instrument's price *precision*, so an open
  that is not on the instrument's `price_increment` (a 0.25-tick future, a 0.05-tick price
  band) fills off-tick.
- **Cancellation.** A market order cancelled on the bar it was sent still fills: the submit
  and the cancel are both in flight, the submit is processed first, and a market order
  matches on arrival. The cancel is then rejected as "not found".
- **Stops and targets from the fill.** A strategy needs the fill price, snapped to the tick,
  to place protective orders, and a way to notice a run that forgot `fill_model: gap_aware`
  (where a next-open entry silently fills at the signal bar's close).

## What changes

- `src/core/fill_models.py`:
  - `NEXT_OPEN_TAG = "NEXT_OPEN"`: a market order carrying it (entry or exit) fills at the
    open of the bar after the signal on a gap-aware venue. `MOO_EXIT_TAG` stays an accepted
    alias with unchanged behaviour (`NEXT_OPEN_TAGS` holds both).
  - A `NEXT_OPEN` fill is snapped to the instrument's `price_increment` (`snap_against`):
    nearest tick, an exact half tick against the order (a buy rounds up, a sell down).
    `MOO_EXIT`-only orders and gapped stops keep their previous precision-only price, so
    existing strategies (whose test bars may open off the tick) fill exactly as before.
  - A cancel sent before release is honoured on the submit path: when a next-open order's
    submit arrives while its cancel is pending, `GapAwareFillModel` cancels it at its
    matching engine (`OrderCanceled`) and gives it an empty book, so it cannot fill whichever
    venue's bar drains the queue. The queued cancel is then rejected as "not found"
    (`OrderCancelRejected`) and Nautilus logs one "no fills from book" error; the order stays
    `CANCELED`. Holding the order at the venue instead is not possible: the matching engine
    only books priced orders. Releasing it from a strategy timer instead fires a bar late
    when the signal itself comes from a timer (weekly bars aggregated from daily bars).
- `src/core/next_open.py` (new): the strategy-side helpers.
  - `next_open_market_order(order_factory, instrument_id, side, quantity, ...)`.
  - `bracket_from_fill(instrument, side, fill_price, stop_distance, target_distance)`:
    stop and target snapped to the tick, each toward the fill price.
  - `filled_after_signal(order, fill)`: false when a next-open order filled on its signal
    bar, i.e. the run is not on a gap-aware venue.
- `NextOpenRelease` (in `fill_models.py`, one per run, called by every venue's module):
  before a bar is matched, each instrument with a next-open order in flight gets a quote at
  the bar's open (matching engine only), and the venue's queue is processed with zero
  latency, so a stop sent from `on_order_filled` rests before the bar's high, low and close.
- A next-open order released with no bar at the clock (a timer drained the queue between
  bars) gets an empty book and is rejected, never filled at the previous close.
- Prices are snapped at the increment's own precision (a padded `0.010` tick keeps 3 dp);
  the fill's half tick rounds against the order for negative prices too.
- Before replies are released, each instrument with a next-open order is quoted at its open
  with the liquidity of the bar's open tick; a reply on any other instrument of the venue
  gets no liquidity (a market reply is rejected), so no reply trades a previous close. Only
  cancels requested before the open withdraw a next-open order. Bar opens are kept exact
  (`Decimal`) for the half-tick rule. A stop already
  through the market on arrival is still rejected, as Nautilus does by default (gap-aware
  venues keep `reject_stop_orders` unchanged).
- `src/core/margin_gate.py` (`NextOpenRule`): on gap-aware venues next-open entries are
  refused where margin moves with price (spot FX, spot crypto: `MARGIN_NEXT_OPEN_UNCHECKED`),
  because the fill price is unknown at submit. Futures and equities are unaffected, and on the
  default fill model a next-open order fills at once and is margined as usual. A
  price-sensitive market entry sent during its venue's opening release is refused too.
- Docs: `docs/agent/nautilus.md` (Fill and Fee Models), `docs/agent/architecture.md`,
  README "Execution realism".

## Opting in

Two steps, both required: the strategy sends its entries with `next_open_market_order` (or
tags a market order `NEXT_OPEN`), and the run's config sets `backtest.fill_model: gap_aware`.
A strategy that does neither is unaffected.

## Interfaces crossed

- **Order tag contract** between strategies and the backtest venue: `NEXT_OPEN` (new),
  `MOO_EXIT` (unchanged). Pinned by `tests/component/core/test_fill_models.py`.
- **Margin gate reason** `FX_`/`CRYPTO_MARGIN_NEXT_OPEN_UNCHECKED` (new denial).
- **Fill prices** of `NEXT_OPEN` orders are snapped to `price_increment`; `MOO_EXIT`-only and
  stop fills are unchanged.

No YAML key, CLI flag, HTTP route, MCP tool contract, DB column or migration changes. The
default fill model is untouched, so every run without `fill_model: gap_aware` is
byte-identical. Not a live-path change: no `src/core/live_*` or `live*` CLI module is touched,
so no guard list in `docs/agent/guard-lists.md` is affected. `FROZEN_VIEWS` files are
untouched.

## Out of scope

- Live/paper trading. A `NEXT_OPEN` tag means nothing to IBKR; a live next-open entry needs a
  market-on-open time in force and is a separate change.
- A CLI flag or MCP field for `fill_model` (still YAML only, as before).
- A daily-to-weekly resampler. Nautilus' internal aggregation
  (`<id>-1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL`) works with next-open entries, but only on daily
  bars stamped at their close; this repo's importers stamp daily bars at the session open,
  and with those the aggregator puts the following Monday into the closing week.
- Rewriting existing strategies to use the helpers.
