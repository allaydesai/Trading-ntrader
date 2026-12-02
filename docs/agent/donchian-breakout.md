# donchian_breakout: rules, defaults, smoke runs

A daily Donchian channel breakout with a close-checked ATR stop (Turtle system 2 defaults),
one strategy for stocks, ETFs, futures, spot FX and spot crypto. The code and its rule tests
live in the private strategies submodule (`src/core/strategies/custom/donchian_breakout.py`,
parameters `DonchianBreakoutParameters` in `models.py`). The design and its rulings are the
OpenSpec change `openspec/changes/archive/2026-12-01-add-donchian-breakout/` (D1-D10); the
live spec is `openspec/specs/donchian-breakout-strategy/spec.md`.

## Rules

- **Entry, when flat:** long on a close above the highest high of the `entry_lookback` bars
  *before* the signal bar; short on a close below their lowest low, only with `allow_short`
  on. The signal bar's own high/low is not in its channel (unlike Nautilus'
  `DonchianChannel`). No order until both the channel and the ATR are full.
- **Exit:** a long closes on a close below the lowest low of the prior `exit_lookback` bars,
  or at/through its stop; a short mirrors both. A bar that closes a position does not also
  open one (D7). A reversal is not guaranteed on the next bar: that bar's entry channel
  includes the exit bar, so it must close beyond the exit bar's extreme as well.
- **Stop (D4):** `stop_atr_mult x ATR(atr_period)` from the entry close, read on the entry
  bar and fixed. It sits on the instrument's tick (a long's stop is a SELL price and snaps
  up, a short's is a BUY price and snaps down) and is **checked against each close**; no stop
  order rests at the venue. An intrabar breach that recovers by the close is not stopped out,
  and a close far past the stop loses more than `max_risk_pct`.
- **Execution (D3, Allay's ruling of 2026-11-26):** every order is a MARKET order sent from
  `on_bar`, which NTrader's default fill model fills at the signal bar's close, a proxy for
  entering just before the close. Never run it with `backtest.fill_model: gap_aware` (that
  moves every fill to the next open). The vault's G0 "next bar" wording is waived for it.
- **Sizing (D6):** `max_risk_pct` of `portfolio_value` over the snapped stop distance through
  `_sizing.risk_quantity`, then capped at `max_position_pct` of `portfolio_value` in USD
  notional. Units: whole shares (0 = no order), whole contracts (0 = no order), whole FX base
  units priced in USD, fractional coins on the 1e-8 increment capped at free cash and 0
  under Kraken's minimum. `contracts` (futures) or `units` (FX, crypto; `--contracts`,
  `--units` on the CLI) trade exactly that size. `portfolio_value` is static, not
  compounding.
- **Spot crypto never shorts:** with `allow_short` on, a short breakout is skipped and logged
  once; it is never sent to be denied `CRYPTO_SPOT_NO_SHORT`. The skip count reported on stop
  counts flat bars closing under the channel, so one breakdown can count several times.
- **Lifecycle hooks place no orders:** a run that ends in a position leaves it open.

## Parameters and defaults (D8)

| Parameter | Default | Notes |
|---|---|---|
| `entry_lookback` | 55 | 2-500 |
| `exit_lookback` | 20 | 1-500, must be `< entry_lookback` (validation names both) |
| `atr_period` | 20 | |
| `stop_atr_mult` | 2 | |
| `max_risk_pct` | 1 | % of `portfolio_value` lost at the stop level |
| `max_position_pct` | 100 | notional cap, % of `portfolio_value` |
| `allow_short` | false | on for futures and FX studies (D2); ignored on spot crypto |
| `portfolio_value` | 1,000,000 | USD; match `backtest.initial_capital` |
| `contracts` / `units` | unset | fixed size instead of risk sizing |

## Configs

| Config | Lead | Catalog | `allow_short` |
|---|---|---|---|
| `configs/donchian_breakout.yaml` | AAPL (`--symbol SPY` etc.) | `firstrate-stocks` / `firstrate-etf` | false |
| `configs/donchian_futures.yaml` | CL (`--symbol ES` etc.) | `firstrate-futures` | true |
| `configs/donchian_fx.yaml` | EURUSD (`--symbol USDJPY` etc.) | `firstrate-fx` | true |
| `configs/donchian_crypto.yaml` | BTC (`--symbol ETH`, `SOL`) | `firstrate-crypto` | false |

A YAML-mode run is labelled `donchianbreakout` (the class name, as every config-mode run is
labelled by its class); `backtest run --strategy donchian_breakout` and the research server
label it `donchian_breakout`.

## Smoke runs (task 3.3, 2026-12-01)

Defaults, `--no-persist`, daily bars, USD 1,000,000, submodule at `d0d6d6d` (strategies PR #11
head; same tree as its merge commit `6e33f47`). Each completed with no denied or rejected order, every order a MARKET order. Each took
under 1 s of engine time (about 3 s wall clock and 375 MB RSS for the whole CLI process).

| Market | Command | Window | Trades | Long / short entries | Sizes seen | Return |
|---|---|---|---|---|---|---|
| AAPL | `backtest run configs/donchian_breakout.yaml --catalog firstrate-stocks` | 2010-2021 | 26 | 27 / 0 | whole shares (1,811-36,791) | +57.08% |
| SPY | `... donchian_breakout.yaml --catalog firstrate-etf --symbol SPY` | 2010-2021 | 34 | 35 / 0 | whole shares (662-4,444) | +13.22% |
| CL | `backtest run configs/donchian_futures.yaml --catalog firstrate-futures` | 2010-2021 | 48 | 28 / 20 | 1-5 contracts | +4.17% |
| EURUSD | `backtest run configs/donchian_fx.yaml --catalog firstrate-fx` | 2010-2021 | 50 | 23 / 27 | whole EUR units (300,210-913,759) | +0.90% |
| BTC | `backtest run configs/donchian_crypto.yaml --catalog firstrate-crypto` | 2014-2021 | 20 | 20 / 0 | fractional BTC (1.777-1,196.602) | +92.26% |

Sizes are order quantities (a large order can fill in several chunks against the modelled
spread). Trade counts are closed round trips; an entry count one higher means a position was still
open at the end. These are smoke checks of wiring and units, not study results: no costs
stress, no out-of-sample window, no gates. The studies are tasks 4.x and 5.x of the change.

## Tests

- Rule, sizing, tick-snap, registry and per-asset engine tests: the submodule's
  `tests/test_donchian_breakout_*.py` (`uv run pytest src/core/strategies/custom/tests
  -k donchian --forked`).
- NTrader: `tests/integration/core/test_donchian_breakout_engine.py` runs the strategy
  through the `BacktestOrchestrator`'s production venues on real daily excerpts
  (`tests/fixtures/donchian_breakout/`, EURUSD from `tests/fixtures/firstrate_fx/strategies/`):
  every order a MARKET order filled on its signal bar, nothing denied, sizes in each asset
  class's unit, shorts on CL and EURUSD, none on BTC (the skip counted).
  `tests/unit/models/test_backtest_request.py::TestDonchianBreakoutConfigs` pins the four
  configs (lead, bars, D9 window, D2 shorts, default fill model, D8 defaults).
