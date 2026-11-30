# Regime calendar and attribution

The design and plan are the archived OpenSpec change
`openspec/changes/archive/2026-11-30-add-regime-attribution/` (`design.md`, `tasks.md`).
This page is the working summary of what is built. Phase 1 (the calendar), phase 2 (the
daily-view regime profile, `run_regime_attribution`), phase 3 (the detector panel and its
scorecard, `get_regime_scorecard`), phase 4 (trade view, alignment, intervals and the fixed
verdicts, `report_version=3`), phase 5 (several runs: the equal-risk combination and
`uncovered_regime`, `report_version=4`) and phase 6 (the filter test, `run_regime_filter_test`)
are built; the phase 2 stop rule did
not fire, and Allay gave the GO for phases 3-6 on 2026-11-27 (tasks.md 2.13).

## Calendar

One **version** per (reference, catalog, label set, definition hash, input revision), numbered
per (reference, catalog, label set). One **label row** per version and reference session
date, mapped from the daily bar's stamp by `src/core/regimes/sessions.py` (see "Session
dates" below).
Storage: `docs/agent/persistence.md`, "Regime Calendar and Reports".

| Label set | Keys | Rule | Code |
|---|---|---|---|
| `ground_truth` (hindsight) | `leg_minor`, `leg_intermediate`, `leg_major` | directional change on closes; a peak (trough) is confirmed when a close falls (rises) 3 / 6 / 12 × ATR20 from it, using the ATR at the extreme's date; ATR20 is a simple mean of true range; days in (trough, peak] are `up`, (peak, trough] `down`, outside the first and last turning point `null` | `src/core/regimes/ground_truth.py` |
| | `ranging` | efficiency ratio over the 21 sessions centred on the day < 0.2 (`ranging_threshold`; v1 used 0.3); `null` within 10 sessions of either end | |
| | `volatility` | centred 21-session realised volatility (annualised ×252) `high` above the version's **frozen** median (`frozen_stats`), else `low` | |
| `detector` (past data only; one shared 272-session warm-up, all `null`) | `sma200`, `sma50` | `up` when close > SMA200 (SMA50) of closes up to *t* | `src/core/regimes/detectors.py` |
| | `channel100` | `up` when close ≥ the midpoint of the 100-session high-low range up to *t* | |
| | `swing5` | a swing high (low) beats the 5 bars before it and is not beaten by the 5 after; confirmed 5 sessions later. `up` when the latest swing high and low are both above the previous ones, `down` when both below; mixed (or a tie) keeps the previous state (Q10); `null` until two of each | |
| | `volatility` | sd (ddof 1) of the last 20 close-to-close returns × √252, `high` above its median over the trailing 252 sessions (never the full sample), else `low` | |

Definitions (`src/core/regimes/definition.py`) hold parameters only; the default hashes are
pinned in `tests/unit/core/regimes/test_definition.py`. A changed parameter is a new version
(`build_regime_calendar(definition_overrides={"detector": {"sma200": {"window": 150}}})`).
The default detector definition is **version 2**, the five-detector panel (`1928ce24…`).
Detector version 1 (`sma200` alone, `7e31564b…`) is reached by switching the phase 3 rules
off: `{"detector": {"sma50": null, "channel100": null, "swing5": null, "volatility": null}}`
(a `null` rule is left out of the definition, its hash and the rows, so v1 rows keep one key).

Stored SPY versions (`firstrate-etf`). Without `version`, `get_regime_labels` reads the
default definition's calendar, which is v2 for ground truth since the 0.2 default; a database
holding only v1 answers `no_calendar` until `build_regime_calendar()` is run once. Pass
`version=1` to read v1. A new version freezes the volatility median over the catalog **as
it is when the version is created**, so compare a new version's `frozen_stats` and range with
the version it replaces before comparing labels.

