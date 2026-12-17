# Tasks

## 1. Fill model: generic tag and tick snapping
- [x] 1.1 Component (failing first): `tests/component/core/test_fill_models.py` — a `NEXT_OPEN`
      market order reprices to the open of the bar it executes on; `MOO_EXIT` still does;
      `snap_to_tick` (on-tick unchanged, nearest tick, half tick against the order); the
      simulated book's level sits on the tick.
- [x] 1.2 Implement `NEXT_OPEN_TAG`, `NEXT_OPEN_TAGS`, `snap_to_tick`, the snapped book level.

## 2. Cancel before release
- [x] 2.1 Integration, forked (failing first): `tests/integration/core/test_next_open_entries.py`
      — an entry cancelled on its signal bar ends `CANCELED` with no fill and no position.
- [x] 2.2 Implement the release-time cancel in `NextBarExecutionModule` and the closed-order
      empty book in `GapAwareFillModel` (component test for the book).

## 3. Strategy helpers
- [x] 3.1 Component (failing first): `tests/component/core/test_next_open.py` —
      `next_open_market_order` tags, `bracket_from_fill` for long and short, with and without
      a target, `filled_after_signal`.
- [x] 3.2 Implement `src/core/next_open.py`.

## 4. End to end
- [x] 4.1 Integration, forked: next-open entry fills at N+1's open after a gap (not N's close),
      with N+1's timestamp; the stop placed from the fill sits at fill - distance on the tick;
      an entry on the last bar never fills; an off-tick open fills on the tick; weekly bars
      aggregated from close-stamped daily bars fill at the next daily open; the default fill
      model fills the same order at N's close and `filled_after_signal` reports it.

## 5. Review round 1 (Codex, gpt-6.2-sol high)
- [x] 5.1 Padded tick precision; sign-aware half ticks (component + forked integration).
- [x] 5.2 Timer drain between bars rejects instead of filling at the stale close (forked).
- [x] 5.3 Cancel honoured on the submit path across venues (forked, two venues).
- [x] 5.4 `NextOpenRelease`: open the book and release with zero latency so a stop from the
      fill protects the fill bar (forked, dip and close-below).
- [x] 5.5 Margin gate refuses price-sensitive next-open entries (component).
- [x] 5.6 Slippage specified; production `make_fill_model` tested (forked).
- [x] 5.7 Brackets validated against the actual fill (component).
- [x] 5.8 Snap only `NEXT_OPEN` fills: a private strategy's `MOO_EXIT` engine tests (off-tick
      test bars) changed fills; `MOO_EXIT`-only and stop fills keep their previous price.

## 6. Review round 2 (Codex, gpt-6.2-sol high)
- [x] 6.0a Queued commands before the opening quote: a cancelled resting limit is not matched
      (forked).
- [x] 6.0b A next-open order sent from a fill callback is rejected, not filled at the open it
      saw (forked).
- [x] 6.0c ~~Gap-aware venues `reject_stop_orders=False`~~, reverted in round 3 (venue-wide
      it filled ordinary stops outside the next bar's range).

## 6b. PR review (Codex bot, CodeRabbit)
- [x] 6.1b Quote every instrument of the venue before replies: a reply on another instrument
      does not trade its previous close (forked, two instruments, one venue).
- [x] 6.2b `reject_stop_orders` back to Nautilus' default: a queued stop already through the
      previous close is rejected, not filled outside N+1's range; a stop already through the
      open is rejected (forked).
- [x] 6.3b The margin gate refuses next-open entries only on gap-aware venues (component).
- [x] 6.4b Only next-open *market* orders are snapped; a `NEXT_OPEN`-tagged stop is not
      (component).

## 6c. Review round (Codex, gpt-6.2-sol high)
- [x] 6.1c Only cancels requested before the open withdraw an order (forked, two entries).
- [x] 6.2c Margin gate refuses price-sensitive market entries sent during their venue's
      opening release (component, `NextOpenRule`).
- [x] 6.3c Quote only waiting instruments, with open-tick liquidity; replies on other
      instruments get none (forked: rejected, not filled at the stale close). Supersedes 6.1b.
- [x] 6.4c Exact `Decimal` opens for the half-tick rule (component, 7379.125 on a 0.250 tick).
- [x] 6.5c Spec: a next-open reply routed to another venue fills at the following bar's open.

## 7. Docs and verification
- [x] 6.1 `docs/agent/nautilus.md`, `docs/agent/architecture.md`, README.
- [x] 6.2 Existing fill-model, venue and Riptide tests pass unchanged; ruff, mypy; targeted
      tests run serially; pre-commit hook without `--no-verify`.
