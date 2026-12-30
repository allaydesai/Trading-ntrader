# Tasks

Each build phase is one PR against `main`. Every task starts with the failing test that proves
it and names its tier. Test runs follow the box's limits:

- `pgrep -af pytest` first
- serial or `-n 2`, never `-n auto`
- no pytest while the dashboard runs
- `GLIBC_TUNABLES=glibc.rtld.execstack=2` exported
- integration tier `--forked`

Allay answered `design.md` section 13 on 2026-11-26 (Q1 reference map, Q6 baselines and the
rest; Q7 ORB runs and Q8 wave thresholds stay open until phase 4 and the phase 1 chart), so
phase 1 may start. This change touches no live/paper
module, so no live-verification task applies.

## 0. Step 0: investigation and proposal (this PR)

- [x] 0.1 Investigate stored equity, trades, the existing regime tools, SPY coverage, baseline
      runs and calendar storage (`design.md` section 0).
- [x] 0.2 Write `proposal.md`, `design.md`, `tasks.md` and the spec deltas. Keep Allay's spec
      verbatim in `source-spec.md`.

## 1. Phase 1: calendar (ground truth + long-average detector, SPY)

Acceptance: `build_regime_calendar` stores ground-truth version 1 and detector version 1
(`sma200`) for SPY. A rebuild reproduces every stored label exactly. Detector rows cannot be
updated or deleted. The wave-leg chart looks right to Allay.

- [x] 1.1 Data check (no code): find out whether `firstrate-etf` SPY daily bars are split- and
      dividend-adjusted (compare against `catalog_dividends` ex-dates and a known split-free
      price). Record the answer in `design.md` section 0(d). The drift benchmark depends on it.
- [x] 1.2 Unit (failing first): `tests/unit/core/regimes/test_ground_truth.py`:
  - ATR20 is a simple mean.
  - A synthetic zigzag gives the expected peaks and troughs at k = 3, 6 and 12, using the ATR
    at the extreme's date.
  - Leg days are (trough, peak] and (peak, trough].
  - Days before the first and after the last turning point are `null`.
  - Ranging uses the centred 21-session efficiency ratio < `ranging_threshold` (0.3 in v1,
    0.2 from v2, task 2.0), `null` within 10 sessions of either end.
  - Volatility is centred 21-session volatility against a frozen median.
  - Finality: appending bars never changes a label that is already set.
- [x] 1.3 Implement `src/core/regimes/ground_truth.py` (pure).
- [x] 1.4 Unit (failing first): `tests/unit/core/regimes/test_detectors.py`:
  - `sma200` is `up` when close > SMA200 up to *t*.
  - The first 272 sessions are `null`.
  - **No lookahead**: perturbing every bar after *t* leaves labels ≤ *t* unchanged.
- [x] 1.5 Implement `src/core/regimes/detectors.py` (`sma200` only).
- [x] 1.6 Unit (failing first): `tests/unit/core/regimes/test_definition.py`: the default
      definition's canonical JSON and sha256 hash are pinned. Any changed parameter changes
      the hash. Unknown keys are refused. The definition holds no data-derived value: the
      frozen volatility median lives in `frozen_stats`, so building on more bars leaves the
      hash unchanged. The per-session `bar_hash` is stable for the same OHLC and changes when
      any one of its prices changes.
- [x] 1.7 Implement `src/core/regimes/definition.py` (pydantic definitions, label payload models,
      hashing).
- [x] 1.8 Integration (failing first, Postgres): `tests/integration/db/test_regime_repository.py`:
  - Insert a version and its labels; read by date range.
  - Uniqueness on (`reference`, `catalog`, `label_set`, `definition_hash`, `input_revision`)
    holds. The same definition at `input_revision` 2 is accepted only with a
    `revision_reason`.
  - The trigger rejects `UPDATE` and `DELETE` of a detector row.
  - On a ground-truth row the trigger allows `null` → value (with `set_in_build` set to the
    current build), and rejects value → other value, any change to `set_in_build` entries or
    `bar_hash`, and `DELETE`.
  - Deleting a version is rejected.
  - `regime_versions_immutable` rejects changes to `definition`, `definition_hash`,
    `input_revision`, `revision_reason`, `frozen_stats`, `reference`, `catalog`,
    `label_set`, `version` and `data_start`. It allows `data_end` to move forward and
    `build_no` to increment.
  - Version numbering and the "latest" lookup are scoped to (`reference`, `catalog`,
    `label_set`).
  - Reading as of build *n* hides values set later and rows inserted later
    (`inserted_in_build` > *n*, including all-null ground-truth rows), and returns build
    *n*'s `data_end` from the append-only `regime_calendar_builds`.
- [x] 1.9 Migration (off `3f56b46c78eb`): `regime_calendar_versions`, `regime_labels`,
      `regime_calendar_builds`, and the `regime_labels_append_only`,
      `regime_versions_immutable` and append-only builds triggers. Add
      `src/db/models/regime.py` and `src/db/repositories/regime_repository_sync.py` (insert
      and append only, no update or delete method). Allay approved the sync-only exception on
      2026-11-26 (`design.md` Q13), so no async repository is added. Update the single-head
      note in `CLAUDE.md` and
      `docs/agent/persistence.md` (the new tables, plus the exception if approved).
- [x] 1.10 Unit (failing first): `tests/unit/governance/test_regime_ground_truth_boundary.py`
      scans the AST of `src/**`, plus `src/core/strategies/custom/**` when it is present,
      resolving relative imports. Only the **named** permitted files (`design.md` section 9; no
      globs) may import `src.core.regimes.ground_truth` or call the repository's ground-truth
      reader. `src/core/regimes/filter_test.py` and `src/mcp_server/analysis/regime_filter.py`
      are explicitly forbidden. The test starts red against planted fixture modules, one
      absolute import and one relative.
- [x] 1.11 Integration (failing first; Postgres, so moved from the component tier in review):
      `tests/integration/mcp_server/test_regime_calendar_tools.py`:
  - `build_regime_calendar` on a fixture catalog creates both versions.
  - Running it again with the same definition is a no-op.
  - New bars append rows.
  - A changed past bar is refused with `reference_bars_changed`, and a new-revision request
    with that reason then creates `input_revision` 2 of the same definition.
  - A mid-year extension appends rows and changes no stored `bar_hash`.
  - A historical session missing from, or newly inserted into, the stored range is refused
    with `reference_bars_changed`.
  - A changed definition creates version 2 and leaves version 1 untouched.
  - `get_regime_labels` returns dated labels for a range.
  - `label_set="ground_truth"` output carries `hindsight: true` and
    `"hindsight, not tradeable"`.
  - Refusals carry `fix`.
- [x] 1.12 Implement `src/mcp_server/analysis/regime_calendar.py` and
      `src/mcp_server/tools/regimes.py` (`build_regime_calendar`, `get_regime_labels`).
      Register them in `server.py`. Add both names to `REGISTERED_TOOLS` and to `PINNED_TOOLS`
      (`tests/component/mcp_server/test_protocol_safety.py`) in the same commit. Add one
      sentence to `INSTRUCTIONS`.
- [x] 1.13 Integration (failing first): `tests/integration/mcp_server/test_regime_calendar.py`:
      build SPY from the real `firstrate-etf` catalog, rebuild into a scratch schema, and check
      that every label is equal (**exit check: rebuild reproduces**).
- [x] 1.14 Exit check: render SPY 2000-2026 with the legs shaded per scale (an HTML file
      attached to the PR), plus the leg count per scale and the median leg length. Allay
      confirms the 3 / 6 / 12 × ATR thresholds (`design.md` Q8) **before** phase 2 profiles
      any strategy.
      _Q8 decided in the #92 decisions comment (https://github.com/allaydesai/Trading-ntrader/pull/92#issuecomment-7266626938)._
      _Done 2026-11-26 except Allay's confirmation:_ leg charts as PNGs outside the repo
      (`~/.ntrader/regime/charts/spy_legs_{minor,intermediate,major}.png` on the research server),
      summarised in the PR. Legs (up / down, median sessions): minor 119 / 120, 21.0;
      intermediate 38 / 38, 65.5; major 8 / 9, 289.0. Waiting on Q8.
- [x] 1.15 Docs: `docs/agent/regime-attribution.md` (calendar, versions, rules), indexed in
      `docs/agent/architecture.md`. Update the README's MCP tool list.

## 1b. Futures calendars (ES, NQ), right after the SPY phase-1 build

Decided 2026-11-26 (`design.md` section 13, Q3): ES and NQ get their own calendars, built with
the phase-1 rules on the back-adjusted continuous futures daily series in `firstrate-futures`.
No new code path is expected beyond what phase 1 builds; each is a `build_regime_calendar` call
with `benchmark_symbol` and `catalog` set.