| Label set | Version | Definition | Note |
|---|---|---|---|
| `ground_truth` | 1 | `ranging_threshold` 0.3 (hash `5fc1c016…`) | phase 1; ranging on 70% of sessions. Extend or verify it with `definition_overrides={"ground_truth": {"ranging_threshold": 0.3}}` |
| `ground_truth` | 2 | default, `ranging_threshold` 0.2 (hash `45e4389e…`) | phase 2 on (design.md Q14). Built 2026-11-27 from the unchanged catalog: frozen median (0.13723) and range checked equal to v1's |
| `detector` | 1 | `sma200` only (hash `7e31564b…`) | phase 1; extend or verify it with the v1 override above |
| `detector` | 2 | default, the five-detector panel (hash `1928ce24…`) | phase 3, built 2026-11-29 at `34798e4`, 6,622 rows |

Stored ES and NQ versions (`firstrate-futures`, tasks.md 1b, built 2026-11-27). Each futures
root is its own reference with its own versions and frozen median; SPY labels are never
reused for them. Both are v1 of the **same default definitions as SPY v2** (ground truth
`45e4389e…`, detector `sma200`), over 2008-01-02 → 2026-05-01 (4,623 sessions):

| Reference | Ground truth v1 frozen median | Detector v1 |
|---|---|---|
| ES | 0.13518 | `sma200`, labels from 2009-01-29 |
| NQ | 0.16927 | `sma200`, labels from 2009-01-29 |

Each futures root, QQQ and IWM also has **detector v2** (the panel, `1928ce24…`), built
2026-11-29 at `34798e4` beside its v1, which a v1-override build verifies `up_to_date`.

## Rules

- **Append-only.** Detector rows never change. A ground-truth value goes `null` → value once,
  when the future it needs has printed, stamped with the build that set it. Nothing is
  deleted. Enforced by DB triggers, not just the repository.
- **Fingerprints.** Each row stores the hash of its session's OHLC. A build over the stored
  range refuses `reference_bars_changed` if a bar changed, or a session disappeared or
  appeared; `new_revision=true, revision_reason="reference_bars_changed"` relabels as a new
  input revision and leaves the old version alone. A re-cut median is `median_recut`.
- **Snapshots.** `get_regime_labels(as_of_build=n)` hides rows inserted and values set after
  build *n*, and reports build *n*'s `data_end` from `regime_calendar_builds`.
- **Hindsight never trades.** Only the files named in
  `tests/unit/governance/test_regime_ground_truth_boundary.py` may import
  `src.core.regimes.ground_truth` or call `ground_truth_labels`. Ground-truth output carries
  `hindsight: true` and `stamp: "hindsight, not tradeable"`.

## SPY data

`firstrate-etf` SPY daily bars (2000-01-03 → 2026-05-01, 6,622 sessions) are **not adjusted
for dividends** (closes match the raw prints, e.g. 222.95 on 2020-03-23), and SPY has had no
split, so there is no split adjustment to check. Close-to-close returns therefore exclude
dividends; the phase 2 benchmark return does too (design.md section 5.6).

## QQQ data

