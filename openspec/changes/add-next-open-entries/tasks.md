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

## 5. Review rounds (Codex, gpt-6.2-sol high; PR bots)
- [x] 5.1 Padded tick precision; sign-aware half ticks; exact `Decimal` opens (component,
      forked).
- [x] 5.2 Timer drain between bars rejects instead of filling at the stale close (forked).
- [x] 5.3 Cancel honoured on the submit path across venues; only cancels requested before
      the bar opened count (forked).
- [x] 5.4 Margin gate refuses price-sensitive `NEXT_OPEN` entries on gap-aware runs only
      (component).
- [x] 5.5 Slippage specified; production `make_fill_model` tested (forked).
- [x] 5.6 Brackets validated against the actual fill (component).
- [x] 5.7 `reject_stop_orders` stays Nautilus' default on gap-aware venues (forked).
- [x] 5.8 Only `NEXT_OPEN` market orders are snapped (component).
- [x] 5.9 Superseded: the zero-latency "opening release" (quotes at the open, fill-callback
      orders processed before the bar) and its margin rule. Dropped in section 6.

## 6. Drop the opening-release window (owner decision)
- [x] 6.1 Remove `NextOpenRelease`, the opening quotes, the zero-latency passes and the
      release-window margin rule; `NextBarExecutionModule` only registers its exchange (for
      cancels) and releases commands as before.
- [x] 6.2 `opts_in`: every new rule (snapping, cancel, timer and late-submit rejection, margin
      refusal) applies to `NEXT_OPEN` orders only; `MOO_EXIT`-only orders take the earlier path
      (forked: legacy alias not snapped, not withdrawn by a same-bar cancel; component: gate).
- [x] 6.3 Forked: a stop from the fill activates on N+2 (a dip on N+1 does not fill it, a gap
      on N+2 does; a stop N+1 closed through is rejected); a `NEXT_OPEN` order from a fill
      callback fills at N+2's open; a market reply on another instrument fills on N+2.
- [x] 6.4 `filled_after_signal` judges by the submit time (component).
- [x] 6.5 Docs and spec: stops and targets placed from `on_order_filled` activate on the
      following bar; no references to the removed window.

## 6b. Review (Codex, gpt-6.2-sol high), after the simplification
- [x] 6.6 A limit target sent on a `NEXT_OPEN` fill's bar gets no liquidity on arrival and is
      matched against the next bar's prices (forked: gap away, and reached on N+2).
- [x] 6.7 A cancel from a time alert between bars is honoured (forked).
- [x] 6.8 `next_open_market_order` refuses auction time in force (component).
- [x] 6.9 Round 2: the deferral applies to limits tagged `NEXT_OPEN` only (untagged limits
      unchanged), is keyed to the instrument's own bar having started (`start_bar`), so
      another venue's or a timer's drain cannot fill it stale, and cancels IOC/FOK targets
      (forked: untagged, IOC, two venues).

## 7. Docs and verification
- [x] 7.1 `docs/agent/nautilus.md`, `docs/agent/architecture.md`, README.
- [x] 7.2 Existing fill-model, venue and Riptide tests pass unchanged; ruff, mypy; targeted
      tests run serially; pre-commit hook without `--no-verify`.