- [x] 1b.1 Data check (no code): find out which session close the `firstrate-futures` ES and NQ
      daily bar uses (the RTH close at 16:00 New York, or the Globex settle / 17:00 session
      end), from the bar timestamps and a comparison against the hourly bars of the same day.
      Record it in `design.md` section 0(d), with the back-adjustment method of the continuous
      series and the session-date mapping (section 2).
      _Done 2026-11-27:_ the close is the CME settlement; the series is FirstRate's ratio
      back-adjusted continuous contract. The bars turned out to be stamped 00:00 New York of
      the session date (the `D-1 17:00` stamp assumed here is the FX importer's), so phase 1
      already keyed them right. `src/core/regimes/sessions.py` now maps both conventions
      explicitly (17:00 New York → next day's session) and refuses any other stamp.
- [x] 1b.2 Confirm the series is back-adjusted (no roll gaps in the closes) and that it has the
      272 sessions the detector warm-up needs; record the data range.
      _Done:_ no roll gaps, all closes positive; 2008-01-02 → 2026-05-01, 4,623 sessions,
      detector labels from 2009-01-29.
- [x] 1b.3 Build ES ground truth v1 and detector v1 with `build_regime_calendar(benchmark_symbol=
      "ES", catalog="firstrate-futures")`, then NQ. Check that a rebuild reproduces both.
      _Done 2026-11-27:_ both v1 of the default definitions (the SPY v2 ones); a second build
      is `up_to_date`, and `tests/integration/mcp_server/test_regime_calendar.py` rebuilds
      each into a second schema row for row and leaves a SPY calendar in the same schema
      unchanged.
- [x] 1b.4 Leg chart and leg counts per scale for ES and NQ, as in 1.14. Allay confirms the
      thresholds read sensibly on futures.
      _Q8 decided in the #92 decisions comment (https://github.com/allaydesai/Trading-ntrader/pull/92#issuecomment-7266626938)._
      _Done 2026-11-27 except Allay's confirmation:_ charts at
      `~/.ntrader/regime/charts/{es,nq}_legs_{minor,intermediate,major}.png` on the research server.
      Legs (up / down, median sessions): ES minor 68 / 69, 25.0; intermediate 25 / 26, 63.0;
      major 6 / 7, 208.0. NQ minor 62 / 62, 24.0; intermediate 25 / 25, 70.0; major 6 / 7,
      277.0. Ranging (ER < 0.2) ES 46.3%, NQ 46.5%; frozen volatility median ES 0.1352, NQ
      0.1693. Minor legs are fewer than SPY's over the same 2008-2026 window (87 / 88)
      because the Globex bar's range widens ATR20 (`docs/agent/regime-attribution.md`).

## 2. Phase 2: regime profile, daily view (the stop-or-continue point)

Decided 2026-11-27 before any profile (`design.md` Q7, Q8, Q14): wave scales stay 3 / 6 / 12 ×
ATR20; ranging becomes ER < 0.2 as SPY ground-truth version 2; ORB is dropped from phase 2.

- [x] 2.0 Ranging threshold: sensitivity of the SPY ranging share at ER 0.15 / 0.20 / 0.25 /
      0.30 (`design.md` Q14). Default `ranging_threshold` 0.3 → 0.2 (new pinned hash in
      `tests/unit/core/regimes/test_definition.py`, the v1 hash pinned beside it). Build SPY
      ground truth v2; v1 rows untouched. Determinism:
      `tests/integration/mcp_server/test_regime_calendar.py` builds v2 after v1 in one schema
      and alone in another and compares a sha256 over every row.

Acceptance: `run_regime_attribution` profiles one run under ground truth and under `sma200`.
Bucket P&L sums to the run's total. Reports are stored, stamped and exportable. Both baselines
are profiled and the stop-rule reading is recorded.

- [x] 2.1 Prerequisite runs (no code; `design.md` section 0(e), Q6), made from a clean tree:
  - a trend baseline: core `sma_crossover`, SPY, `1-DAY-LAST`, `firstrate-etf`,
    2015-01-02 → 2025-12-31
  - Bollinger Reversal: keep the existing run `c4c9c098` (decided 2026-11-26). Riptide is
    not a baseline.

      Both must have `metrics_basis = mark_to_market`. Record the run ids here.
      _Done 2026-11-27:_ trend run **`8a12e455-0641-40e4-b11c-7df30a3aa59d`**, made through the
      CLI (`backtest run --symbol SPY --strategy sma_crossover --catalog firstrate-etf
      --timeframe 1-day --start 2015-01-01 --end 2025-12-31`) from a clean tree at `01ecacf`,
      defaults throughout: SMA 10 / 20, `portfolio_value` 10,000,000 (CLI default balance, the
      same as `c4c9c098`), `position_size_pct` 10, `1-DAY-LAST`, fill seed 42,
      `mark_to_market`. The window starts 2015-01-01, as `c4c9c098` does, so both share 2,766
      daily points. 63 closed trades + 1 open; total return -7.52%. **Every trade is short**:
      the core strategy takes the side of its first cross (bearish, 2015-03-11) and keeps it
      (its docstring points at `sma_crossover_long_only` for a long baseline).
      Mean reversion: `c4c9c098-1062-47cc-a1f5-6d969264a31e` (117 closed + 1 open, both sides),
      read only.
- [x] 2.2 Before any new code, run the existing `get_regime_breakdown` and
      `get_sleeve_correlation` on both baselines (spec: "they give a rough answer today") and
      keep the output for comparison.
      _Done 2026-11-27_ (benchmark SPY; trend lagged, terciles cut over the run's days).
      Compounded return by trend label, above / below SMA200 (2,226 / 539 days): SMA crossover
      -3.6% / -4.0%; Bollinger -4.5% / -2.0%. By volatility tercile low / mid / high: SMA
      +0.4% / -3.8% / -4.2%; Bollinger +0.03% / -5.4% / -1.2%. Full-period correlation of the
      two baselines' daily returns: -0.30.
- [x] 2.3 Unit (failing first): `tests/unit/core/regimes/test_attribution.py`:
  - Daily P&L is the change in equity, with the first day measured from initial capital.
  - **Reconciliation**: Σ bucket P&L (with `unlabelled`) = last equity − initial, and bucket
    days sum to labelled days.
  - Ground truth uses lag 0 by exact date. Detectors use lag *k* by reference session, with
    as-of fill for non-session days.
  - **Lag matters**: on a fixture with a known `up` → `down` flip inside the run, lag 0
    puts the flip day in `down` and lag 1 puts it in `up`, so the tables differ.
  - The detector as-of lookup is bounded by the version's `data_end`: run days after it are
    `unlabelled`, while weekends inside the range carry the earlier label.
  - Exposure follows `design.md` section 5.5: carried in from the previous close. A
    position opened at *d*'s own bar does not count; an intraday round trip inside *d* does.
  - Benchmark return covers the bucket's days.
  - Insufficient flag below 60 days or 20 trades.
  - Crossing chooses the widest-gap scale and records it.
- [x] 2.4 Unit (failing first): `tests/unit/core/regimes/test_bootstrap.py`: a stationary
      bootstrap (geometric block lengths with mean 10 days, start days uniform over the whole
      run timeline, circular wrap; decided 2026-11-26) drawn before the bucket mask is applied.
      On a fixture with two bucket spells years apart, no block joins days of the two spells
      except through the end-to-start wrap. Every day has the same expected inclusion count, so
      the first and last days are not underweighted (seeded Monte Carlo). The same seed gives
      the same interval. On i.i.d. data it covers the true mean near 90% (seeded Monte Carlo).
      The three-way family outcome is
      tested: `strong_dependence`, `no_dependence`, and `insufficient_evidence` when fewer
      than two buckets are sufficient (`design.md` section 5.4).
- [x] 2.5 Implement `src/core/regimes/attribution.py` (daily view) and the stationary
      bootstrap in `src/core/regimes/bootstrap.py`. Take `sharpe` and the seeded interval
      helpers from `src/core/robustness/bootstrap.py` rather than reimplementing them.
- [x] 2.6 Integration (failing first, Postgres): the `regime_reports` repository, append-only
      (the trigger rejects `UPDATE` and `DELETE`), with a non-empty `calendar_version_ids`
      (version and `build_no`) and `labels_hash`, and unknown ids refused.
- [x] 2.7 Migration: `regime_reports` (`design.md` section 8). Update persistence docs and the
      single-head note.
- [x] 2.8 Integration (failing first; Postgres, so moved from the component tier as 1.11 was):
      `tests/integration/mcp_server/test_regime_attribution_tool.py`:
  - A realised-basis run is refused with `curve_missing`.
  - `lag_days` defaults to unset: ground truth without it runs at lag 0, and ground truth
    with any explicit `lag_days` (0 included) is refused with `lag_not_allowed`. Detectors
    without it run at lag 1.
  - The payload records versions with their `build_no`, `labels_hash`, params and
    `overrides`.
  - **Snapshot**: a profile stored at build *n*, rerun as of build *n* after a later build
    filled ground-truth values, reads identical label rows (hash match) and gives identical
    buckets. A detector profile at build *n* whose Saturday was past `data_end` stays
    unlabelled on a rerun after a later build extended the data.
  - Ground truth gets `hindsight: true` and the stamp; detectors get `hindsight: false`.
  - A stored report is written.
  - `export_results(slug, regime_report=...)` writes `<slug>.regime.json` and
    `<slug>.regime.md` only inside `NTRADER_MCP_EXPORT_FOLDERS`, and both carry the stamp
    when ground truth was used.
- [x] 2.9 Implement `src/mcp_server/analysis/regime_reports.py` and the `run_regime_attribution`
      tool. Add the `regime_report` option to `export_results`. Pin the new tool in
      `REGISTERED_TOOLS` and `PINNED_TOOLS`.
- [x] 2.10 Component (failing first): the `definitions` text of `get_regime_breakdown` and
      `get_sleeve_correlation` states that the tercile cut is hindsight. Their cells are
      unchanged (the existing e2e tests stay green). Then make the text change.
- [x] 2.11 Integration (failing first): `tests/integration/mcp_server/test_regime_attribution.py`
      profiles a stored SPY run: reconciliation to the cent, lag 0 ≠ lag 1, and the report
      round-trips.
- [x] 2.12 **Exit check**: profile both baselines under ground truth (every scale, ranging,
      volatility, and the widest-gap scale × volatility) and under `sma200`. Bucket P&L sums to
      each run's total. File both profiles in the vault with `export_results`.
      _Done 2026-11-27_ against SPY ground truth v2 (build 1) and detector v1 (build 1), seed 0,
      1,000 resamples, all defaults. Every family reconciles to the cent (SMA -743,523.72,
      Bollinger -645,621.22 = last equity point − 10,000,000). Stored reports (code at
      `874efd3`): SMA ground truth `1edb7f51`, SMA `sma200` `5b424794`, Bollinger ground truth
      `2f08d4b4`, Bollinger `sma200` `5a114af5`, both runs together (correlation) `58001bc2`
      and `780710ba`. Twelve earlier rows from the same day stay in the append-only table,
      superseded by the review fixes (paired differences, chunked draws); their outcomes are
      the same. No vault is configured on the research server, so the files were exported to
      `~/.ntrader/regime/vault/Lab/results/` there (`<slug>.regime.{json,md}`); Allay's vault
      copy is one `export_results(regime_report=...)` call on the Mac.
      Added beside the spec's per-bucket intervals, on Allay's phase 2 brief: a paired 90%
      interval on each regime-conditional difference (same resamples), and descriptive trade
      view, alignment and correlation tables (no verdict reads them before phase 4).

## 2b. Phase 2 follow-ups before the go/stop (approved by Allay 2026-11-27)

Three follow-ups to the 2.12 reading, done before 2.13 and without starting phase 3 or the
filter test. All reports: ground truth = the reference's default-definition version (SPY v2,
QQQ v1, build 1), detector `sma200` lag 1, seed 0, 1,000 resamples. Every family reconciles to
the cent.

- [x] 2b.1 **Long-only trend baseline.** `sma_crossover_long_only` is registered (strategies
      submodule at `028db77`). Run **`b9ead99e-1c9f-4259-9e2f-0540c67051af`** through the CLI
      (`backtest run --symbol SPY --strategy sma_crossover_long_only --catalog firstrate-etf
      --timeframe 1-day --start 2015-01-01 --end 2025-12-31`), from a clean tree at `b6581df`.
      Defaults: SMA 10 / 20, `portfolio_value` 10,000,000, `position_size_pct` 10,
      `1-DAY-LAST`, fill seed 42, `mark_to_market`. 63 closed trades; +5.98%. Reports: ground
      truth `de90d577`, `sma200` `5072d9b1`. **Circularity:** an SMA-crossover trend follower
      and trend/SMA-based labels are built from the same price path, so part of its regime
      dependence is built in. It also enters mostly in up legs by construction, which is why
      its minor and intermediate down legs fall under 20 trades.
- [x] 2b.2 **Bollinger evidence.** `c4c9c098`'s config (`portfolio_value` 10,000,000, every
      other parameter at its default, `1-DAY-LAST`, fill seed 42) is unchanged at strategies
      `028db77` for equities. Rerun first over `c4c9c098`'s own window: run `a3c05b32` has the
      same `config_hash` and identical trades and equity curve. Then:
  - SPY **`614f5d10-d2d8-4f0b-9261-bef9de950686`**, 2001-01-31 (the first `sma200` label, after
        the 272-session warm-up) → 2025-12-31: 241 closed trades, +16.40%. Reports: ground
        truth `c4003851`, `sma200` `c94b9737`.
  - QQQ **`0fb0d72f-0ecf-4e20-bf40-b9877909f0f1`**, 2001-03-27 (QQQ's first `sma200` label)
        → 2025-12-31: 234 closed trades, −1.08%. Profiled against QQQ's own calendar.
        Reports: ground truth `9b4aac7b`, `sma200` `f0fb40f0`.
  - QQQ calendar: built ground truth v1 and detector v1 of the default definitions (the SPY
        v2 / v1 hashes: ER < 0.2 over 21 centred sessions, 3 / 6 / 12 × ATR20 legs, realised
        volatility against a frozen per-version median, here 0.1778). Append-only; a second
        build is `up_to_date`. Legs (up / down, median sessions): minor 98 / 99, 22;
        intermediate 37 / 38, 76; major 8 / 9, 289. Ranging 47.9%.
  - **High − low volatility, mean daily return (90% interval):** SPY 2015-2025 +2.5 bp
        [+0.6, +4.5] (reproduced); SPY 2001-2025 **+1.4 bp [+0.4, +2.4], holds**, smaller;
        QQQ 2001-2025 **−0.1 bp [−1.2, +1.0], does not hold**.
- [x] 2b.3 **Position-scaled drift** (`design.md` 5.6b): opt-in
      `run_regime_attribution(drift_scaling="position")`. Tests: unit
      `tests/unit/core/regimes/test_attribution.py` (weights, weekend close, only the drift
      columns move, golden digest of the default output pinned from `b6581df`); integration
      `tests/integration/mcp_server/test_regime_attribution_tool.py` (default payload is the
      phase 2 payload, recorded in `params`, not an override, refused for another symbol, the
      vault note). The six stored phase 2 reports rerun byte for byte. Position-scaled reports
      (ground truth / `sma200`, code at `fcab882`): `8a12e455` `68601fa0` / `a2413fcb`;
      `b9ead99e` `16a778b7` / `3e022d17`; `c4c9c098` `647c2904` / `e968b3c2`; `614f5d10`
      `b804f88c` / `06028f0d`; `0fb0d72f` `e3b9795d` / `2d31dda8`. Ten earlier position rows from the same day (`b2e04372` …
      `6958a2e4`, code at `00eed48`) stay in the append-only table with the same numbers; only
      the definitions text (the peak-quantity note added in review) differs. `quantity` is
      the stored trade's peak size; none of the five baselines scales in or out. Reading: for runs that trade the reference, scaled
      drift ≈ the bucket's return (|excess| ≤ 1.1% a year in every bucket, against up to
      ±75% with ±1 drift), so every bucket's P&L is the exposure held there; see Q15.

## 2c. Allay's decisions and the last two evidence runs (Allay, 2026-11-27 7:31 PM ET)

Allay: "Go with all five recommendations": (1) Q16, a scale × volatility result is not
dependence for the stop rule on its own, only an exploratory lead for phase 4; (2) Q15,
phase 4's `drift_not_edge` uses the run's average weight × each bucket's market return;
(3) extend the long-only SMA run to 2001; (4) add IWM to settle the volatility effect;
(5) GO for phases 3-6 after (3) and (4). Phase 3 is not started here.

- [x] 2c.1 Record Q15 and Q16 in `design.md` (section 13; 5.4, 5.6b and the section 8 table)
      and the spec delta. Q15 is a phase 4 rule: documented only.
- [x] 2c.2 Q16 in code, opt-in: `run_regime_attribution(report_version=2)` adds each
      ground-truth run's `stop_rule` verdict over the five single families and flags `cross`
      `exploratory: true`; the vault note marks it. Tests: unit `test_bootstrap.py` (the
      verdict, the cross never counts), `test_attribution.py` (version 1 = the golden phase
      2 digest; version 2 moves no family but the cross flag; detector unchanged; unknown
      version refused); integration `test_regime_attribution_tool.py` (no key by default,
      recorded in `params`, not an override, `invalid_report_version`, the vault note).
      Code `0e2e07f`. A rerun of the stored `de90d577` / `5072d9b1` at that code equals the
      stored payloads byte for byte (rows `7d822649` / `013a4ff9`, kept, append-only).
      Version 2 reports (ground truth, code `520c9d8`, after the review fix that reads the
      profile's own family map and adds `missing_families`): `8a12e455` `66d0e7aa`,
      `b9ead99e` `ffc87d0c`, `e398e7d9` `95535df7`, `c4c9c098` `b1235e95`, `614f5d10`
      `d99287c1`, `0fb0d72f` `739e4ca7`, `2ad76f56` `6b833e08`. Their verdicts match the 2b
      reading. Earlier version 2 rows at `0e2e07f` (`4575f1ac`, `b6139ae8`, `276b63d0`,
      `e8a736bc`, `4f3855ba`, `5d8167ab`, `c4ebb633`) have the same verdicts and stay in the
      append-only table, superseded.
- [x] 2c.3 **Long-only SPY 2001-2025.** Run **`e398e7d9-2470-4e71-a866-8d61ad02e0a1`**
      through the CLI (`backtest run --symbol SPY --strategy sma_crossover_long_only
      --catalog firstrate-etf --timeframe 1-day --start 2001-01-01 --end 2025-12-31`) from a
      clean tree at `59250c6`, strategies `028db77`, the `b9ead99e` config (SMA 10 / 20,
      `position_size_pct` 10, `portfolio_value` 10,000,000, `1-DAY-LAST`, fill seed 42,
      `mark_to_market`): 150 closed trades, 0 open, +9.48% (+0.37% a year). Reports (code
      `0e2e07f`): ground truth side `28fd557f`, position `4b5be7b8`, version 2 `95535df7`;
      `sma200` side `2f95a596`, position `bb47f5d3`. **All five single families
      `strong_dependence`**, with 25-46 trades entered in every down leg, so the 2015-2025
      `insufficient_evidence` at minor and intermediate is resolved (Q12):
      - minor: up +3.3% / down −5.0% a year; up − down +3.3 bp/day [+3.0, +3.6]
      - intermediate: up +2.1% / down −3.1%; +2.1 bp [+1.7, +2.4]
      - major: up +1.1% / down −1.6%; +1.1 bp [+0.7, +1.4]
      - ranging: ranging −0.8% / not ranging +1.5%; −0.9 bp [−1.2, −0.6]
      - volatility: high −1.0% / low +1.6%; **high − low −1.0 bp [−1.3, −0.8]**
      - `cross` (minor × volatility, exploratory): `strong_dependence`; down/low insufficient
        (5 trades)
      - `sma200` (lag 1): `no_dependence` (up +0.4%, down +0.2%; 103 / 47 trades)
      - drift, whole run: ±1 side +3.8% a year against +0.4% earned (bucket excess −30.9% …
        +47.8%); position-scaled +0.4%, mean weight +0.062, excess ≈ 0 (−0.005% … −0.003%).
        Circular, as 2b.1: the trend follower and the labels share the price path.
- [x] 2c.4 **IWM Bollinger baseline.** Waited on the strategies precision fix: strategies
      PR #10 (`fecc728`, tick-driven bracket snapping) and Trading-ntrader PR #90
      (`1bf74b8`, real instrument ticks), merged into this branch at `546d605`; the
      submodule is at main's pin `fecc728`.
  - Fidelity first: `c4c9c098`'s config over its own window, run
        **`a91f9f8a-ddf4-444c-9bf6-0fed9dec425d`**: 117 closed + 1 open, −6.10%, the same
        `config_hash` and trades and equity curve identical to the reference run
        `92c867d2` (post-fix, strategies `67426e5`). (`c4c9c098` itself, at strategies `000532f`, is −6.19%.)
  - IWM **`2ad76f56-1a7c-4a25-988a-8bc640a0261b`**: `c4c9c098`'s config (`portfolio_value`
        10,000,000, other parameters default, `1-DAY-LAST`, fill seed 42), 2001-06-27 (IWM's
        first `sma200` label) → 2025-12-31, the same end as `614f5d10` / `0fb0d72f`, from a
        clean tree at `546d605`: 206 closed trades + 1 open, +15.62% (+0.67% a year), no
        order rejected. Profiled against IWM's own calendar (ground truth v1 / detector v1,
        build 1). Reports: ground truth side `9a535c72`, position `b96ed91e`, version 2
        `6b833e08`; `sma200` side `37aac65e`, position `77a72872`, version 2 `70e4dff3`.
        Every family reconciles.
  - Outcomes: all five single families `no_dependence`; `cross` (intermediate ×
        volatility, exploratory) `no_dependence` (down/low insufficient, 19 trades);
        `sma200` `no_dependence`; version 2 verdict **no_dependence**. Up − down,
        bp/day: minor −0.2 [−1.6, +1.2], intermediate +0.2 [−1.0, +1.4], major −0.2
        [−1.3, +1.0]; ranging − not ranging +0.9 [−0.2, +1.8].
  - **High − low volatility −0.15 bp/day [−1.23, +0.76]: the effect does not hold on
        IWM** (high +0.5% a year, low +0.9%).
  - Drift, whole run: ±1 side +2.8% a year against +0.7% earned (bucket excess −10.8% …
        +8.8%); position-scaled +0.75%, mean weight −0.026, excess −0.4% … +0.6%.
  - **Ignore run `5cbfad52-2985-442e-b6a3-d85836d93a63`**, the broken pre-fix IWM run at
        strategies `028db77` (bracket exits rejected: 2 dp prices on a 3 dp instrument, so
        its one entry never closed). It stays in the append-only DB.