`firstrate-etf` QQQ daily bars run 2000-02-28 → 2026-05-01 (6,585 sessions, stamped like
SPY's). QQQ ground truth v1 and detector v1 (built 2026-11-27) are the default definitions,
the same hashes as SPY ground truth v2 and detector v1 (ER < 0.2, 3 / 6 / 12 × ATR20), with
QQQ's own frozen volatility median 0.1778 (SPY 0.1372). Detector labels start 2001-03-27.
Legs (up / down, median sessions): minor 98 / 99, 22; intermediate 37 / 38, 76; major 8 / 9,
289. Ranging share 47.9%.

## IWM data

`firstrate-etf` IWM daily bars run 2000-05-30 → 2026-05-01 (6,520 sessions, stamped like
SPY's). Unlike SPY and QQQ (2 dp), they are priced to **3 dp** (TQQQ 4 dp). IWM ground truth
v1 and detector v1 (built 2026-11-27, phase 2c, at `59250c6`; a second build is
`up_to_date`) are the default definitions, the SPY v2 / v1 hashes, with IWM's own frozen
volatility median 0.19065. Detector labels start 2001-06-27. Legs (up / down, median
sessions): minor 105 / 105, 23; intermediate 36 / 37, 77; major 8 / 9, 284. Ranging share
50.9%.

**Broken run, ignore it:** `5cbfad52-2985-442e-b6a3-d85836d93a63` (Bollinger Reversal on
IWM, 2001-06-27 → 2026-05-01, strategies `028db77`). That strategy version rounded equity
bracket prices to 2 dp, so Nautilus rejected both exits ("Invalid trigger price precision
... was 2 when IWM.ARCA price precision is 3") and its one entry stayed open for 25 years.
It stays in the append-only DB. Strategies `fecc728` snaps brackets to the instrument's
tick; the IWM baseline is `2ad76f56` (tasks.md 2c.4).

## Futures data (ES, NQ)

`firstrate-futures` holds FirstRate's **back-adjusted continuous** series only (no
per-contract bars). Per the vendor (firstratedata.com FAQ and price-adjustment pages, read
2026-11-27): rolls happen on a fixed date per ticker set from historical volume changeover
(ES/NQ about 7-10 days before expiry); the adjustment is **ratio**, one factor per roll
(incoming ÷ outgoing settle on the last day both settled), compounded backwards so the latest
contract is unadjusted. A daily bar is the CME trading day (18:00 → 17:00 New York) and its
close is the **official settlement**, not the 16:00 or 17:00 last trade (checked: it matches
neither hourly close). Ratio adjustment keeps percent returns, ATR-relative legs and realised
volatility the same across rolls and never goes negative (min close ES 648.97, NQ 1,183.70);
the roll windows show no gaps (median |open ÷ previous close − 1| 4 bp vs 5 bp elsewhere for ES).

On the same 2008 → 2026 window, futures legs are fewer and longer than SPY's at the minor
scale (ES 68 / 69 legs vs SPY 87 / 88): a Globex bar's range includes the overnight session,
so ATR20 is about 2.5× the median daily move against 2.2× for SPY, and k × ATR20 is a wider
threshold in return terms.

## Session dates

`src/core/regimes/sessions.py` maps each daily bar's stamp to its session date. One
convention per series, read on the New York wall clock (so DST moves only the UTC hour):

- 00:00 New York: the session date itself. FirstRate ETF **and futures** daily bars are
  stamped this way.
- 17:00 New York: the importers' session stamp (the end of the previous trading day), so the
  bar belongs to the next calendar day (`D-1 17:00` → `D`; a Sunday stamp → Monday). No
  futures series uses it today. It is not the exchange open: Globex opens ES/NQ at 18:00
  New York, and an 18:00 stamp is refused. A Friday or Saturday 17:00 has no session and is refused; a
  holiday has no bar, so no date. A 00:00 stamp on a Saturday or Sunday is refused too.

FX has no regime calendar: its daily bars are `MID` (the calendar reads `1-DAY-LAST`), and
the FX importer keeps out-of-session weekend bars, which this guard refuses by design. FX
trade days use their own rule, `src/services/fx/sessions.py`.

Any other stamp, or a series mixing both, is refused with `unsupported_session_stamp`,
never keyed by its UTC date.

## Tools

`build_regime_calendar(benchmark_symbol="SPY", catalog="firstrate-etf", ...)` and
`get_regime_labels(..., label_set="detector"|"ground_truth", start, end, version,
as_of_build, limit)`; `src/mcp_server/tools/regimes.py`. Without `version`, reads use the
newest revision of the **default** definition, never an override's version; pass `version`
to read a declared robustness check. `revision_reason="median_recut"` revises ground truth
only. Tool code: `src/mcp_server/tools/regimes.py`, glue in
`src/mcp_server/analysis/regime_calendar.py`.

## Detector scorecard (phase 3): `get_regime_scorecard`

Code: core `src/core/regimes/scorecard.py`; computed and stored by `build_regime_calendar`
(`src/mcp_server/analysis/regime_calendar.py`) as a `regime_reports` row with `kind =
scorecard` (`hindsight: true`, `label_set` NULL: both are read), naming both versions and
builds and their `labels_hash`. It is stored whenever either version changes, or when the
version pair has no card at the current `scorecard_version` (2) graded at both versions' current builds; `get_regime_scorecard`
(default: each label set's default-definition version) returns the newest current card and
refuses `no_scorecard` with a fix otherwise; `stale: true` (with a note) means a version has
moved past the build the card graded. `export_results` files profiles only (`not_a_profile`
for a scorecard id). A rerun pinned to detector v1 reproduces a phase 2 report's numbers but
records `calendar_version` as an override (D20). Each trend detector's **lag-1** label (the
previous session's, design.md D11) is graded against each wave scale:

- **agreement**: share of days with both labels on which they match;
- **median lag**: sessions from a ground-truth turning point (the extreme, the old leg's last
  day) to the detector's flip into the new direction, over the flips found; a flip inside the
  previous leg is early (negative);
- **missed flips**: turns where the detector stays in the old direction through the new leg;
  **held**: turns where it already showed the new direction through the whole previous leg
  (no flip, so neither a lag nor a miss);
- **flips per year**: label changes per 252 labelled sessions (the ground truth's own rate per
  scale is beside it); `volatility` against the ground-truth volatility level, agreement only.

SPY (ground truth v2 × detector v2, card `931194e9`; minor / intermediate / major):

| Detector | Flips/yr | Agreement | Median lag | Missed / turns |
|---|---|---|---|---|
| `sma200` | 6.5 | 0.65 / 0.71 / 0.80 | 11 / 20.5 / 21.5 | 81/229 · 17/74 · 0/16 |
| `sma50` | 17.4 | 0.69 / 0.77 / 0.74 | 8 / 10 / 8.5 | 34/229 · 1/74 · 0/16 |
| `channel100` | 10.8 | 0.66 / 0.74 / 0.79 | 12 / 14 / 15 | 72/229 · 11/74 · 0/16 |
| `swing5` | 5.2 | 0.54 / 0.61 / 0.65 | 0.5 / 25 / 27 | 79/229 · 15/74 · 1/16 |

Ground truth flips 9.1 / 2.9 / 0.6 a year; `volatility` agreement 0.68. QQQ, IWM, ES and NQ
cards: tasks.md 3.4.

## Attribution (phase 2): `run_regime_attribution`

Code: core `src/core/regimes/attribution.py` (daily view), `bootstrap.py` (intervals and the
stop-rule outcome), `trade_view.py` (trade view, alignment, correlation); glue
`src/mcp_server/analysis/regime_reports.py`; vault files `regime_export.py`. It computes no
labels: it reads one calendar version as of one build and the reference's closes (benchmark
only).

- **Inputs.** Runs with a stored `mark_to_market` curve (else `curve_missing`), their trades,
  the version's rows as of the build (`as_of_build`, default current; rows inserted and values
  set later are hidden, and that build's `data_end` bounds the as-of lookup).
- **Daily P&L.** `E(d) − E(d−1)`, the first day from initial capital, one point per UTC date.
  Every family's rows plus `unlabelled` sum to the last equity point minus initial capital;
  when a position is open at the end the report says how far that is from `final_balance`.
- **Alignment.** Ground truth: the label dated exactly *d*, lag 0, any `lag_days` refused
  (`lag_not_allowed`). Detector: the label of the *k*-th session strictly before *d*
  (`lag_days`, default 1; 0 = on or before *d*), weekends carry the earlier label, a day past
  `data_end` is `unlabelled`.
- **Families.** Ground truth: `leg_minor`, `leg_intermediate`, `leg_major` (up / down),
  `ranging` (ranging / not_ranging), `volatility` (high / low) and `cross`: the scale with the
  widest |up − down| annualised return × volatility (scale and gaps recorded). Detector
  version 2 (phase 3): each trend detector × `volatility`, `sma200/volatility`,
  `sma50/volatility`, `channel100/volatility`, `swing5/volatility`, buckets `up/high`,
  `up/low`, `down/high`, `down/low` (a day missing either label is unlabelled; the
  with/counter-trend split reads the trend half). Detector version 1: `sma200` (up / down),
  so phase 2 reports rerun as they were.
- **Per bucket.** Days, time share (of labelled days), P&L and share, mean daily return,
  annualised return (×252) and volatility (×√252), Sharpe, worst day, 90% interval, exposure
  (position carried in from the previous close, or a round trip inside the day), the
  reference's annualised return on the same days, drift (that return × the side held, +1 /
  −1 / 0, **not scaled by position size**), trades entered, `insufficient` (< `min_days` 60
  days or < `min_trades` 20 trades).
- **Position-scaled drift (phase 2b, opt-in).** `drift_scaling="position"` multiplies each
  day's reference return by the position actually carried in, `Σ sign × quantity ×
  close(d−1) / E(d−1)`, and adds `mean_position_weight` (+0.10 = long 10% of equity, flat
  days 0). `quantity` is the stored trade's, the peak size of a position scaled in or out,
  which overweights its smaller days. Only the drift columns change. A default call stores exactly the phase 2 payload
  (no `drift_scaling` key; a golden digest in `tests/unit/core/regimes/test_attribution.py`
  pins it, and the six stored phase 2 reports rerun byte for byte). The run must trade the
  reference itself, unlevered (`drift_scaling_unavailable` otherwise): the reference's `catalog_instruments` row, in the
  calendar's catalog and in the run's own, must be ETF, STOCK or CRYPTO with multiplier 1 or
  none and a USD (or no) quote currency. Futures, FX, instruments without a row and runs not
  read from a catalog (their own record cannot be checked) are refused, whatever the catalog
  is called. **Reading it:** for a strategy that trades the reference,
  carried notional × the reference's move *is* its close-to-close P&L, so position-scaled
  drift ≈ the bucket's return and `excess_vs_drift` ≈ 0 (fills and costs only) by
  construction. It shows that a bucket's P&L is the exposure held there; it cannot show
  timing skill inside a bucket. The ±1 drift overstates a 10%-of-equity strategy's drift
  about tenfold.
- **Intervals.** Stationary bootstrap (Politis and Romano) of the run's whole daily timeline:
  1,000 resamples (`bootstrap_samples`), geometric blocks of mean 10 sessions, uniform starts,
  circular wrap, `seed` 0. Blocks are cut before a bucket is picked, so every day has the same
  inclusion probability and no block joins two separate spells except through the wrap. Mean
  10: regime spells and volatility cluster over days to weeks; ten sessions is the spec's block
  size, and geometric lengths keep the resampled series stationary. Each bucket gets a
  percentile interval on its mean daily return (a resample missing the bucket is redrawn and
  counted), and each regime-conditional difference (a two-bucket family's first minus second;
  for `cross`, each leg's high − low and each volatility's up − down) an interval from the
  same resamples.
- **Outcome per family** (the stop rule, design.md 5.4): `strong_dependence` when one
  sufficient bucket's interval is entirely below zero and another's entirely above;
  `no_dependence` with ≥ 2 sufficient buckets otherwise; `insufficient_evidence` with < 2.
  The difference intervals are reported beside it; they do not change the outcome.
- **Stop-rule verdict (phase 2c, opt-in).** `report_version=2` adds each ground-truth run's
  `stop_rule`: `dependence` when any single family (the three leg scales, ranging,
  volatility) is `strong_dependence`, else `insufficient_evidence` when any is, else
  `no_dependence`. `cross` keeps its rows and outcome but gets `exploratory: true` and never
  counts (design.md Q16, Allay 2026-11-27); the vault note says so on the cross heading and
  prints the verdict line. A default call (version 1) stores exactly the phase 2 payload,
  with no `report_version` key. Like `drift_scaling`, it is recorded in `params`, not as an
  override.
- **Descriptive extras** (no verdict reads them in phase 2; the fixed verdicts are phase 4):
  trade view (closed trades by entry-day label, open counted apart), with / counter-trend /
  unclassified split for trend families, and for 2+ runs Pearson correlation on shared days,
  overall and per bucket (`null` + `insufficient` under `min_days`).
- **Stored and exported.** One `regime_reports` row per call, with `calendar_version_ids`
  (version and build), `labels_hash`, every parameter and the non-default ones under
  `overrides` (`label_set` and `as_of_build` are selectors, and `drift_scaling` moves no
  label, bucket or interval, so none of the three is an override).
  `export_results(slug, regime_report=<id>)` writes `<slug>.regime.json` and `.regime.md`;
  ground truth carries `hindsight: true` and the stamp.

The phase 2 baseline profiles and the stop-rule reading are recorded in `tasks.md`
(2.12-2.13, 2b, 2c). Final reading (ground truth, `report_version=2`; S
`strong_dependence`, N `no_dependence`, I `insufficient_evidence`; `cross` exploratory, not in
the verdict; `sma200` lag 1):

| Baseline | minor | interm. | major | ranging | vol | cross | sma200 | Verdict | High − low vol, bp/day [90%] |
|---|---|---|---|---|---|---|---|---|---|
| SMA short-only SPY 2015-25 `8a12e455` | S | S | N | N | N | I | I | dependence | +0.0 [−0.5, +0.5] |
| SMA long-only SPY 2015-25 `b9ead99e` | I | I | S | S | S | I | I | dependence | −1.4 [−1.8, −0.9] |
| SMA long-only SPY 2001-25 `e398e7d9` | S | S | S | S | S | S | N | dependence | −1.0 [−1.3, −0.8] |
| Bollinger SPY 2015-25 `c4c9c098` | N | N | N | N | N | N | N | no dependence | +2.5 [+0.6, +4.5] |
| Bollinger SPY 2001-25 `614f5d10` | N | N | N | N | N | S | N | no dependence | +1.4 [+0.4, +2.4] |
| Bollinger QQQ 2001-25 `0fb0d72f` | N | N | N | N | N | S | N | no dependence | −0.1 [−1.2, +1.0] |
| Bollinger IWM 2001-25 `2ad76f56` | N | N | N | N | N | N | N | no dependence | −0.15 [−1.2, +0.8] |

The stop rule did not fire (trend baselines; partly circular). The Bollinger volatility
effect holds on SPY only. Allay's GO for phases 3-6: 2026-11-27 7:31 PM ET.

**Known case (phase 3 exit check, tasks.md 3.7).** Buy-and-hold SPY 2001-2025 (`b1937b7c`,
profile `680e3d0b`, detector v2, lag 1): within each trend direction the High bucket is more
volatile than the Low one for every detector (e.g. `sma200` up 0.145 vs 0.118, down 0.324 vs
0.205). `down/low` beats `up/high` for every detector but `swing5`, at any lag; whether the
spec's "both High buckets above both Low buckets" asks for that too was decided as no
(design.md Q17, D19): the strict reading fails even with same-day labels, so it cannot detect
misaligned dates, and the per-direction reading is the gate.

## Verdicts (phase 4): `run_regime_attribution(report_version=3)`

Code: core `src/core/regimes/verdicts.py` (rules, Holm, panel, ground truth vs detectors),
`trade_view.py` (expectancy intervals, reconciliation, direction test); glue
`src/mcp_server/analysis/regime_verdicts.py`. Opt-in, so version 1 and 2 reports reproduce.
Full rules: design.md 5.8, D21-D26.

- **Trade view.** Closed trades by the label in force on the entry day (same lag rule),
  `unlabelled` row, open trades apart; each row and alignment group gets a 90% i.i.d.
  expectancy interval (the robustness module's BCa helper) and `insufficient` (< `min_trades`).
  `trades.reconciliation`: Σ closed (incl. `unlabelled`) = `total_trades` and closed + open =
  trade rows (`reconciles: null` when the run has no stored metrics); a mismatch adds a note.
- **Rules per family** (sufficient buckets only; `cross` is exploratory and gets none):
  `reliable_loss_bucket`, `no_regime_harm`, `fragile_concentration` (> 70% of a positive
  total P&L on < 30% of days), `differences_are_noise`, `direction_gate_candidate` (with- vs
  counter-trend, ≥ `min_trades` each, 90% expectancy intervals apart), `drift_not_edge`
  (a profitable bucket's return ≤ the run's mean position weight × its benchmark return,
  Q15; `unavailable` with the reason when 5.6b's eligibility fails).
- **Holm.** Every verdict `raw` and `holm`: step-down over each sufficient bucket's mean
  (stationary-bootstrap p-value) and each trend family's direction-gate difference, per run
  and label set, family-wise alpha 0.10. Holm-significant needs the raw rule too, and Holm
  only withholds: an unconfirmed raw dependence is `insufficient_evidence` under Holm, and
  `no_regime_harm` needs no raw loss bucket.
- **Leads.** Paired differences that exclude zero and the `cross` are listed with
  `exploratory: true`, never in a verdict (the SPY-only Bollinger volatility effect, D22).
- **Panel** (detector reports): one row per trend definition; a verdict (code + bucket)
  under ≥ 3 of the 4 `holds_across_definitions`, else `definition_dependent`.
- **Ground truth vs detectors.** A ground-truth version 3 call with `detector_report=<id>`
  (same runs, reference, catalog, `min_days`, `min_trades`, `bootstrap_samples`, `seed`; not
  a robustness check) reads the stored scorecard of the version pair: `regime_irrelevant`,
  `regime_detectable` (a detector rated well, agreement ≥ 0.70 and ≤ 25% missed flips at the
  dependent scale, shows dependence), `detected_too_late` (every detector family
  `no_dependence`), else `insufficient_evidence` or `unmatched`.

Baseline readings: tasks.md 4.5.

## Several runs (phase 5): `run_regime_attribution(report_version=4)`

Code: core `src/core/regimes/attribution.py` (`shared_returns`, `run_correlations`,
`equal_risk_weights`, `multi_run`) and `verdicts.py` (`uncovered_regimes`); glue
`src/mcp_server/analysis/regime_multi_run.py`. Opt-in, so versions 1-3 reproduce; per run, a
version 4 report is version 3. Full shape: design.md section 6, D27-D30.

- **Correlation** (every version, 2+ runs): Pearson of daily returns on shared days, overall
  and per bucket (`null` + `insufficient` under `min_days`; `null` for a run that never
  moved). The matrix is `src/core/robustness/portfolio.py`'s `correlation`, rounded to 4.
- **Equal-risk combination** (`multi_run.combination`): constant weights ∝ 1 / sd (ddof 1) of
  each run's daily returns over the full shared window (hindsight, stated in
  `weights_note`), daily rebalanced; whole-window metrics and contributions from
  `portfolio.evaluate`. Profiled per deciding family like a run (interval, p-value, outcome,
  differences; no dollar, exposure or drift columns, no `cross`); a bucket is insufficient
  under `min_days` shared days or `min_trades` trades entered by all runs together. A zero-
  volatility run leaves it `null` (`insufficient: true`, `reason: "zero_volatility"`,
  `zero_volatility_runs`); fewer than two shared days, `too_few_shared_days`.
- **`uncovered_regime`** (`multi_run.verdicts`, raw and Holm): two or more runs each have a
  `reliable_loss_bucket` in the same family and bucket. `loss_buckets` lists every bucket a
  run loses reliably in, with the combination's row there (`reliable_loss`, **raw,
  uncorrected**: the combination gets no Holm correction; the vault note says so).
- **Vault note**: a "Several runs (phase 5)" section with the correlation tables, the weights
  and the combination's families, `uncovered_regime` and the loss buckets.

Baseline readings: tasks.md 5.4.

## Filter test (phase 6): `run_regime_filter_test`

Code: core `src/core/regimes/filter_test.py` (pure; never imports ground truth); glue
`src/mcp_server/analysis/regime_filter.py` (detector versions only; named forbidden in the
boundary test, so it can never be permitted). Full rules: design.md section 7, D31-D36.

- **Labels.** Detector only: `label_set="ground_truth"` is refused (`ground_truth_refused`)
  before anything is read.
- **Bucket.** `family` is a detector family of the calendar (`sma200/volatility`); `bucket`
  one of its buckets (`down/high`: the days labelled so, lag 1 by default) or, for a trend
  family, `counter_trend` / `with_trend`: the days a position is held from a trade entered
  against / with the trend at entry (the phase 4 direction test's alignment).
- **Test.** The family's labelled run days split in half by date (first `n // 2`). The first
  half must confirm the bucket: stationary-bootstrap 90% interval entirely below zero, with
  `min_days` days and `min_trades` trades; else the reading is filed with `status:
  bucket_not_confirmed` and refused with that code, no baseline. Then the second half's bucket
  days ×0.5 (`half`) or ×0 (`off`) vs 1,000 seeded random versions scaling exactly as many
  days in non-overlapping runs of the first half's median spell length (rounded half up, min
  1; only the last run shorter). Pass: filtered Sharpe and max drawdown both strictly above
  the random versions' 95th percentile.
