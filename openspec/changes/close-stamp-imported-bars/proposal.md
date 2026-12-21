# Proposal: Close-stamped bars from every importer

## Why

Every bar importer stores a bar at the vendor's label, which is the bar's **open**
(`ts_event == ts_init == open`). Nautilus orders backtest data and sets the engine clock by
`ts_init`, and its own aggregators stamp bars at their close. A bar stored at its open reaches
`on_bar` with its full OHLCV one bar before it could exist:

- clock-driven rules (timers, time alerts, "no entries before 09:45", end-of-day flattening,
  session windows) run one bar early relative to the prices they see;
- mixed timeframes leak: a daily bar stored at 00:00 New York is visible before its session
  trades; a 1-hour bar is visible at the start of its hour next to the 1-minute bars inside it;
- Nautilus' internal `1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL` aggregation folds a bar stamped at
  Monday 00:00 UTC (a crypto daily open) into the week that just closed.

Confirmed on the server catalogs: FirstRate 1-minute ETF bars are labelled 09:30 to 19:59 New
York (09:30 is the first regular-session bar's open), NQ's last bar before the CME halt is
16:59 and the first after it 18:00, and every daily bar sits at 00:00 New York (UTC for crypto).

## What changes

- New `src/services/bar_timestamps.py` (pure pandas, no Nautilus): the close-stamp rules.
  Intraday (`SECOND`/`MINUTE`/`HOUR`) close = open + step in absolute time (DST-safe). Daily
  (`1-DAY`) close = the session close of the bar's trading date, a `DailyClose` per asset
  class:
  - US stocks and ETFs: `D 16:00` New York (FirstRate daily rows are the 09:30-16:00 session;
    checked against SPY 30-minute bars);
  - CME futures: `D 17:00` New York (trade date `D` runs `D-1 18:00` to `D 17:00`);
  - spot FX: `D 17:00` New York (24 wall-clock hours after the `D-1 17:00` session open);
  - crypto (FirstRate and Kraken): `D 23:59:59.999999` UTC, the last microsecond of the UTC
    day, so date-only windows (ending `23:59:59.999999`) and calendar-date reporting keep the
    bar on `D` (Nautilus' IB adapter stamps day bars just before midnight for the same reason).
- Every importer stores `ts_event == ts_init == close`: `FirstRateCsvParser` (stocks, ETFs),
  `FirstRateFuturesParser`, `FirstRateFxParser`, `FirstRateCryptoParser`,
  `KrakenOhlcvtParser` (inherits), Kraken REST `spot_bars`, and `CSVLoader`. OHLCV is
  unchanged.
- **No double shift.** The shift is applied once, by the parser, to a vendor label; nothing
  re-stamps bars already in a catalog. The generic CSV loader gets
  `bar_timestamp: "open" | "close"` (CLI `data import --bar-timestamp`, default `open`) for a
  file already labelled at the close, and `--conflict-mode replace` (new) deletes a whole
  series before writing, the CSV rebuild path. IBKR historical bars are not touched (the Nautilus
  adapter already publishes them at the close via `ts_init`).
- **Rebuild trigger.** The import re-run classifiers (equity/ETF, futures, FX, crypto,
  Kraken) compare the close of the source's last row with the stored end, exactly, for every
  timeframe (the daily comparison used to be by date). A series imported before this change
  stores its last bar's open, never matches, and is re-imported at its close on the next
  `import` run; a close-stamped series is skipped as before.
- **Regime calendar** (`src/core/regimes/sessions.py`): a daily bar stamped at its session
  close (16:00 or 17:00 New York) is keyed to its own date. A 17:00 series is a close or an
  open by its weekdays (Friday closes, Sunday opens); one with neither or both is refused.
- **FX trade date** (`src/services/fx/sessions.py`): the 17:00 cutoff is left-open, so a
  stamp at exactly 17:00 (a bar closing then) belongs to the trade date ending then. FX daily
  bars keep the trade dates they had when stamped at their open.

## Interfaces crossed

- CLI flag: `data import --bar-timestamp open|close` (new, default `open`); `data import
  --conflict-mode replace` (new choice; `overwrite` deletes the new bars' span by bar type).
- Catalog record contents: the meaning of `ts_event`/`ts_init` in every imported bar
  series; the `date_range_*` metadata columns (written from `ts_init`) now hold closes.
- `regime-calendar` session conventions; `fx_trade_date` boundary.
- No DB schema or migration. No guard list or pinned constant (`docs/agent/guard-lists.md`)
  is touched; no `src/core/live_*` module changes.

## Behaviour change

- Backtests on rebuilt catalogs see each bar at its close. Intraday strategies with
  time-of-day rules act one bar later than before (now correctly). A backtest window
  `[start, end]` holds the bars that *close* inside it.
- Daily strategies trading at the next open (`NEXT_OPEN`, PR #113) fill at the same prices;
  their fills are stamped at the next bar's close instead of its open.
- Existing catalogs keep open-stamped bars until rebuilt. Results from before and after the
  rebuild are not comparable for intraday or mixed-timeframe strategies.

## Out of scope

- Rebuilding the server catalogs (an operator step after merge; `import` re-imports them).
- A per-catalog stamp marker: the classifier's exact end comparison is the rebuild trigger,
  and `ts_init` conventions are recorded here and in `docs/agent/data-pipeline.md`.
- The live/paper path, IBKR historical fetches and the legacy DB `NautilusConverter`.
- Private strategies (submodule): their stamp-dependent logic is listed in the PR for review.
