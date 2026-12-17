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
    alias (`NEXT_OPEN_TAGS` holds both) and an order tagged only `MOO_EXIT` follows exactly
    the earlier path: **zero behaviour change** for existing strategies. Everything below
    applies to `NEXT_OPEN` orders only (`opts_in`).
  - The fill is snapped to the instrument's `price_increment` at the increment's own
    precision (`snap_against`): nearest tick, an exact half tick against the order (a buy up,
    a sell down, negative prices included). Bar opens are kept exact (`Decimal`).
  - A cancel requested before the order's bar opened is honoured on the submit path: the
    fill model cancels the order at its matching engine (`OrderCanceled`) and gives it an
    empty book, whichever venue's bar drains the queue. The queued cancel is then rejected as
    "not found" (`OrderCancelRejected`) and Nautilus logs one "no fills from book" error; the
    order stays `CANCELED`. A cancel requested after the bar started is too late. (Holding the
    order at the venue is not possible: the matching engine only books priced orders.
    Releasing it from a strategy timer fires a bar late when the signal itself comes from a
    timer, as weekly bars aggregated from daily bars do.)
  - Released with no bar at the clock (a timer drained the queue between bars), or sent after
    its bar opened, it gets an empty book and is rejected, never filled at a stale price; a
    cancel requested in such a drain is honoured.
  - A limit tagged `NEXT_OPEN` (a target placed from the fill) gets no liquidity until its
    instrument's next bar has started (`start_bar`), whichever venue or timer drained the
    queue: it rests and is matched against that bar's own prices, never at the fill bar's
    stale close. An IOC/FOK one is cancelled. Untagged limits are unchanged.
  - `NextBarExecutionModule` registers its exchange with the fill model (for those cancels)
    and otherwise releases commands exactly as before. Gap-aware venues keep Nautilus'
    default `reject_stop_orders`.
- **Stops and targets from the fill activate on the following bar.** A stop or target sent
  from `on_order_filled` is in flight like any other command and reaches the venue with the
  next bar (N+2), so the fill bar's own range is not protected, and a stop that bar closed
  through is rejected on arrival. This is documented, not worked around: an earlier
  iteration of this change released fill-callback orders inside a zero-latency "opening
  release" window, and it was dropped because every variant of it let some order act on, or
  trade against, prices it should not have seen.
- `src/core/next_open.py` (new): the strategy-side helpers.
  - `next_open_market_order(order_factory, instrument_id, side, quantity, ...)`.
  - `bracket_from_fill(instrument, side, fill_price, stop_distance, target_distance)`:
    stop and target snapped to the tick, each toward the fill price, refused unless strictly
    on the correct side of the actual fill.
  - `filled_after_signal(order, fill)`: false when a next-open order filled on the bar it
    was submitted on, i.e. the run is not on a gap-aware venue.
- `src/core/margin_gate.py`: on gap-aware runs (`next_open_deferred`), `NEXT_OPEN` entries
  are refused where margin moves with price (spot FX, spot crypto:
  `MARGIN_NEXT_OPEN_UNCHECKED`), because the fill price is unknown at submit. Futures,
  equities, exits, `MOO_EXIT`-only orders and default-fill-model runs are margined as before.
- Docs: `docs/agent/nautilus.md` (Fill and Fee Models), `docs/agent/architecture.md`,
  README "Execution realism", the strategy-development skill.

## Opting in

Two steps, both required: the strategy sends its entries with `next_open_market_order` (or
tags a market order `NEXT_OPEN`), and the run's config sets `backtest.fill_model: gap_aware`.
A strategy that does neither is unaffected.

## Interfaces crossed

- **Order tag contract** between strategies and the backtest venue: `NEXT_OPEN` (new),
  `MOO_EXIT` (unchanged, no new behaviour). Pinned by `tests/component/core/test_fill_models.py`.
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