- **Status.** `fail`, `candidate` (a pass) or `rule`: a stored pass of the same strategy,
  family, bucket, mode, lag, catalog, detector definition and overrides (the reference
  aside) on another instrument or a non-overlapping second half is on record
  (`corroborated_by`). A bucket with no second-half day is filed and refused
  `nothing_to_filter`. `validation_only=true` adds
  `label: "no qualifying bucket, run for validation only"`, is never promoted and never
  corroborates.
- **Stored.** `regime_reports` row `kind = filter_test`, `hindsight: false`, with `limits`
  (design.md 7: no commission, intraday path or entry interaction; a pass still needs an
  engine run with the gate built in, counted as trials). `export_results(regime_report=<id>)`
  writes its vault note.

Phase 4 found no qualifying bucket; the 6.4 validation runs (SPY and QQQ 2001, the `sma200`
direction gate's `counter_trend` days) are both `bucket_not_confirmed`: tasks.md 6.4.

## Known limitations

- **SPY Bollinger 2001 reference run predates tick-size snapping.** `614f5d10` (the Bollinger
  SPY 2001-25 baseline above, also the SPY case of the 6.4 filter-test validation and pinned
  as `SPY_2001` in `tests/integration/mcp_server/test_regime_filter_test.py`) was run before
  the instrument tick-size work. Re-running its config on main at `3bd6971` gives +16.67% vs
  the stored +16.40%, with 241 trades in both, Sharpe 0.1648 vs 0.1625 and max drawdown
  −14.28% vs −14.33%. All verdicts are unchanged, and the stored reports still reproduce
  exactly from the stored run. The difference traces to strategies PR #9 (`42215fe`, snap
  bracket prices to the tick), part of the tick-size work alongside ntrader #90. The USD
  equity re-pad (ntrader #96) has no measurable effect: 2015 runs before and after it are
  identical. Refreshing the reference run (and the reports and test that pin it) is a pending
  follow-up.
