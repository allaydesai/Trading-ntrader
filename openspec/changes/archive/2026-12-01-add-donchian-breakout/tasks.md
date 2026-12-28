# Tasks

Strategy work happens in the submodule (`src/core/strategies/custom/`, repo
`Trading-ntrader-strategies`) on a branch; its tests run from NTrader
(`uv run pytest src/core/strategies/custom/tests`). Each task starts with the failing test.

## 1. Strategy rules (submodule)

- [x] 1.1 Unit (failing first) `tests/test_donchian_breakout_params.py`: the parameter model's
      defaults (55/20/20/2/1/100/false) and its refusal of `exit_lookback >= entry_lookback`
      naming both fields; verify the test fails, then add `DonchianBreakoutParameters` to
      `models.py` and verify it passes.
- [x] 1.2 Component (failing first) `tests/test_donchian_breakout_signals.py`, driving the
      strategy with synthetic daily bars through a test engine (copy the
      `test_riptide_crypto_engine.py` harness): long breakout submits one BUY filling at the
      signal bar's close; the signal bar's own high is not in the channel; nothing before the
      channel and ATR are full; short breakout ignored with `allow_short` off and taken with it
      on. Verify failing, implement entries in `donchian_breakout.py`, verify passing.
- [x] 1.3 Component (failing first) in the same file: long and short channel exits, the
      close-checked ATR stop fixed at entry (100.00, ATR 2.00, mult 2, close 95.90 exits), no
      resting stop order ever submitted, no reversal on an exit bar, no order from
      `on_stop`/`on_dispose` with a position open. Verify failing, implement, verify passing.
- [x] 1.4 Verify the strategy registers: `uv run python -m src.cli.main strategy list` (or the
      registry test helper) shows `donchian_breakout`, and the AST lifecycle-hook scan
      `tests/unit/core/test_live_stop_path_is_inert.py` still passes.

## 2. Sizing per asset class (submodule)

- [x] 2.1 Unit (failing first) `tests/test_donchian_breakout_sizing.py`: equity risk size
      (1,000,000 x 1% / 4.00 = 2,500 shares), the `max_position_pct` cap, futures floored to
      whole contracts (0 means no order) and fixed `contracts`, FX base units priced in USD
      (EURUSD and USDJPY), crypto fractional coins capped at free cash and 0 under Kraken's
      minimum, fixed `units`. Verify failing, implement `_position_size` over
      `_sizing.risk_quantity` plus the cap, verify passing.
- [x] 2.2 Component (failing first) `tests/test_donchian_breakout_crypto.py`: on BTC/USD with
      `allow_short` on, a short breakout submits nothing, logs the disabled-shorts warning
      once, and the run has no `CRYPTO_SPOT_NO_SHORT` denial. Verify failing, implement,
      verify passing.
- [x] 2.3 Add the strategy to the submodule `README.md` table and a short section on its
      close-execution model (design D3/D4); verify `make lint` and the size-cap guard
      (`tests/unit/governance/test_size_caps.py`) pass with the submodule checked out.
      *(1.x-2.x done in Trading-ntrader-strategies PR #11, head `d0d6d6d`: 272 submodule
      tests pass from NTrader; `strategy list` shows `donchian_breakout`.)*

## 3. NTrader wiring

- [x] 3.1 Open the submodule PR, get it reviewed and merged; verify the merge commit on
      `Trading-ntrader-strategies` main.
      *(PR #11 merged 2026-12-02 as merge commit `6e33f47`, on strategies main; its tree equals
      the reviewed head `d0d6d6d`.)*
- [x] 3.2 NTrader branch: bump the submodule pin to that merge and add
      `configs/donchian_breakout.yaml` (AAPL 1-day, defaults, comments naming D3); verify
      `uv run python -m src.cli.main backtest run configs/donchian_breakout.yaml --catalog
      firstrate-stocks --no-persist` completes with trades.
      *(Pin on the #11 merge commit `6e33f47`; configs for AAPL plus futures/FX/crypto (design
      D10); the AAPL run completes with 26 trades.)*
- [x] 3.3 Smoke one run per asset class with defaults, `--no-persist`, 2010-2021 (crypto
      2014-2021): AAPL (`firstrate-stocks`), SPY (`firstrate-etf`), CL with `allow_short`
      (`firstrate-futures`), EURUSD with `allow_short` (`firstrate-fx`), BTC
      (`firstrate-crypto`); verify each completes, sizes in the right unit, and record trade
      counts in `docs/agent/donchian-breakout.md` (new, short: rules, defaults, smoke table).