- [x] 2c.5 Vault export (no vault is configured on the research server, as in 2.12): fifteen reports
      written with `export_regime_report` to `~/.ntrader/regime/vault/Lab/results/`
      (`<slug>.regime.{json,md}`): `sma-long-spy-2001-2025-{gt,gt-position,gt-v2,sma200,
      sma200-position}`, `bollinger-iwm-2001-2025-{gt,gt-position,gt-v2,sma200,
      sma200-position}`, and the version 2 reports `sma-short-spy-2015-2025-gt-v2`,
      `sma-long-spy-2015-2025-gt-v2`, `bollinger-spy-2015-2025-gt-v2`,
      `bollinger-spy-2001-2025-gt-v2`, `bollinger-qqq-2001-2025-gt-v2`. Allay's vault copy is
      one `export_results(regime_report=...)` call per report on the Mac.

> ### ⛔ PHASE-2 STOP RULE
>
> Stop after 2.12 and report the ground-truth profiles of the trend and mean-reversion
> baselines to Allay, with each family's outcome (`strong_dependence`, `no_dependence` or
> `insufficient_evidence`).
>
> **If neither baseline shows dependence under the ground-truth labels, the build stops
> here.** Phases 3-6 would not pay for themselves. A family reported as
> `insufficient_evidence` is not "no dependence". Report it as such: per Allay's decision
> (2026-11-26, `design.md` Q12) it means **extend the history or add an instrument before
> stopping**.
>
> **Phases 3-6 are gated on Allay's explicit go-ahead**, whatever the result. Record the
> reading and Allay's decision (date, outcome) in this file before ticking 2.13.

