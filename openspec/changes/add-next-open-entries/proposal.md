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
  - Every price the gap-aware model fills at is snapped to the instrument's
    `price_increment` (`snap_to_tick`): nearest tick, an exact half tick against the order
    (a buy rounds up, a sell down). Prices already on the tick are unchanged.
  - `NextBarExecutionModule` honours a cancel sent before release: a next-open order whose
    cancel is in flight with it is cancelled at its matching engine before the queue is
    processed (`OrderCanceled`), and `GapAwareFillModel` gives a closed order an empty book,
    so the queued submit cannot fill it. The queued cancel is then rejected as "not found"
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
- Docs: `docs/agent/nautilus.md` (Fill and Fee Models), `docs/agent/architecture.md`,
  README "Execution realism".

## Opting in

Two steps, both required: the strategy sends its entries with `next_open_market_order` (or
tags a market order `NEXT_OPEN`), and the run's config sets `backtest.fill_model: gap_aware`.
A strategy that does neither is unaffected.

## Interfaces crossed

- **Order tag contract** between strategies and the backtest venue: `NEXT_OPEN` (new),
  `MOO_EXIT` (unchanged). Pinned by `tests/component/core/test_fill_models.py`.
- **Fill prices on gap-aware venues** are snapped to `price_increment`. Bars whose opens are
  on the tick (every importer in this repo builds them so) fill exactly as before.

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