- [x] 3.4 Run `make test-unit`, `make test-component`, `make lint`, `make typecheck`; open the
      NTrader PR and get it merged.
      *(Targeted unit/component/integration tests, `ruff`, CI's mypy pass; full tiers green in
      CI on NTrader PR #98, which Allay merges.)*

## 4. Studies (research server, after 3.4 is merged)

- [x] 4.1 Verify the research server sees the strategy: `list_strategies`,
      `describe_strategy("donchian_breakout")`, and `validate_config` for each lead on its
      catalog and windows (design D9).
      *(2026-12-01, research server at `31985cb` / strategies `6e33f47`: listed, described
      with the D8 defaults, all five leads valid on both windows; EURUSD data starts 2010-01-03.)*
- [x] 4.2 Create the five studies (`create_study`, design D9 windows, grid, trial budget 30,
      hypothesis stating D3 and, for SPY, the seen holdout); verify `list_studies` shows five
      with locked OOS windows.
      *(`donchian-aapl`, `-spy`, `-cl`, `-eurusd`, `-btc`; `allow_short` declared as a one-value
      axis so every sweep carries the D2 setting.)*
- [x] 4.3 Per study: submit the 21 grid trials and the in-sample buy-and-hold benchmark; verify
      every job finished (`list_jobs`) and the study ledger has 21 trials.
      *(Submitted as two sweeps per study ({20}x{10}x{2,3,4} and {55,100}x{10,20,50}x{2,3,4}),
      since the 7 pairs are not one cartesian grid; 110 jobs succeeded, 21 trials each.)*
- [x] 4.4 Per study: pick the candidate by the D9 rule, `freeze_candidate`, `run_out_of_sample`
      once, `submit_benchmark` on the OOS window; verify each study has exactly one OOS run.
      *(Done for AAPL 20/10/3, SPY 20/10/3, CL 55/20/3, BTC 20/10/2: one OOS run each.
      EURUSD was blocked by the FX freeze bug (`1-DAY-MID` refused) until PR #100 fixed it; then
      frozen as chosen (trial 9, 55/20/4, shorts on, no new trials) and run out of sample once:
      -2.5%, PF 0.61, 18 trades.)*
- [x] 4.5 Per study: cost stress (2x), neighbourhood sweep + `run_sensitivity`,
      `run_monte_carlo`, breadth on the basket for both windows, walk-forward; verify
      `get_scorecard` shows no G0-G3 row `missing` except where design Risks says why.
      *(Four frozen studies: nothing missing except BTC breadth (2 coins). Decisions: neighbourhood
      = 3x3 entry x stop at +/-20% with exit fixed (9 trials, budget 30/30; a full 3-axis cube is
      27); walk-forward over the 18-cell valid block entry {55,100} x exit {10,20,50} x stop
      {2,3,4}, rolling 6y/2y; EEM and EURGBP dropped from their baskets (not in the catalogs).
      EURUSD after its freeze: cost stress, walk-forward (same grid and windows) and OOS breadth on
      GBPUSD/USDJPY; no neighbourhood sweep (no new trials), so G2 reads the 21-trial grid
      neighbours; Monte Carlo is the pre-freeze run on the same source run. Breadth is `missing`
      for EURUSD and BTC (2 instruments).)*
  - [x] 4.5a EURUSD +/-20% neighbourhood sweep (9 trials, budget 21/30): **not run**. Allay ruled
        no new trials for EURUSD after its delayed freeze, so its G2 neighbourhood check reads the
        coarse 21-trial grid neighbours instead.
        *(Won't do (2026-12-02, Allay): EURUSD shows no edge OOS (-2.5%, Sharpe -0.26, PF 0.61,
        WFE -0.68); recommended rejected. Sweep not run; trial budget stays 21/30.)*
- [x] 4.6 Per study: `run_portfolio_backtest` for the basket view; verify a 'portfolio'
      analysis is stored (`get_analysis(kind='portfolio')`).
      *(Stored for all five; EURUSD's after PR #100 fixed FX bar reads. Pooled OOS trades: AAPL 85,
      SPY 79, CL 43, EURUSD 55, BTC 74.)*
- [x] 4.7 Optional crypto cross-check: one unattributed BTC run of the frozen parameters on
      `kraken-crypto`; record it beside the crypto row.
      *(Run `0234f594`, 2014-2021: +141.8%, Sharpe 1.24, 31 trades vs firstrate +126.3%, 1.08, 30.)*

## 5. Cross-market scorecard

- [x] 5.1 `export_results(study=...)` for each study; verify five study notes in the vault.
      *(research server vault `~/.ntrader/donchian/vault/Lab/results/donchian-*.{json,study.json,trades.csv}`;
      gates from a stand-in `System/Gates.md` there, as the real one is on Allay's Mac.)*
- [x] 5.2 Write the cross-market scorecard note (`Experiments/`, design D9 columns, D3 stated
      on every row, inconclusive where trades < 30); verify every number in it traces to a
      `get_scorecard` / `get_analysis` result, and hand the study status decisions to Allay.
      *(`~/.ntrader/donchian/vault/Experiments/donchian-cross-market-scorecard.md`. No market
      lead reached 30 OOS trades; every basket did, and the note judges on that pooled basis. Gate
      verdicts are provisional (stand-in Gates.md). Recommended, not applied: CL rejected; AAPL,
      SPY, BTC parked pending a re-score against Allay's real Gates.md. EURUSD rejected
      (2026-12-02, Allay; study status set to rejected): OOS -2.5%, Sharpe -0.26, PF 0.61,
      WFE -0.68.)*

## Workflow follow-up

- [x] Archive the change once both PRs are merged and the scorecard is filed, so
      `openspec/specs/donchian-breakout-strategy/` matches the code.
      *(Strategies PR #11 and NTrader PR #98 merged; scorecard filed. Archived by hand in the
      research PR (no OpenSpec CLI on the research server), as add-regime-attribution was in #97, with 4.5a
      open by ruling, as regime archived with 1.14/1b.4 open. 4.5a since closed as won't-do,
      2026-12-02.)*