- [x] 2.13 Stop-rule decision recorded: **the stop rule did not fire** (under
      `report_version=2`, Q16 and Q15 applied: every trend baseline shows dependence in
      single families; every Bollinger run, IWM included, shows none). **GO per Allay, Nov
      27 2026 7:31 PM ET** for phases 3-6. The final reading is the last one below.
      _Reading, 2026-11-27 (awaiting Allay's go/stop):_
      - **Trend, SMA crossover `8a12e455` (short-only): dependence.** `strong_dependence` at
        the minor and intermediate scales (up-leg interval below zero, down-leg above; minor
        up −3.5% / down +5.3% a year). Major, ranging and volatility `no_dependence`; `cross`
        (minor × volatility) `insufficient_evidence` (three of four buckets under 20 trades).
        The up − down difference excludes zero at all three scales. Partly circular: a
        short-only trend follower earns in down legs by construction.
      - **Mean reversion, Bollinger `c4c9c098`: no dependence by the fixed rule, on thin
        evidence.** `no_dependence` in all six ground-truth families. But the high − low
        volatility difference excludes zero (+0.025% a day, 90% interval +0.006% to +0.045%),
        `cross` up/high is entirely above zero, and the bucket intervals (about ±3-6% a year)
        are wide against a strategy that returns −0.6% a year.
      - **Stop rule: does not fire** (the trend baseline shows dependence). Recommendation for
        the mean-reversion reading: extend the history (SPY detector labels start in 2001) or
        add an instrument before calling it "no dependence" (Q12).
      - `sma200` (lag 1): SMA crossover `insufficient_evidence` (12 trades entered below the
        average); Bollinger `no_dependence`.

      _Reading with the 2b evidence, 2026-11-27 (still awaiting Allay's go/stop):_
      - **Trend, long-only `b9ead99e`: dependence** (circular, 2b.1). `strong_dependence` at
        the major scale (up +1.6% / down −2.6% a year), ranging (not ranging +1.8% / ranging
        −1.1%) and volatility (low +2.0% / high −1.4%; high − low −1.4 bp a day, [−1.8,
        −0.9]). Minor and intermediate `insufficient_evidence` (10 and 15 trades entered in
        down legs), though their up − down differences exclude zero (+3.8 bp [+3.3, +4.3],
        +2.7 bp [+2.2, +3.3]). `cross` (major) and `sma200` `insufficient_evidence`.
      - **Mean reversion, Bollinger: dependence only in the crossed family.** 2015-2025
        `c4c9c098`: `no_dependence` in all six families (unchanged). SPY 2001-2025 `614f5d10`:
        `no_dependence` in all five single families; `cross` (minor × volatility)
        `strong_dependence` (up/high +5.7% a year, up/low −3.8%). QQQ 2001-2025 `0fb0d72f`:
        `no_dependence` in all five single families; `cross` (major × volatility)
        `strong_dependence` (up/high +3.2%, down/high −4.4%). The cross scale is picked from
        the data and differs by instrument, and the volatility difference holds on SPY but
        not on QQQ (2b.2). `sma200` `no_dependence` on all three.
      - **Stop rule: does not fire.** Both trend baselines show dependence, and the
        mean-reversion runs do too, in `cross` only (Q16). The long-only minor and
        intermediate scales are `insufficient_evidence`: per Q12, extend its history (SPY
        from 2001) or add an instrument before reading them as "no dependence".

      _Final reading with Allay's Q16 rule and the 2c evidence (IWM added 2026-11-29):_ S = `strong_dependence`, N =
      `no_dependence`, I = `insufficient_evidence`; `cross` is exploratory (Q16) and is not
      in the verdict, which is computed by `report_version=2`.

      | Baseline | minor | interm. | major | ranging | vol | cross (expl.) | sma200 | Verdict |
      |---|---|---|---|---|---|---|---|---|
      | SMA short-only `8a12e455` | S | S | N | N | N | I (minor) | I | dependence |
      | SMA long-only 2015-25 `b9ead99e` | I | I | S | S | S | I (major) | I | dependence |
      | SMA long-only 2001-25 `e398e7d9` | S | S | S | S | S | S (minor) | N | dependence |
      | Bollinger SPY 2015-25 `c4c9c098` | N | N | N | N | N | N (major) | N | no dependence |
      | Bollinger SPY 2001-25 `614f5d10` | N | N | N | N | N | S (minor) | N | no dependence |
      | Bollinger QQQ 2001-25 `0fb0d72f` | N | N | N | N | N | S (major) | N | no dependence |
      | Bollinger IWM 2001-25 `2ad76f56` | N | N | N | N | N | N (interm.) | N | no dependence |

      High − low volatility, mean daily return (90% interval): Bollinger SPY 2015-25 +2.5 bp
      [+0.6, +4.5]; SPY 2001-25 +1.4 bp [+0.4, +2.4]; QQQ −0.1 bp [−1.2, +1.0]; IWM −0.15 bp [−1.2, +0.8].
      Long-only 2001-25 −1.0 bp [−1.3, −0.8] (trend, circular).

      - **Stop rule: does not fire.** Every trend baseline shows dependence in single
        families (circular in part). Under Q16 the mean-reversion runs show **no
        dependence**: their only `strong_dependence` was the exploratory cross, a lead for
        phase 4. The Bollinger volatility difference holds on SPY only: not on QQQ, and
        not on IWM (−0.15 bp, interval spanning zero), so it is read as SPY-specific, a
        lead for phase 4 at most.
      - **GO per Allay, Nov 27 2026 7:31 PM ET** (2.13).


## 3. Phase 3: detector panel and scorecard (gated on 2.13 = go)

Acceptance: detector version 2 holds `sma200`, `sma50`, `channel100`, `swing5` and
`volatility`. `get_regime_scorecard` grades every trend detector against every ground-truth
scale. A buy-and-hold SPY run shows higher volatility in both High buckets than in both Low
buckets.

- [x] 3.1 Unit (failing first): extend `test_detectors.py`:
  - `sma50`.
  - `channel100` midpoint rule.
  - `swing5`: a swing counts only after 5 later bars; the higher-high and higher-low rule;
    mixed structure as decided in Q10.
  - `volatility` against its trailing 252-session median (never full-sample).
  - The shared 272-session warm-up.
  - No-lookahead perturbation for every detector.

      _Done 2026-11-29:_ 19 tests (`test_detectors.py`), red on import first. `swing5` is
      checked on a hand-built zigzag (pivots every 10 bars): no label until two highs and two
      lows are confirmed, a swing shows only on its 5th later bar, a bar beaten within its next
      5 bars is no swing, and both mixed cases keep the previous state (Q10). The full-sample
      test runs a calm-then-turbulent series: the trailing median calls about half the late
      turbulent days `low`, which a full-sample median would not. The perturbation test
      covers all five keys at four cut points, and checks that the perturbation reaches each
      one after *t*. `test_definition.py` pins the v2 JSON and hash and v1's.
- [x] 3.2 Implement the four detectors. Build detector version 2 (the definition changes, so it
      is a new version, and version 1 is untouched).

      _Done 2026-11-29_ (`eb0baef`). The default detector definition is the five-detector panel,
      hash **`1928ce24…`**. Version 1 (`7e31564b…`) is reached with `{"detector": {"sma50":
      null, "channel100": null, "swing5": null, "volatility": null}}`: a `None` rule is left
      out of the stored definition, its hash and the payload, so v1 rows stay one-key rows.
      Built 2026-11-29 at `34798e4` from the unchanged catalogs, detector **v2** for every
      reference (ground truth `up_to_date` throughout):

      | Reference | Catalog | Sessions | Detector v2 rows |
      |---|---|---|---|
      | SPY | `firstrate-etf` | 6,622 (2000-01-03 → 2026-05-01) | 6,622 |
      | QQQ | `firstrate-etf` | 6,585 | 6,585 |
      | IWM | `firstrate-etf` | 6,520 | 6,520 |
      | ES | `firstrate-futures` | 4,623 | 4,623 |
      | NQ | `firstrate-futures` | 4,623 | 4,623 |

      A v1-override build of each is `up_to_date` (it recomputes every stored v1 label and
      refuses on any difference), again at `8298ca4`. SPY v2 label shares from the first label
      (2001-01-31): `sma200` up 72%, `sma50` 66%, `channel100` 75%, `swing5` 64%,
      `volatility` high 46%.
- [x] 3.3 Unit (failing first): `tests/unit/core/regimes/test_scorecard.py`:
  - Agreement over days where both labels exist, using the lag-1 detector.
  - Lag at turns as a median, with missed flips counted.
  - Flips per year.
  - The volatility detector scored against ground-truth volatility (agreement only).

      _Done 2026-11-29:_ 12 tests. Lag at turns follows the source spec ("median trading days
      between a ground-truth turning point and the detector's flip"): from the turning point
      (the extreme, the old leg's last day) to the detector's flip into the new direction. A
      flip inside the previous leg is early (negative). A detector that already showed the
      new direction through the whole previous leg made no flip at this turn: it is counted
      as `held`, neither a lag nor a miss (design.md 4, D15). The first cut (`5521fec`)
      measured from the leg's first day to the first agreeing day, which scored such turns
      as lag 0; it was fixed in `8298ca4` before any card was read.
- [x] 3.4 Implement `src/core/regimes/scorecard.py`. `build_regime_calendar` computes and
      stores the scorecard (`regime_reports`, `kind = scorecard`) whenever either version
      changes.

      _Done 2026-11-29_ (`b16f85c`, `8298ca4`). A card is also stored when the version pair has
      no card at the current `scorecard_version` (2), so a calendar built before phase 3, or
      graded under older rules, gets one on its next build (D16). The card is `hindsight`,
      `label_set` NULL (both are read), names both versions and builds, and holds each
      version's `labels_hash` and a combined one. The ten cards stored at `34798e4` (first
      lag rule, no `scorecard_version`) stay in the append-only table and are never served.
      Current SPY card **`931194e9`** (ground truth v2 × detector v2, lag 1; minor /
      intermediate / major):

      | Detector | Flips/yr | Agreement | Median lag (sessions) | Missed / turns (held) |
      |---|---|---|---|---|
      | `sma200` | 6.47 | 0.646 / 0.709 / 0.797 | 11 / 20.5 / 21.5 | 81/229 (82) · 17/74 (17) · 0/16 (0) |
      | `sma50` | 17.38 | 0.693 / 0.774 / 0.738 | 8 / 10 / 8.5 | 34/229 (34) · 1/74 (1) · 0/16 (0) |
      | `channel100` | 10.76 | 0.660 / 0.740 / 0.785 | 12 / 14 / 15 | 72/229 (72) · 11/74 (10) · 0/16 (0) |
      | `swing5` | 5.16 | 0.537 / 0.611 / 0.651 | 0.5 / 25 / 27 | 79/229 (80) · 15/74 (15) · 1/16 (1) |

      Ground truth flips 9.12 / 2.88 / 0.64 a year; `volatility` agreement 0.680. As the spec
      expects of a slow detector, `sma200` matches the major scale best and misses a third of
      the minor turns. Cards for QQQ `c012c84e`, IWM `9465c369`, ES `5ba3708a`, NQ `8ed820f2`
      (and the detector v1 pairs: SPY `19250c68`, QQQ `260833c4`, IWM `7a6936bc`, ES
      `c12743c5`, NQ `e92fc194`) are summarised in the PR; the same ordering holds (`sma200`
      agreement at major 0.77-0.86, `swing5` lowest everywhere).
- [x] 3.5 Component (failing first): `get_regime_scorecard` returns the stored card with the
      versions it used, and refuses with a `fix` when no card exists. Then implement it and pin
      it in `REGISTERED_TOOLS` and `PINNED_TOOLS`.

      _Done 2026-11-29:_ `tests/component/mcp_server/test_regime_scorecard_tool.py` (4 tests,
      repository fakes), red with `Unknown tool` against the pre-change tool module.
      Integration (`test_regime_calendar_tools.py`) covers the real store: one card per
      changed build, none when nothing changed, a card at the new builds after an extension,
      a v1 card grades `sma200` only, the newest card is served, an ungraded pair is refused
      (`no_scorecard`), and older-rules cards are re-graded and never served.
- [x] 3.6 `run_regime_attribution` detector buckets become each trend detector × `volatility`
      (4 buckets). Unit-test the bucket construction first.

      _Done 2026-11-29_ (`34798e4`). On a version 2 calendar the detector families are
      `sma200/volatility`, `sma50/volatility`, `channel100/volatility` and
      `swing5/volatility`, buckets `up/high`, `up/low`, `down/high`, `down/low` (both labels
      lag-aligned, a day missing either is unlabelled), each with the four difference
      intervals and a with/counter-trend split read from the trend half. A version 1 calendar
      keeps the single `sma200` family: the golden digests in `test_attribution.py` are
      unchanged. Every stored phase 2/2b/2c report made at the final code reruns byte for byte
      (50 of 69 profiles; the other 19 are from phase 2 work-in-progress commits `2a70ae6`,
      `b555ac0` or the superseded `0e2e07f` / `546d605` rows, and differ identically on
      `main` at `679fb8e`).
- [x] 3.7 **Exit check (spec "known case")**: integration, profile a buy-and-hold SPY run under
      every detector. Annualised volatility in `*/high` > `*/low` for every detector.
      Otherwise the dates are misaligned and the phase does not merge.

      _Done 2026-11-29: passes as `*/high` > `*/low` for each trend direction._ Run
      **`b1937b7c-2a6f-48d3-85b9-1995975dc976`**: `buy_and_hold` SPY daily, `firstrate-etf`,
      2001-01-01 → 2025-12-31, `allocation_pct` 100, `starting_balance` 10,000,000, fill
      seed 42, run through the MCP worker (`submit_benchmark`'s path) at `34798e4`;
      `mark_to_market`, 1 trade, +429% (no dividends). Profile **`680e3d0b`** (detector v2,
      lag 1), annualised volatility:

      | Detector | up/high | up/low | down/high | down/low |
      |---|---|---|---|---|
      | `sma200` | 0.145 | 0.118 | 0.324 | 0.205 |
      | `sma50` | 0.151 | 0.120 | 0.304 | 0.181 |
      | `channel100` | 0.153 | 0.124 | 0.324 | 0.201 |
      | `swing5` | 0.227 | 0.129 | 0.261 | 0.144 |

      High > Low within each direction for every detector, and every family reconciles.
      **Decided (D19, Q17; accepted under Allay's authority, 2026-11-29):** read literally, the acceptance line above ("both High buckets than in
      both Low buckets") also asks `up/high` > `down/low`. That holds for `swing5` only:
      `down/low` (0.18-0.21) beats `up/high` (0.145-0.153) for the other three. It is the
      market, not the dates: even same-day labels (lag 0, the best alignment possible) give
      `up/high` 0.154 < `down/low` 0.177 on SPY's own returns, while shifting the labels 60
      sessions (misaligned on purpose) collapses the split (`up/high` 0.158 < `up/low`
      0.163; high 0.209 vs low 0.173 overall, against 0.244 vs 0.131 at lag 1). The strict
      reading fails even at perfect alignment, so it cannot detect misaligned dates; the
      per-direction reading is the gate. The test (`test_regime_attribution.py`) asserts it.
      Review fixes (`bdb6fef`) re-verified: every stored v1 and v2 label recomputes
      identically (all ten builds `up_to_date`).

## 4. Phase 4: trade view, alignment, intervals and verdicts (gated on 2.13 = go)

Acceptance: trade counts sum to the run's trade count. The alignment table, the panel table
and the fixed verdicts are reported.

Decided before phase 4 code (2026-11-29, under Allay's authority; PR #91 and #92 comments;
`design.md` 5.8, D21-D26, Q18-Q19):

1. **Multiplicity: Holm across families within each baseline** (Allay's "count detectors as
   trials"). `verdicts.py` reports every verdict raw and Holm-adjusted, family-wise α 0.10
   (the 90% convention, pinned `FAMILY_ALPHA`). Exploratory families (the scale × volatility
   `cross`) are outside the Holm set and get no verdict.
2. **The SPY-only Bollinger volatility effect** (`c4c9c098` +2.5 bp/day [+0.6, +4.5]; SPY 2001
   `614f5d10` +1.4 [+0.4, +2.4]; not on QQQ `0fb0d72f` or IWM `2ad76f56`) is an **exploratory
   lead**, labelled as such and never counted toward any verdict (D22).
3. **Q7: ORB dropped by Allay on 2026-11-27.** Task 4.5 profiles no ORB run.
4. **Q8: 3 / 6 / 12 × ATR20 wave thresholds kept, ranging ER < 0.2 as ground-truth v2**
   (2026-11-27).
5. Q15 (`drift_not_edge` = the run's average weight × each bucket's market return) and Q16
   (the cross is exploratory) apply.
6. Opt-in `report_version=3` (D23), so every stored version 1 and 2 report reproduces; the
   ground truth vs detector conclusion is a ground-truth version 3 call naming a stored
   detector version 3 report (`detector_report`, D26). "Rated well" on the scorecard:
   agreement ≥ 0.70 and missed flips ≤ 25% of turns (D24, open as Q18).

- [x] 4.1 Unit (failing first): extend `test_attribution.py`:
  - Closed trades are bucketed by the label in force on the entry day (same lag rule).
    Trades entered on unlabelled days (warm-up, ground truth not yet final, past the catalog
    end) go in an `unlabelled` row. Open trades are counted apart.
  - Win rate, average win and loss, expectancy, profit factor.
  - **Reconciliation**: Σ closed trades, `unlabelled` included, = `total_trades`, and closed
    + open = trade rows.
  - With-trend / counter-trend tags for `BUY` and `SELL`. A trade with no trend label at
    entry is `unclassified`, in its own row, and excluded from the direction-gate rule.
  - The trade-view expectancy interval.

      _Done 2026-11-29:_ `test_attribution.py` (version 3 moves no version 2 number; 117-style
      reconciliation on the fixture, 50 closed + 1 open; a warm-up entry lands in
      `unlabelled` and `unclassified`; p-values and intervals present; the Q15 comparator;
      phase 4 arguments refused below version 3), `test_trade_view.py` (the `extra` hook,
      the seeded 90% expectancy interval, reconciliation incl. a missing `total_trades`,
      the direction test reads with/counter only), `test_bootstrap.py` (opt-in bucket
      p-values agree with the interval). All red on import first.
- [x] 4.2 Implement the trade view and alignment in `attribution.py`. Take `profit_factor`,
      `win_rate` and the i.i.d. interval helpers from `src/core/robustness/bootstrap.py`; do
      not redefine them.
- [x] 4.3 Unit (failing first): `tests/unit/core/regimes/test_verdicts.py`. Each rule in the
      spec's "Reading the results" tables gets a positive and a negative case:
  - `no_regime_harm`, `reliable_loss_bucket`
  - `fragile_concentration` (> 70% of profit from < 30% of time)
  - `differences_are_noise`
  - `holds_across_definitions` (≥ 3 of 4), `definition_dependent`
  - `direction_gate_candidate`, `drift_not_edge`
  - ground truth vs detectors: `regime_irrelevant`, `regime_detectable`, `detected_too_late`

      Insufficient buckets are never cited. The thresholds are pinned constants.

      _Done:_ `test_verdicts.py`, 37 tests: every rule positive and negative, Holm (step-down
      worked example, fewer rejections than raw, never looser than the interval, the
      direction gate as a test, Holm only withholds: an unconfirmed raw dependence is
      `insufficient_evidence` and can never become `regime_irrelevant`), exploratory
      families excluded, leads, the panel (3 of 4, 2 of 4, a missing definition), and the
      ground truth vs detector table (rated well, irrelevant, detectable, unmatched, too
      late, insufficient both sides).
- [x] 4.4 Implement `src/core/regimes/verdicts.py` and the panel table (one row per trend
      definition).

      _Done:_ `verdicts.py` (`reading`, `holm`, `panel`, `rated_well`, `compare`); glue
      `src/mcp_server/analysis/regime_verdicts.py` (`detector_report`, refused as
      `invalid_detector_report` unless it is a version 3 detector profile of the same runs,
      reference, catalog, `min_days`, `min_trades`, `bootstrap_samples` and `seed`, and no
      robustness check); vault note sections. Integration: `test_regime_attribution_tool.py`
      (13 new cases) and `test_regime_attribution.py` (117 closed + 1 open on `c4c9c098`).
- [x] 4.5 Integration: profile both baselines (and the other ground-truth baselines of 2b/2c:
      `b9ead99e`, `e398e7d9`, `614f5d10`, `0fb0d72f`, `2ad76f56`). No ORB run: Allay dropped ORB
      on 2026-11-27 (Q7). **Exit check**: trade counts sum to each run's `total_trades`. File
      the profiles.

      _Done 2026-11-29_ at code **`40c587d`**, seed 0, 1,000 resamples, defaults: detector
      v2 (lag 1) then ground truth (SPY v2 / QQQ v1 / IWM v1) naming that detector report.
      **Exit check passes for all seven:** every family's closed trades, `unlabelled`
      included, equal `total_trades`, and closed + open = trade rows. Reports (detector /
      ground truth) and the Q15 mean weight:

      | Baseline | closed + open | Detector | Ground truth | Mean weight |
      |---|---|---|---|---|
      | SMA short-only `8a12e455` | 63 + 1 | `4af26f4d` | `0f9eefab` | −0.034 |
      | SMA long-only 2015-25 `b9ead99e` | 63 + 0 | `63adeaec` | `89512535` | +0.067 |
      | SMA long-only 2001-25 `e398e7d9` | 150 + 0 | `5e248b5a` | `61148384` | +0.062 |
      | Bollinger SPY 2015-25 `c4c9c098` | 117 + 1 | `510b3d4c` | `2ee2b5bb` | −0.105 |
      | Bollinger SPY 2001-25 `614f5d10` | 241 + 1 | `71f4e286` | `4ccf6933` | −0.076 |
      | Bollinger QQQ 2001-25 `0fb0d72f` | 234 + 1 | `81c3e36c` | `3b10c65c` | −0.037 |
      | Bollinger IWM 2001-25 `2ad76f56` | 206 + 1 | `821ca270` | `df779a11` | −0.026 |

      Readings (raw / Holm; Holm differs only where noted):

      - **Ground-truth stop rule** unchanged by Holm: dependence for the three SMA runs, no
        dependence for the four Bollinger runs.
      - **Ground truth vs detectors:** SMA long-only 2001-25 **`detected_too_late`** (every
        ground-truth family `strong_dependence`, every detector family `no_dependence`, raw
        and Holm); SMA short-only and long-only 2015-25 `insufficient_evidence` (detector
        families short of trades); all four Bollinger runs `regime_irrelevant`.
      - **Panel, holds across ≥ 3 definitions:** long-only 2001, Bollinger SPY 2015, SPY
        2001, IWM: `no_regime_harm` and `differences_are_noise` (4/4); Bollinger SPY 2001
        also `fragile_concentration:down/high` (3/4, raw and Holm); QQQ `no_regime_harm`
        (3/4). Every detector `reliable_loss_bucket` and `direction_gate_candidate` is
        `definition_dependent`: SMA short `sma50` loss in `down/high` (raw only); QQQ `sma50`
        loss in `up/low` (raw; Holm `insufficient_evidence`); direction gate under `sma200`
        and `channel100` on SPY 2001 (raw only, 2/4), `channel100` on SPY 2015 (raw), `swing5`
        on QQQ (raw and per-label-set Holm, 1/4, the scorecard's weakest detector).
      - **Exploratory lead (D22):** the SPY-only Bollinger volatility difference, high − low,
        `c4c9c098` +2.5 bp/day [+0.6, +4.5], `614f5d10` +1.4 [+0.4, +2.4]; absent on QQQ and
        IWM (no lead). Its one raw verdict, `reliable_loss_bucket:low` in `c4c9c098`'s
        ground-truth volatility family, does not survive Holm. Never counted.
      - **Hindsight-only pattern (not actionable):** under ground-truth legs every Bollinger
        run shows a raw and Holm `direction_gate_candidate` at the major scale (with-trend
        expectancy +66k to +103k vs counter-trend −31k to −42k per trade); no detector
        reproduces it under 3 of 4 definitions.
      - **Phase 6:** no strategy and bucket meets a rule that sends it to the filter test
        (`reliable_loss_bucket` or `direction_gate_candidate` holding across ≥ 3 definitions,
        or `regime_detectable`). Recommendation: do not run phase 6 on these baselines.
      - **Pooled Holm (Q19)**, ground-truth and detector tests in one set per run: changes
        four tests (SMA short GT `leg_intermediate` direction gate, long-only 2015 GT
        `volatility:high`, QQQ `sma50/volatility:down/low` and `swing5` direction gate) and
        no stop-rule verdict, comparison, panel "holds" or phase 6 reading.

      Superseded rows, kept (append-only): 14 at `2b03c2c` (before `drift_not_edge` read
      profitable buckets only), 13 at `008b818` (the comparison refused non-SPY detector
      reports, fixed in `40c587d`), all with the same trade counts. Vault: fourteen notes
      `<baseline>-{det,gt}-v3.regime.{json,md}` in `~/.ntrader/regime/vault/Lab/results/`
      (no vault on the research server, as in 2.12).


## 5. Phase 5: multiple runs (gated on 2.13 = go)

Acceptance: several runs give a full-period and per-bucket correlation and an equal-risk
combination profile.

- [x] 5.1 Unit (failing first): `test_attribution.py`:
  - Inner join on shared days.
  - Per-bucket Pearson, `null` + insufficient under `min_days` shared days.
  - Inverse-volatility weights. A zero-volatility run makes the combination `null` with
    `reason: "zero_volatility"`, naming the run.
  - The combination profiled as a column.
  - `uncovered_regime` when two runs lose reliably in the same bucket.

      _Done 2026-11-29:_ 11 tests (inner join; correlation overall and per bucket, `null` +
      `insufficient` under `min_days`; 1/sd weights; a flat run gives a `null` combination
      naming it and `null` correlation pairs; the combination column against a hand-mixed
      return; combination sufficiency counts every run's trades; no `cross` in a ground-truth
      combination; `uncovered_regime` raw and Holm, alone and in different buckets; version 4
      is version 3 per run). All red on import first.
- [x] 5.2 Implement it in `attribution.py`, reusing `src/core/robustness/portfolio.py`
      (`correlation`, `portfolio_returns`) rather than duplicating it.

      _Done:_ `shared_returns`, `run_correlations` (moved from the glue), `equal_risk_weights`,
      `multi_run` in `attribution.py` (weights via `pf.check_weights`, the mix via
      `pf.portfolio_returns`, whole-window metrics via `pf.evaluate`); `uncovered_regimes` in
      `verdicts.py`; the phase 2 correlation copy in `trade_view.py` now delegates to
      `pf.correlation` (the six stored multi-run reports recompute byte for byte, D30).
      Opt-in as `report_version=4` (D27).
- [x] 5.3 Component: a multi-run payload shape, and the full-window-weights note.

      _Done:_ `tests/component/mcp_server/test_regime_multi_run.py` (6 tests: the version 4
      payload keys, the definitions' full-window note, the zero-volatility `null`, versions
      1-3 get the correlation only, the vault note's "Several runs" section) on the new glue
      `src/mcp_server/analysis/regime_multi_run.py`. Integration through the MCP tool:
      `test_regime_attribution_tool.py` (version 4 vs 3 on two runs, a single-run version 4,
      a version 4 ground truth naming a version 4 detector report).
- [x] 5.4 Integration exit check: profile both baselines together. File the profile.

      _Done 2026-11-29_ at code **`9178aec`**, seed 0, 1,000 resamples, defaults,
      `report_version=4`: detector v2 (lag 1), then ground truth naming that detector
      report. Integration test: `test_both_baselines_profiled_together`
      (`test_regime_attribution.py`, real DB). **Exit check passes for both sets:** a
      full-period correlation matrix, one matrix per bucket and a combination column in
      every family. Ground-truth rows are hindsight, not tradeable.

      | Set | Shared days | Detector | Ground truth | Weights (1/sd) | Full-period ρ |
      |---|---|---|---|---|---|
      | SMA short-only `8a12e455` + Bollinger SPY `c4c9c098`, 2015-25 | 2,766 | `d0dd6295` | `6faf6d4b` | 0.779 / 0.221 | −0.298 |
      | SMA long-only `e398e7d9` + Bollinger SPY `614f5d10`, 2001-25 | 6,267 | `f9676a91` | `2240c963` | 0.789 / 0.211 | −0.275 |

      Combination (whole window): set A total −7.0%, CAGR −0.65%, Sharpe −0.51, max DD
      −7.4%, 83% of the return from the SMA leg; set B +11.4%, CAGR +0.43%, Sharpe +0.40,
      max DD −3.1%, return 67 / 33. No run is `quiet`.

      **Per-bucket ρ** (runs A/B; `down/low` under `sma200` and `channel100` has 55 days in
      set A, so `null` + insufficient): set A detector `sma200/volatility` up/high −0.57,
      up/low −0.04, down/high −0.43; ground truth −0.15 (low vol) to −0.49 (major down).
      Set B detector `sma200/volatility` up/high −0.08, up/low −0.48, down/high −0.11,
      down/low −0.33 (`sma50` / `channel100` down buckets ≈ 0 to +0.06); ground truth up
      legs −0.31 to −0.37, down legs −0.09 to −0.24, low vol −0.40, high vol −0.21. The
      pairs are negatively correlated everywhere, but least so in down legs and high
      volatility, where diversification is needed most.

      Readings (raw / Holm):

      - **Set A, detector:** combination `no_dependence` in all four families; no
        `uncovered_regime`. The one run loss bucket (SMA short `sma50` `down/high`, raw
        only, definition-dependent in 4.5) is not a reliable loss of the combination
        (−0.49 bp/day [−1.04, +0.12]).
      - **Set A, ground truth:** `uncovered_regime` **raw** in `volatility:low` (both runs
        lose reliably there; the combination too, −0.49 bp/day [−0.74, −0.26]); **not under
        Holm**, where only SMA short's loss survives (Bollinger's `volatility:low` raw loss
        did not survive Holm in 4.5 either). SMA short's minor / intermediate / major up-leg
        losses are not covered: the combination still loses reliably in all three, and is
        `strong_dependence` at minor and intermediate.
      - **Set B, detector:** no run loss bucket, no `uncovered_regime`; combination
        `no_dependence` in all four families (it is reliably positive in `up/high` under
        `sma200`, `sma50` and `channel100`).
      - **Set B, ground truth (the long-only `detected_too_late` question):** no
        `uncovered_regime` (Bollinger 2001 has no reliable loss bucket). The long-only's
        loss buckets: `ranging` and high volatility **are covered** (the combination is no
        reliable loss there: −0.11 bp/day [−0.30, +0.07] and −0.10 [−0.34, +0.13]); the
        minor / intermediate / major **down legs are not** (combination −1.35 [−1.65,
        −1.06], −0.82 [−1.12, −0.53], −0.54 [−0.88, −0.23] bp/day, `strong_dependence` at
        all three scales). At equal risk, Bollinger SPY is too small a sleeve (21%) and too
        weakly anti-correlated in down legs (ρ −0.09 to −0.24) to offset them. A partner
        strategy for the long-only needs to earn in ground-truth down legs; Bollinger SPY
        is not it. Hindsight: no detector sees these buckets (4.5), so this guides the
        choice of strategy three, never a filter.
      - **Phase 6:** nothing here sends a bucket to the filter test (no detector
        `reliable_loss_bucket` holds across definitions).

      Vault: `sma-short-boll-spy-2015-2025-{det,gt}-v4.regime.{json,md}` and
      `sma-long-boll-spy-2001-2025-{det,gt}-v4.regime.{json,md}` in
      `~/.ntrader/regime/vault/Lab/results/` (no vault on the research server, as in 2.12).

## 6. Phase 6: filter test (gated on 2.13 = go, and only for a flagged strategy and bucket)

Acceptance: `run_regime_filter_test` runs the spec's split-half test against 1,000 random block
removals, on detector labels only.

Decided before phase 6 code (2026-11-29, under Allay's authority; `design.md` section 7,
D31-D36, Q20-Q22):

1. **Build `run_regime_filter_test` to completion**, so the feature is whole, even though
   phase 4 found no qualifying bucket (4.5, 5.4).
2. **6.4 runs once per case, for validation only**, on the nearest candidate: Bollinger SPY
   2001 `614f5d10`, the `sma200` direction gate (raw `direction_gate_candidate` in detector
   report `71f4e286`: with-trend expectancy +34.3k vs counter-trend −8.7k per trade, 2 of 4
   definitions, not under Holm), i.e. its **`counter_trend`** days. Spec step 6: the same gate
   on a second instrument, Bollinger QQQ 2001 `0fb0d72f` against QQQ's own calendar (SPY
   2015 `c4c9c098` is not a separate period: it lies inside the SPY 2001 run). Both results
   and notes are labelled **"no qualifying bucket, run for validation only"**; no edge is
   claimed, whatever the outcome.
3. **Carry-over from PR #94:** the combination's `reliable_loss` in `multi_run.loss_buckets`
   is labelled **raw, uncorrected** in the docs and the vault note (payload unchanged, so
   stored version 4 reports reproduce). Follow-ups logged in design.md 12: Holm correction
   for combinations; alternative risk-measure sensitivity for the combination weights;
   alignment direction from the trend label alone (phase 4).
4. Low-confidence forks took the conservative side and are open questions: the direction
   bucket's day mapping (Q20), the reference recorded as an override (Q21), no check that a
   bucket was flagged (Q22).

- [x] 6.1 Unit (failing first): `tests/unit/core/regimes/test_filter_test.py`:
  - Split by date.
  - First-half confirmation, else `bucket_not_confirmed`.
  - Half and off scaling.
  - Random removals of exactly the same day count, in non-overlapping runs of the
    first-half median spell length, seeded. Only the last run may be shorter (a 2-day spell
    with 3 flagged days gives runs of 2 and 1). A fractional median rounds half up (spells
    of 2 and 3 → runs of 3; 7 flagged days → 3, 3, 1).
  - Pass only when both Sharpe and max drawdown beat the 95th percentile.
  - `candidate` until a second instrument or period passes.

      _Done 2026-11-29:_ 45 tests, red on import first: the split (date order, odd day to
      the second half), spells and the rounded-half-up median (both spec examples), exact
      non-overlapping in-order seeded removals that can reach every day, Sharpe and
      compounded drawdown per row, half / off scaling, both-metrics pass (strict; an
      undefined Sharpe never passes), `fail` / `candidate` / `rule`, the whole test (an
      unconfirmed bucket draws no baseline; too few days or trades is not confirmed; only
      first-half spells set the run length; seeded), the section 7 limits text, and which
      days a label bucket and a direction bucket flag.
- [x] 6.2 Implement `src/core/regimes/filter_test.py`. It must not import `ground_truth`; the
      boundary test from 1.10 already forbids it.

      _Done:_ `filter_test.py` (imports `attribution`, `bootstrap` and the robustness
      `TRADING_DAYS` only; refuses a ground-truth calendar); `attribution.held` (the day x
      trade holding mask, which `exposed_days` now reads). Removals are drawn 200 at a time
      (`CHUNK`), so memory is 200 x the second half's days whatever the count.
- [x] 6.3 Component (failing first): `label_set="ground_truth"` is refused (hard rule). The
      result is stored as `kind = filter_test` with the limits text from `design.md`
      section 7. Then implement the glue in `src/mcp_server/analysis/regime_filter.py`
      (detector versions only) and the tool, and pin it in `REGISTERED_TOOLS` and
      `PINNED_TOOLS`.

      _Done:_ `tests/component/mcp_server/test_regime_filter_tool.py` (24 tests on fakes:
      ground truth refused before any read, `ground_truth_refused`; the fake repository's
      ground-truth reader fails the test if called; the stored row is `filter_test`,
      `hindsight` false, the limits text; an unconfirmed bucket is filed then refused;
      `validation_only` labelled and never promoted; `rule` from another instrument or a
      non-overlapping period, not from the same period, a validation run, a failed or
      unconfirmed one, another mode, catalog or settings; a failed reading lists none; an
      empty second half filed then refused `nothing_to_filter`; too few labelled days
      `no_labelled_days`; a zero equity point `undefined_returns`; bad arguments refused with a fix; the vault note).
      Glue `regime_filter.py` (detector reader only; `load_trades` moved to `sleeves.py`
      and shared with `regime_reports`), repository `filter_tests()`, the tool in
      `tools/regimes.py`, pinned in `REGISTERED_TOOLS` and `PINNED_TOOLS` in one commit;
      `export_results(regime_report=...)` files filter tests with their own note.
- [x] 6.4 Integration: run the test on the flagged bucket from phase 4. Repeat on a second
      instrument or period (spec step 6). File the result.

      _Done 2026-11-29_ at code **`8bcac9a`**: `tests/integration/mcp_server/test_regime_
      filter_test.py` (real runs and calendars, reports to a throwaway schema; the ground-
      truth reader patched to fail). Filed once per case, defaults (mode `half`, detector v2,
      lag 1, seed 0, 1,000 resamples, `min_days` 60, `min_trades` 20), `validation_only`,
      **no qualifying bucket, run for validation only**:

      | Case | Report | First half (labelled) | Counter-trend days / trades | Mean, bp/day | 90% interval, bp/day | Status |
      |---|---|---|---|---|---|---|
      | Bollinger SPY 2001 `614f5d10`, SPY calendar | `f8755b74` | 2001-02-01 → 2013-07-18 (3,133 of 6,266) | 1,158 / 66 | −0.18 | [−1.77, +1.33] | `bucket_not_confirmed` |
      | Bollinger QQQ 2001 `0fb0d72f`, QQQ calendar | `a2110937` | 2001-03-28 → 2013-08-13 (3,114 of 6,229) | 828 / 54 | +0.45 | [−1.46, +2.30] | `bucket_not_confirmed` |

      Both buckets are sufficient but **not confirmed**: their first-half intervals straddle
      zero, so, by the spec, no baseline was drawn and there is no Sharpe or drawdown
      comparison against the 95th percentile, no pass and no `candidate`. (First-half
      median counter-trend spell: 21 days on SPY, 17 on QQQ.) The phase 4 direction gate
      came from trade expectancy (counter-trend −8.7k per trade, its own interval already
      spanning zero); in daily returns the days those trades are held lose only −0.18 bp/day
      on SPY and earn on QQQ, far from a confirmed loss. Reading: **nothing
      to gate, and no edge claimed**; the baseline path is exercised by the unit and
      component tiers only (no real bucket reached it). Vault:
      `boll-{spy,qqq}-2001-2025-sma200-counter-filter.regime.{json,md}` in
      `~/.ntrader/regime/vault/Lab/results/` (no vault on the research server, as in 2.12).

## 7. Archive

- [x] 7.1 After the last phase that merges (phase 2 if the stop rule fires), run
      `/openspec-archive-change add-regime-attribution` so `openspec/specs/regime-calendar` and
      `openspec/specs/regime-attribution` match the code. If the build stops at phase 2, first
      trim the phase 3-6 requirements from the deltas (detector panel, scorecard, trade view
      and verdicts, multiple runs, filter test) and record why.
