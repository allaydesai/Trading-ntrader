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

## 5. Docs and verification
- [x] 5.1 `docs/agent/nautilus.md`, `docs/agent/architecture.md`, README.
- [ ] 5.2 Existing fill-model, venue and Riptide tests pass unchanged; ruff, mypy; targeted
      tests run serially; pre-commit hook without `--no-verify`.
