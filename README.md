# NTrader

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Tests](https://img.shields.io/badge/tests-1040%20passing-brightgreen.svg)](tests/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Production-grade algorithmic trading backtesting system built with Nautilus Trader.

## Overview

NTrader is a comprehensive backtesting platform designed for traders, quants, and developers who need reliable strategy testing with real market data. Built on the high-performance Nautilus Trader engine, it provides:

- **Extensible strategy framework** with example strategies and custom strategy support
- **Multi-source market data** — Interactive Brokers and Kraken cryptocurrency exchange
- **Parquet-based data catalog** for fast, efficient storage without database overhead for market data
- **PostgreSQL metadata storage** for tracking backtest history and performance metrics
- **Web dashboard** for visualizing results
- **Comprehensive CLI** for all operations

## Key Features

### Trading Strategies
- **Built-in examples:**
  - SMA Crossover (classic moving average crossover)
  - SMA Momentum (golden/death cross detection)
- **Private strategies** (submodule `src/core/strategies/custom/`): RSI mean reversion,
  Connors RSI, Apolo RSI, Bollinger reversal, Riptide pullback, and the `donchian_breakout`
  daily channel breakout with a close-checked ATR stop, which trades stocks, ETFs, futures,
  FX and crypto (`configs/donchian_*.yaml`; rules and smoke runs:
  `docs/agent/donchian-breakout.md`)
- **Custom strategy support** via `src/core/strategies/custom/` directory
- Auto-discovery of strategies using `@register_strategy` decorator

### Data Management
- **FirstRate bulk import** — multi-ticker, multi-timeframe CSV bundles into named Parquet catalogs, with dry-run preview and supplementary dividend/split data
- Single-file CSV import directly to Parquet catalog
- Interactive Brokers historical data fetching
- Kraken spot crypto data: the full OHLCVT history (`import --format kraken`) and recent spot candles (`--data-source kraken`)
- Multi-source support: FirstRate, CSV, IBKR, Kraken
- **Named catalogs** — isolate datasets (e.g. `e2e-test`, `firstrate-stocks`) under one base path
- **Data explorer** — browse imported tickers, charts, statistics, and supplementary data in the web UI
- Auto-fetch missing data when IBKR is connected
- Data inspection and gap detection commands

### Performance Analytics
- Risk metrics: Sharpe, Sortino, Calmar ratios
- Trade statistics: Win rate, profit factor, expectancy
- Maximum drawdown tracking
- Multi-format reports (text, CSV, JSON)
- Random-entry baseline on every equity run: does the entry signal beat seeded random long
  entries with the same trade count, holding periods, sizing and costs? (see
  `docs/agent/random-entry-baseline.md`)

### Web Dashboard
- Overview with key metrics
- Paginated backtest list with filtering
- Dark theme with responsive design
- HTMX-powered dynamic updates

### Research MCP Server
- Local stdio [MCP](https://modelcontextprotocol.io) server so Claude can validate, run,
  compare and file backtests from a chat (spec: `docs/product/NTrader MCP Server — Spec.md`)
- Every backtest runs in a fresh worker process on the same path as `backtest run --catalog`;
  no IBKR fetch, no fake instruments: missing data fails fast with the fix
- Research studies: a locked out-of-sample window, a counted trial budget, frozen candidates
  tested out-of-sample once, regime splits and a scorecard against the vault's gates
- Regime attribution: a stored regime calendar and detector panel, a per-run regime profile
  with fixed verdicts, multi-run combination and a filter test against random removal
  ([guide](docs/agent/regime-attribution.md))
- Paper loop: the exact `live create` / `live start` commands for a tested candidate, and a
  read-only weekly check of the session against the band its out-of-sample run sets
- Every run records its git commit, dirty state and config hash
- Built-in `buy_and_hold` benchmark for side-by-side comparison
- Never trades, never starts or stops sessions, never imports data

## Quick Start

### Prerequisites

- Python 3.11+
- PostgreSQL 16+ (for metadata storage)
- Interactive Brokers TWS/Gateway (optional, for live data)
- No Kraken account needed (crypto data comes from public Kraken endpoints)

### Installation

```bash
# Clone the repository
git clone https://github.com/allaydesai/Trading-ntrader.git
cd Trading-ntrader

# Install UV package manager (if not already installed)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Install dependencies
uv sync

# Opt in to the git pre-commit gate (ruff format, ruff check --fix, mypy) once per clone.
# Sets repo-local core.hooksPath only; undo with `make uninstall-hooks`.
make install-hooks

# Configure environment
cp .env.example .env
# Edit .env with your database credentials
```

A minimal `.env` for backtests against a local catalog needs only these keys
(placeholders — see [Configuration](#configuration) for the full list):

```bash
DATABASE_URL=postgresql://<user>:<password>@localhost:5432/<database>
CATALOG_BASE_PATH=./data/catalogs          # where `import --catalog <name>` writes
DEFAULT_CATALOG_NAME=<catalog-name>        # catalog the explorer / run form pre-selects
NAUTILUS_PATH=./data/catalogs/<catalog-name>  # catalog that `data list` and backtests read
```

> **Linux with a recent glibc (Ubuntu 26.04 / glibc 2.43):** `make` targets and the
> scripts in `scripts/` handle this for you. If you run `uv run ...` directly and hit an
> `executable stack` ImportError, see [Troubleshooting](#nautilus_trader-fails-to-import-cannot-enable-executable-stack).

### Parallel Workspaces (Superset / T3 Code / git worktrees)

`scripts/workspace/` prepares any git worktree of this repo. The paths come from git, so
the scripts behave the same under any tool:

| Script | What it does |
|---|---|
| `setup.sh` | Copies `.env`, `.env.dev`, `.env.qa`, `.claude/settings.local.json` from the main checkout (never overwrites). Symlinks `data/catalogs` and `tailwindcss`. Inits the strategies submodule, runs `uv sync --frozen`, reports whether the git pre-commit gate is enabled (it never changes git config; `make install-hooks` does), and claims a web port (8001–8099; 8000 stays with the main checkout). Idempotent. |
| `run.sh` | Serves the web UI on the claimed port (`WEB_PORT=<n>` overrides it). Refuses to start if the port is busy. |
| `teardown.sh` | Stops this worktree's server and releases its port (`--stop-only` keeps the port). |

- **Superset:** wired in `.superset/config.json`. Put personal additions in
  `.superset/config.local.json` (gitignored).
- **T3 Code:** set the project's setup script to `./scripts/workspace/setup.sh` and add a
  run action `./scripts/workspace/run.sh`.
- **Shared, not per-workspace:** Postgres and Redis, and the database schema. Setup does not run
  migrations, so run `uv run alembic upgrade head` yourself when a branch needs it.

### Database Setup

```bash
# Start PostgreSQL (using Docker)
docker run -d --name pgdb \
  -e POSTGRES_USER=ntrader \
  -e POSTGRES_PASSWORD=ntrader_dev_2025 \
  -e POSTGRES_DB=trading_ntrader \
  -p 5432:5432 \
  postgres:17

# Run database migrations
uv run alembic upgrade head
```

### Run Your First Backtest

```bash
# Import sample data
uv run python -m src.cli.main data import \
  --csv data/sample_AAPL.csv \
  --symbol AAPL \
  --venue NASDAQ

# Run a backtest
uv run python -m src.cli.main backtest run \
  --strategy sma_crossover \
  --symbol AAPL \
  --start "2024-01-02 09:30:00" \
  --end "2024-01-02 10:20:00" \
  --fast-period 5 \
  --slow-period 10
```

## CLI Commands Reference

### Strategy Commands

| Command | Description |
|---------|-------------|
| `strategy list` | List all available trading strategies |
| `strategy create --type <type> --output <file>` | Create a strategy config template |
| `strategy validate <config.yaml>` | Validate a strategy configuration |

### Import Commands (FirstRate bulk import)

The top-level `import` command ingests a FirstRate data directory (many tickers ×
many timeframes) into a **named** Parquet catalog. It also loads company profiles
and any supplementary dividend/split files it discovers alongside the bars.

| Command | Description |
|---------|-------------|
| `import --format firstrate --catalog <name> --dry-run <dir>` | Preview what would be imported (no writes) — ticker/file counts and estimated size |
| `import --format firstrate --catalog <name> --asset-class stock --timeframe daily <dir>` | Import a FirstRate directory into a named catalog |
| `import ... --timeframe daily,hourly,1min,5min <dir>` | Import multiple timeframes in one pass |
| `import ... --dividends-dir <dir> --splits-dir <dir>` | Override auto-discovery of supplementary data |
| `import --format firstrate --catalog firstrate-futures --asset-class futures <dir>` | Import FirstRate continuous futures (ES, NQ, CL, GC, ZN); see below |
| `import --format firstrate --catalog firstrate-fx --asset-class fx <dir>` | Import FirstRate spot FX (EURUSD, GBPUSD, USDJPY) as `MID` bars; see below |
| `import --format firstrate --catalog firstrate-crypto --asset-class crypto <dir>` | Import FirstRate spot crypto (BTC, ETH, SOL) as UTC `LAST` bars; see below |

Key options:

- `--format firstrate` (required) — only FirstRate is supported today
- `--catalog <name>` (required) — target catalog under `CATALOG_BASE_PATH`
- `--asset-class` — `etf` (import default) · `stock` · `futures` · `fx` · `crypto` · `index` (`--dry-run` defaults to `stock`)
- `--timeframe` — comma-separated: `daily`, `hourly`, `minute`/`1min`, `5min`, `30min` (default: all five for `etf`, `futures`, `fx` and `crypto`, `daily` otherwise)
- `--dividends-dir` / `--splits-dir` — explicit supplementary sources (auto-discovered from the source tree when omitted)
- `--dry-run` — scan and report only; writes nothing to the catalog or DB

Exit codes: `0` success · `1` partial (some bar files failed) · `2` fatal (bad path, DB not configured, missing profiles). Supplementary (dividend/split) failures are reported but never change the exit code.

**Large imports** (1-minute series, whole-catalog rebuilds): run them through `scripts/import-unit.sh -- <import arguments>`, which caps the process in a transient systemd unit (`MemoryMax=2G`, no swap, log on disk) and prints peak memory and wall time. Backup, rollback, headroom and verification steps are in the [market-data import runbook](docs/runbooks/market-data-import.md).

**Stocks and ETFs** (`--asset-class etf|stock`) are streamed too: a file is read in 250k-row
chunks and written as one Parquet part per chunk (a 4.6M-row 1-minute series is ~19 parts), so
an import stays well under 1 GB of RAM whatever the file size. Every price of a file is stored
at the widest decimal count the file carries, and a repeated timestamp keeps its last row. A
series is verified from the Parquet footers plus a few bars read back; an import that dies
half-way leaves `.import-incomplete` in the bar directory and the next run re-imports it.

> A `company_profiles.csv` must be loadable for the target catalog. The importer looks for it inside the source directory and its parent. Without it (e.g. the ETF bundle, which ships none) the import aborts with exit code 2.

**Futures** (`--asset-class futures`) need no `company_profiles.csv`: each root's identity
and contract fields come from `src/services/futures/contract_specs.yaml`, and the
`catalog_instruments` row (`ticker` = root, `nautilus_id` = `ES.CME`, `asset_class` `FUTURES`,
multiplier, tick size, currency, `contract_kind` `continuous`, `roll_rule`
`firstrate-ratio-adjusted`) is written from it. The source is a flat directory of
`{ROOT}_full_{1min|5min|30min|1hour|1day}_continuous_ratio_adjusted.txt` files; daily files'
open-interest column is dropped. Files are streamed in 250k-row chunks (one Parquet part
each), so a 6M-row 1-minute file imports in well under 1 GB of RAM, and every price of a root
is stored at one fixed precision (ES/NQ 2, CL 3, GC 1, ZN 6). The target catalog directory is
created on first use, and re-runs skip series that are already complete.

```bash
uv run python -m src.cli.main import --format firstrate --catalog firstrate-futures \
  --asset-class futures --dry-run /path/to/market-data/raw/futures
uv run python -m src.cli.main import --format firstrate --catalog firstrate-futures \
  --asset-class futures --timeframe daily,hourly /path/to/market-data/raw/futures
```

**Spot FX** (`--asset-class fx`) likewise needs no profiles: identity comes from
`src/services/fx/pair_specs.yaml`, and the `catalog_instruments` row is `ticker` `EURUSD`,
`nautilus_id` `EUR/USD.IDEALPRO`, `asset_class` `FX`, `currency` the quote, `tick_size` the IB
min tick. The source is a flat directory of `{PAIR}_full_{1min|5min|30min|1hour|1day}.txt`
files (compact `YYYYMMDD` dates, US/Eastern wall clock). Bars are `MID`
(`EUR/USD.IDEALPRO-1-HOUR-MID-EXTERNAL`), streamed like futures (the 6M-row 1-minute files
peaked at 750 MB RSS), stored at one precision per pair (EURUSD/GBPUSD 5, USDJPY 3, which also
rounds USDJPY's 2014 float noise), and daily bars are stamped at their 17:00 ET session open
(the row dated `D` opens `D-1 17:00` New York). Bars outside Sunday 17:00 to Friday 17:00 ET are
kept and reported as session-anomaly warnings (the import summary counts them under "Other
warnings", apart from "Flagged (OHLC)"). See `docs/agent/fx-backtesting.md`.

```bash
uv run python -m src.cli.main import --format firstrate --catalog firstrate-fx \
  --asset-class fx --dry-run /path/to/market-data/raw/fx
uv run python -m src.cli.main import --format firstrate --catalog firstrate-fx \
  --asset-class fx /path/to/market-data/raw/fx
```

**Spot crypto** (`--asset-class crypto`) also needs no profiles: identity comes from
`src/services/crypto/coin_specs.yaml`, and the `catalog_instruments` row is `ticker` `BTC`,
`nautilus_id` `BTC/USD.KRAKEN`, `asset_class` `CRYPTO`, `exchange` `KRAKEN`, `currency` `USD`,
`tick_size` 0.0001. The source is a flat directory of `{COIN}_full_{1min|5min|30min|1hour|1day}.txt`
files in the equity row layout but in **UTC** (FirstRate's crypto files are the one UTC series;
no DST shift is applied, and a daily row dated `D` opens at `D 00:00 UTC`). Bars are trade
prices, `LAST` (`BTC/USD.KRAKEN-1-HOUR-LAST-EXTERNAL`), streamed like futures, with prices at 4
decimals (1-minute rows with a 5th decimal are rounded half-even and counted) and volume in coins
at 8 decimals. Nothing is filled or dropped for an anomaly: zero-volume bars, gaps longer than
10 bars and the switch to whole-coin volumes (FirstRate rounds volume to whole coins from
2026-03-21) are reported as warnings. See `docs/agent/crypto-backtesting.md`.

```bash
uv run python -m src.cli.main import --format firstrate --catalog firstrate-crypto \
  --asset-class crypto --dry-run /path/to/market-data/raw/crypto
uv run python -m src.cli.main import --format firstrate --catalog firstrate-crypto \
  --asset-class crypto /path/to/market-data/raw/crypto
```

**Kraken's own history** (`--format kraken`, crypto M7) is the same-venue source: Kraken
publishes every spot pair's candles as `{ALTNAME}_{minutes}.csv` (UNIX-second bar opens, UTC,
`timestamp,open,high,low,close,volume,trades`). `kraken_ohlcvt_download` pulls only the chosen
pairs out of Kraken's ~9.5 GB split archive with HTTP range requests (no login, no API key; an
existing raw file is never overwritten), and the import writes the same `BTC/USD.KRAKEN` bars,
rounding and warnings as the FirstRate import, at 1-minute, 5-minute, 1-hour and 1-day (Kraken
has no 30-minute file; other pairs and intervals in the directory are ignored):

```bash
uv run python -m src.services.crypto.kraken_ohlcvt_download \
  --dest /path/to/market-data/raw/kraken/ohlcvt XBTUSD ETHUSD SOLUSD
uv run python -m src.cli.main import --format kraken --asset-class crypto \
  --catalog kraken-crypto /path/to/market-data/raw/kraken/ohlcvt
uv run python -m src.cli.main backtest run --symbol BTC --catalog kraken-crypto \
  --timeframe 1-day --start 2023-01-01 --end 2024-12-31 --starting-balance 100000
```

**Backtesting futures**: run `backtest run` with `--catalog firstrate-futures` (symbol `ES`,
`NQ`, `CL`, `GC` or `ZN`). Commission is the spec's per-contract rate per side, margin is the
spec's dollars per contract and an order over free margin is denied, and `sma_crossover` and
`buy_and_hold` size in whole contracts by notional (`qty x price x multiplier`), so $100k of
ES (about $350k a contract) places no order. `donchian_breakout` sizes whole contracts by
USD risk, long and short (`configs/donchian_futures.yaml`). To trade a fixed size, pass
`--contracts N`
(futures only; `sma_crossover`, or `contracts:` in a config file's `config:` section):

```bash
uv run python -m src.cli.main backtest run --symbol ES --catalog firstrate-futures \
  --timeframe 1-HOUR --start 2024-01-01 --end 2024-06-30 --starting-balance 100000 --contracts 1
```

`backtest show`, `report` and the MCP run tools lead futures runs with **return on margin**
(P&L / peak initial margin), next to the return on the underlying; `history` shows return on
margin only (`RoM +x%`; with `--sort return`, the account return it ranks by comes first).
Dollar P&L of older trades is ratio-adjusted, so compare trades by percentage. The web
dashboard shows them too: a Futures panel on the run page, a futures trades table, and `FUT`
with `RoM` in the run list. Details, limits and a sizing guide
for external strategies: `docs/agent/futures-backtesting.md`.

**Backtesting spot FX**: run `backtest run` with `--catalog firstrate-fx` and `--symbol EURUSD`
(or `EUR/USD`; also `GBPUSD`, `USDJPY`). `--timeframe 1-HOUR` loads the pair's `MID` bars. The
account is USD: P&L is converted at the exit rate, IB's 0.2 bp commission (USD 2 minimum per
order) and a modelled half-spread per side are charged in USD, margin is 3% of notional, and
`sma_crossover`/`buy_and_hold`, `riptide` and `bollinger_reversal` size in base units by USD
notional or USD risk (`configs/riptide_fx.yaml`, `configs/bollinger_fx.yaml`; other strategies
are not ported), as does `donchian_breakout`, long and short (`configs/donchian_fx.yaml`). `--units N` trades exactly N base units per entry (100,000 = 1 lot; FX only,
strategies with a `units` setting), `--spread-pips X` overrides the pair's modelled spread
(part of the run's config hash):

```bash
uv run python -m src.cli.main backtest run --symbol EUR/USD --catalog firstrate-fx \
  --timeframe 1-HOUR --start 2024-01-02 --end 2024-02-01 --starting-balance 1000000 --units 50000
```

**Backtesting spot crypto**: run `backtest run` with `--catalog firstrate-crypto` and
`--symbol BTC` (also `ETH`, `SOL`; `BTC/USD`, `BTCUSD`, `XBTUSD` and `BTC/USD.KRAKEN` name the
same coin, and an unshipped pair such as `BTC/EUR` exits 2). The account is USD, unlevered and long-only: a buy needs
its full notional in free cash and a sell must close an open long, else the order is denied
(`MARGIN_EXCEEDS_FREE_BALANCE`, `CRYPTO_SPOT_NO_SHORT`). Fills pay the Kraken Pro spot fee,
maker for a resting limit and taker otherwise, plus a modelled half-spread, in USD;
`--fee-tier N` picks the tier (1-17, default 2; part of the run's config hash) and
`--spread-bps X` overrides the coin's modelled spread. Sharpe, Sortino
and volatility annualise on 365 days. Positions are fractional coin units: `sma_crossover` and
`buy_and_hold` floor their USD budget to the coin's 1e-8 increment (USD 10,000 of BTC at 78,000
is 0.12820512 BTC) and place no order under Kraken's minimum; `riptide` and
`bollinger_reversal` size the same way by USD notional or USD risk, long-only
(`configs/riptide_crypto.yaml`, `configs/bollinger_crypto.yaml`, both on 1-day bars), as does
`donchian_breakout` (`configs/donchian_crypto.yaml`; its short breakouts are skipped; other
strategies are not ported). `--units X` trades exactly X coins
per entry: a decimal on the increment and at or above the coin's minimum (BTC 0.00006); for
example `--units 0.25`. Anything else exits 2. `backtest show`, `report`, `history`,
`compare`, the MCP `get_run`/`compare_runs`/`export_results` and the dashboard show a crypto
block: venue and fee tier, coin quantities at full precision, USD notional, maker vs taker
commission, modelled spread and the orders dropped under the minimum. See
`docs/agent/crypto-backtesting.md`:

```bash
uv run python -m src.cli.main backtest run --symbol BTC --catalog firstrate-crypto \
  --timeframe 1-day --start 2023-01-01 --end 2024-12-31 --starting-balance 100000 --fee-tier 2
uv run python -m src.cli.main backtest run --symbol ETH --catalog firstrate-crypto \
  --timeframe 1-day --start 2023-01-01 --end 2024-12-31 --starting-balance 100000 --units 0.25
uv run python -m src.cli.main backtest run configs/riptide_crypto.yaml --catalog firstrate-crypto \
  --symbol SOL
```

The research MCP's `submit_backtest`/`validate_config` take the same sizes as optional `units`
(FX whole units; crypto a decimal coin size) and `contracts` (futures), and spot crypto's
`fee_tier` (1-17) and `spread_bps` (finite, >= 0) as `--fee-tier`/`--spread-bps` take them: the
same checks and the same config hash, refused (`invalid_params`) for any other instrument and,
for now, on a study run. A cross (EURGBP) also needs its USD conversion pair (GBPUSD) in
the same catalog for the whole window, or the run is refused before it starts. On daily bars a
USDJPY stop/limit fill (and a gap-aware fill on USDJPY or a cross) converts at the previous
day's rate (1.2% of one QA trade's P&L; see the FX doc).

The account return on USD equity stays the headline; the FX figure beside it is "Closed-trade
P&L" (open positions excluded). `backtest show`, `report`, `compare`, the
MCP run tools (`asset_class: "fx"`, an `fx` object) and the dashboard (a Spot FX panel, an FX
trades table and export, `FX` in the run list) add pips, units/lots, USD notional, peak
leverage, commission vs modelled spread and a "financing not modelled" note; `history` marks
`EURUSD (fx)`. The commission is verified against IBKR's published pricing; spread and margin
values are UNVERIFIED working defaults; details in
`docs/agent/fx-backtesting.md`.

**Execution realism (opt-in).** A config file's `backtest:` section can set
`fill_model: gap_aware` (as `configs/riptide.yaml` does): stops gapped through overnight fill
at the open, as do limits already marketable there, and market orders tagged next-open (exits,
or entries sent with `src/core/next_open.py`) execute on the next bar at its open (next-open
entries snapped to the instrument's tick), so a strategy can signal on a bar's close without
trading at it. The
env var `SLIPPAGE_PER_SHARE` (default `0`) adds a fixed per-share cost to every equity fill; futures
fills never pay it. Details: `docs/agent/nautilus.md` (Fill and Fee Models).

### Data Commands

| Command | Description |
|---------|-------------|
| `data import --csv <file> --symbol <SYM> --venue <VENUE>` | Import a single CSV file to Parquet catalog |
| `data list` | List all data in the catalog at `NAUTILUS_PATH` (there is no `--catalog` option; to list a named catalog, point `NAUTILUS_PATH` at `<CATALOG_BASE_PATH>/<name>`) |
| `data list --symbol <SYM> --format table\|json\|csv` | Filter by symbol and/or choose the output format |
| `data check --symbol <SYM> [--venue <VENUE>] [--bar-type <TYPE>]` | Check data availability (also reads `NAUTILUS_PATH`; venue defaults to `NASDAQ`, bar type to `1-MINUTE-LAST`) |
| `data check --symbol <SYM> --start <date> --end <date>` | Detect data gaps |
| `data connect` | Test IBKR connection |
| `data fetch --instruments <SYM,SYM> --start <date> --end <date> [--timeframe 1-minute\|5-minute\|1-hour\|daily]` | Fetch data from IBKR |

### Backtest Commands

| Command | Description |
|---------|-------------|
| `backtest run --strategy <type> --symbol <SYM> [--data-source <src>] ...` | Run a backtest (sources: catalog, ibkr, kraken, mock) |
| `backtest run --strategy <type> --symbol <SYM> --catalog <name> ...` | Run against a named FirstRate catalog (resolves the ticker via the import DB; overrides the default `NAUTILUS_PATH`) |
| `backtest run --symbol ES --catalog firstrate-futures --contracts N ...` | Futures: trade exactly N whole contracts per entry (instead of notional sizing) |
| `backtest run --symbol EURUSD --catalog firstrate-fx [--units N] [--spread-pips X] ...` | Spot FX on `MID` bars: N base units per entry; override the modelled spread |
| `backtest run --symbol BTC --catalog firstrate-crypto [--fee-tier N] [--units X] [--spread-bps X] ...` | Spot crypto on `LAST` bars: unlevered, long-only USD account; Kraken Pro fees at tier N (default 2); fractional coin sizes, X coins per entry; spread override |
| `backtest run <config.yaml>` | Run backtest with YAML config |
| `backtest run ... [--baseline-iterations N] [--baseline-seed S] [--holdout-start DATE]` | Random-entry baseline (on by default, 1000 iterations): strategy vs random longs per variant, p-values and verdicts; `--holdout-start` splits it in-sample / out-of-sample |
| `backtest run ... --no-baseline` | Skip the random-entry baseline |
| `backtest run-multi --symbols <A,B> --catalog <name> --start <date> --end <date>` | Run ONE backtest across several ETFs from a named catalog (not persisted yet) |
| `backtest list` | List available strategies and data |
| `backtest show <run-id>` | View complete backtest details |
| `backtest compare <id1> <id2>` | Compare backtests side-by-side |
| `backtest reproduce <run-id>` | Re-run a previous backtest |
| `history` | View recent backtest executions (a **top-level** command, not under `backtest`) |
| `history --sort sharpe` | Sort by Sharpe ratio (`date` · `return` · `sharpe`); also `--limit`, `--strategy`, `--instrument`, `--status` |

### Report Commands

| Command | Description |
|---------|-------------|
| `report list` | List all saved results (`--limit`, `--strategy`, `--symbol`) |
| `report summary <result-id>` | Quick performance summary |
| `report generate --result-id <id> --format text\|csv\|json` | Generate detailed report |
| `report export-all <result-id> [--output-dir <dir>]` | Export the text, CSV and JSON reports at once |

### Catalog Commands

| Command | Description |
|---------|-------------|
| `catalog restamp-venues --catalog <name> --dry-run` | Preview moving a named catalog's bar partitions onto their IBKR-corrected venues (writes a rollback-manifest plan JSON, moves nothing) |
| `catalog restamp-venues --catalog <name>` | Apply a venue re-stamp plan (partition dirs + parquet footer metadata) |
| `catalog backfill-coverage-starts --catalog <name> [--dry-run]` | Record where each timeframe's bars begin (read from parquet file names, no re-import) for instruments imported before per-timeframe starts were stored |
| `catalog validate-fmp` | Spot-check the default named catalog's daily ETF closes against FMP's independent historical prices for 8 liquid ETFs (SPY, QQQ, IWM, GLD, XLF, TLT, VTI, ARKK), last 12 months |
| `catalog validate-fmp --catalog <name> --tickers SPY,QQQ` | Validate a specific catalog and ticker subset |
| `catalog validate-fmp --months 6 --mean-tol-pct 0.2 --max-tol-pct 2` | Override the lookback window and deviation tolerances |

> `validate-fmp` requires `FMP_API_KEY` (see Configuration below). It prints a per-ticker Rich table plus a JSON evidence file under `logs/fmp-validation/`, and exits non-zero if any ticker's mean/max deviation or matched-day coverage breaches tolerance.

### Live Trading Commands

| Command | Description |
|---------|-------------|
| `live check` | Verify the setup end to end: evaluate the paper-trading safety gate, connect to IB Gateway/TWS, verify the account the gateway actually reports, subscribe to one instrument, report the bars received, and disconnect |
| `live check --bar-type SPY.ARCA-1-MINUTE-LAST-EXTERNAL` | Check a different instrument; repeat the option for several |
| `live check --observe-seconds 0` | Skip the observation window — checks the gate, connection and account only (no bar can close in zero seconds) |
| `live check --connect-timeout 10` | Fail faster when the gateway is not listening |
| `live check --require-bars` | Also fail (exit 1) if no bar closes during the window. Only meaningful inside regular trading hours |
| `live create --name <name> --strategy sma_crossover --bar-type AAPL.NASDAQ-1-MINUTE-LAST-EXTERNAL` | Define a paper-trading session once. Its specification is validated here and **frozen for the session's whole life** |
| `live create ... --param fast_period=5 --param slow_period=20` | Override strategy parameters at creation time; repeat for several |
| `live create ... --compare-to <backtest run_id>` | Record which backtest this session is intended to be compared against |
| `live start <name-or-id>` | Run the session in the foreground until it stops, using its stored specification |
| `live start <name> --connect-timeout 60` | Give the session less time to connect and start trading before exit code 4 |
| `live reconcile <name-or-id>` | Check a session's positions and cash against IBKR on demand: read the broker's positions and cash, compare them line by line with the session's own view, print every difference, and disconnect. Changes nothing |
| `live seal <name-or-id> --starting-capital 100000.00` | End a **stopped** session permanently: compute its metrics from its trades through the backtest results path and write one run record (`run_type` `paper`) beside your backtests. Never contacts the broker |
| `live seal <name> --starting-capital 100000.00 --force` | Seal even though the session still holds open positions: each is recorded as an open trade with no exit (the shape backtests use), and the positions remain at the broker, no longer owned by any session. Never exits, flattens or cancels anything |
| `live seal <name> --starting-capital 100000.00 --json` | The same seal report as machine-readable JSON (identical fields) |
| `backtest compare <run_id> <linked_backtest_run_id>` | Read a sealed session beside the backtest it was created against (`--compare-to`): both ids are in the seal report. The existing 2–10 run comparison, unchanged |

> `live check` reads connection settings from `IBKRSettings` only — `IBKR_HOST`, `IBKR_PORT`, `IBKR_LIVE_CLIENT_ID`, `IBKR_TRADING_MODE`, `TWS_ACCOUNT` (see Configuration below). It has no host/port/account flags, and no real-money flag: it refuses any non-paper configuration before opening a socket.
>
> **Exit codes** — `0` the check completed · `1` configuration or runtime failure · `2` usage error · `3` **the safety gate refused** (scriptably distinct from every other failure) · `4` the broker was unreachable · `5` (`live reconcile` only) the check completed and **found a discrepancy**. Zero bars outside regular trading hours is expected and still exits `0`; the summary says so.
>
> `live reconcile` connects read-only on `IBKR_LIVE_CLIENT_ID + 1`, so it never evicts a running session, behind the same two-layer gate as `live check` (no real-money flag). The broker side is IBKR's positions and `TotalCashValue` now. The session's side is its own engine cache in Redis: the net of its open positions per instrument, and the last `TotalCashValue` its engine received. It is not the trades table, which holds closed trades only. Quantities and cash are compared exactly, with no tolerance. A fractional share that the running session itself judges at whole shares (a DRIP's `+22.5`) is still a difference here, exit `5`. IBKR's average price is shown but never compared, because it includes commission. Each difference names the instrument (or currency), the session's value, IBKR's value and the difference. A cash difference also says since when: `session cash as of <time>`, the time IBKR last reported the session's cash, so a dividend or interest credited while the session was stopped reads as cash that moved since then. The safety gate runs before any socket. A session that never ran has no view to compare: it exits `1` before any IBKR connection. The command needs PostgreSQL and Redis. It is budgeted to finish within 30 s (NFR5): a healthy Gateway takes seconds, a Gateway that is down costs about 20 s before exit `4`, and a run that overruns logs `reconcile.budget_exceeded`. It never resolves a difference: at the session's next start its reconciliation hydrates from the broker.
>
> `live seal` ends a session: it is permanent, and only a `stopped` session can be sealed (a `running` or already-sealed one is refused, exit `1`). In one database transaction it computes the session's metrics from its closed trades through the same results code a backtest uses, writes one `backtest_runs` row (`run_type` `paper`) with its `performance_metrics`, links the session's trades to it, and moves the session to `sealed` — so the record appears beside your backtests with zero UI change. `--starting-capital` is the paper account's starting balance, stored exactly as given and reported as stored; one that is not positive, not whole cents, or larger than a USD record can hold is a usage error (exit `2`) before anything is opened. The record's period runs from the session's creation to the seal. Sealing **never closes, flattens or modifies a position, never cancels an order and never contacts the broker**: it reads the session's own engine cache in Redis. If that still holds a position, or holds positions for another account, it refuses (exit `1`) and names each instrument and quantity. Either restart the session so its strategy can exit, then stop it and seal, or seal with `--force`. With `--force`, each open position is recorded as an open trade with no exit — the shape a backtest uses for a position open at the end of its data — linked to the run and left out of its metrics. The positions remain at the broker, no longer owned by any session, and the report says so. `--force` also seals past positions held for another account (counted in the report, not recorded; check `TWS_ACCOUNT` first, since a changed account is the usual cause) and past an engine cache that is empty or gone (it never connected, or Redis was flushed): the report then says the holdings are unknown (`holdings_known: false`), never "none open". A reachable but wrong Redis reads exactly like an empty one, so before forcing past an empty engine cache, confirm `REDIS_HOST` and `REDIS_PORT` point at the session's own Redis. An engine cache that cannot be read, an unreachable Redis or an unset `TWS_ACCOUNT` is refused even with `--force`; fix it and retry. Every order the engine cache still holds working is listed in the report as left working at IBKR, owned by no session; an order it cannot read is named and never stops the seal. The engine cache cannot see a fill or cancel made at IBKR while the session was stopped, so check those orders in TWS. The seal cancels nothing, so cancel such an order in TWS if it should not fill. Profit already realized on a partly sold, still-open position stays on its open trade and outside the record's metrics. A metric too large for its column (a very short session's CAGR) is refused by name. If the session was created with `--compare-to` and that backtest failed or has no metrics, the report carries a warning and the seal still completes. The report names the run id created, the closed-trade count, whether `--force` was given, the open positions and their disposition, the open trades recorded, any positions on another account, the working orders and their disposition, and the execution conditions. The record itself carries those conditions in its configuration snapshot (`session_conditions`), shown by the detail page's existing configuration panel: the starting capital as stored, RTH only, the price basis (`ibkr_unadjusted_smart` — IBKR's unadjusted, SMART-routed bars, unlike a backtest's adjusted FirstRate bars), the market-data tier (`REALTIME`), the closed-trade count, the open positions at seal (`null` when the holdings are unknown), `start_date_basis` (the period starts at the session's creation, not its first start), and `last_run_flags` (the last process run's strategy failures and order-rejection summary, or `null`). Once the seal has committed it is reported as done, even if the cleanup after it fails. Like `live status`, a refused PostgreSQL connection can exit `4`, which here is never a broker diagnosis. It needs PostgreSQL and Redis.
>
> **Reading a sealed session beside its backtest** (Story 5.6) needs nothing new. The record is an ordinary run, so it appears in the web UI's backtest list (`/backtests`), its detail page and the dashboard. It also appears in `ntrader history`, `ntrader backtest show <run_id>` and `ntrader backtest compare <run_id> <linked_backtest_run_id>`, the existing 2–10 run comparison. Everything reads with the same metric names, formats and units as a backtest, and its trades come back through the same trade views. Nothing distinguishes it in the list yet. Its detail page shows Data Source `ibkr_live`, and the run row carries `run_type` `paper`. Three presentation limits are known and accepted. The configuration panel shows `session_conditions` as one long row, including one equity-curve point per closed trade. "CLI Command to Replicate" adds a meaningless `--session-conditions` flag; a backtest's replicate command is just as literal. The price chart reads the Parquet catalog's FirstRate bars, which may not cover the session's dates, and shows an empty chart when they do not. These views are frozen for Phase 3 (AR44). `tests/unit/governance/test_ar44_frozen_views.py` pins them, and only a recorded PO decision may change them.
>
> `live start` takes **no** strategy, bar-type or parameter option, deliberately: everything it runs comes from the specification `live create` froze, so a typo at start time can never silently change what a multi-week forward test is running. It needs PostgreSQL (`alembic upgrade head` applied) **and Redis** — a live session always runs with the Redis-backed engine cache, and refuses at exit `1` with the host, the port and the remedy if Redis is unreachable.
>
> **Startup is an ordered, logged sequence** — `gate:static → node:build → node:connect → gate:account → reconcile → warmup → subscribe → trading` — with each phase emitting `phase=<name> status=started|ok|failed` and every record carrying the session's id. A failure in any phase stops the sequence and no later phase runs. `reconcile` compares the engine cache against IBKR's own view of the account (positions, read independently of Nautilus) before any strategy exists: anything only the net disagrees on is corrected broker-ward through Nautilus's own reconciliation and logged `reconcile.discrepancy`, a strategy position the broker does not cover — it holds fewer shares, none, or the opposite side (a reverse split, a cash merger or symbol change, a trade outside the session) — refuses the start (exit `1`, naming the instrument, both quantities and the likely cause), and `reconcile.ok` is logged only once 0 discrepancy remains (its `discrepancies` field counts what was corrected on the way). **Holdings the adapter cannot express** are named, not refused. A contract IBKR's adapter cannot resolve (a bond, a warrant, a delisted symbol) under a symbol the session neither holds a position in nor trades is logged once (`reconcile.discrepancy resolution=unresolved`) and never blocks a start or a reconnect; one under a symbol the session holds or trades still refuses the start. A fractional share (a DRIP's `+22.5`) is judged at whole shares, truncated toward zero, and its remainder is named once (`reconcile.inexpressible_remainder`). **Corporate actions** land live and unadjusted: a strategy position the broker holds *more* of in the same direction (a forward split, a stock dividend) is absorbed broker-ward and logged `reconcile.discrepancy` with the before and after quantities, the strategy's own lot left exactly as it was. The extra shares belong to no strategy: at a start the strategy resumes beside them, managing only its own lot (`strategy.resumed_beside_excess`, see "Restarting resumes mid-position" below), and they stay at IBKR untraded until removed by hand in TWS; `docs/agent/nautilus.md`, "Corporate actions", has the detail. Cash that differs from what the previous run last recorded (a dividend or interest while stopped — or, because IBKR pushes the summary only every few minutes, the previous run's own last fills) is logged `reconcile.cash_changed` with the before, after, difference and `recorded_at` — informational, never a refusal. Trading is permitted only then. **While the session runs** it re-checks its positions against IBKR every minute: a disagreement seen identically on two checks a minute apart is corrected broker-ward through Nautilus's own reconciliation and logged `reconcile.discrepancy` (instrument and quantities; `scope=runtime`) — a split that grows a strategy's position included — a strategy position the broker no longer covers **stops the session** with its positions untouched at IBKR (exit `1`, naming the likely cause), and `reconcile.ok` is logged on the first clean check, after any problem, and otherwise at most hourly. The same minute-by-minute check also clears a **stranded order**: one the cache still shows open after IBKR filled or cancelled it while the session was stopped or disconnected. If IBKR's own open-orders answer omits it on two checks a minute apart, the order is reconciled `CANCELED` and logged `reconcile.stale_order_cleared`. It is always `CANCELED`, never an invented fill, because the outcome at IBKR cannot be told from here; if it did fill, the position check has already corrected the holding. After a disconnect, no order is sent until the socket is back **and** a clean check has re-established state (`reconcile.ok scope=reconnect`, then `connection.restored`). A check that **keeps failing** with the socket up (IBKR not answering the positions request) withholds every order after its third consecutive failure, logged once at ERROR (`reconcile.cycle_failed action=trading_withheld`), and the next clean check grants trading back the same way. A broker reader whose adapter has drifted (e.g. two IB contracts resolving to one instrument) stops the session on its first occurrence (exit `1`, positions untouched). Each withheld period is recorded with the session and reaches its sealed record (`session_conditions.reconcile_withheld`). Each strategy warms its indicators from IBKR history as it starts and subscribes to live bars only once that history has loaded (`warmup.completed`); a strategy whose history never arrives is contained (`warmup.failed`) rather than left silent, and `session.started` is logged only after every strategy has warmed or been contained. `live start` shares `check`'s exit-code table, with `4` also covering "connected, but the trader never started".

> **Stopping a session leaves positions alone.** The bundled `sma_crossover` no longer flattens its positions in `on_stop()` (Story 3.1) — a stop tears down subscriptions and nothing else, so a daily restart cannot fabricate a round trip the strategy never asked for. Ctrl-C is handled: one `SIGINT`/`SIGTERM` stops the session cleanly, a second forces exit.
>
> **Restarting resumes mid-position** (Story 4.5). `live start` on a session that stopped holding a position brings the strategy back holding it — the same position, proven against IBKR by `reconcile` — logs `strategy.resumed` with its quantity beside the broker's, and the strategy keeps hunting the same exit: its next opposite signal closes it, and the round trip is recorded as **one** trade in the same session. The built-in strategies act only on their own positions. A holding on a strategy's instrument that no strategy of the session owns (a trade made by hand in TWS, an engine cache that lost it, or a position left under a strategy id this session no longer resolves to) is never traded or adjusted. Shares beyond the strategy's own on the *same side* — a split's, or a manual add — it resumes beside, named once (`strategy.resumed_beside_excess`). Where the strategy is flat, or the holding is on the opposite side, that strategy is not started (`strategy.resume_refused`, naming the instrument and the quantities), its siblings are, and the remedy is manual, in TWS. A session restarted mid-position before Story 4.5 refuses to start (`session.resume_refused`, exit `1`); create a new session for it.
>
> ⚠️ A strategy from the unversioned `src/core/strategies/custom/` submodule may still flatten on stop — `sma_crossover_long_only` does. The AST guard that forbids order calls in lifecycle hooks cannot reach that submodule, so check the broker after stopping a session that ran one.

## Common Workflows

### 1. Quick Test with Sample Data

```bash
# Import and test with included sample data
uv run python -m src.cli.main data import \
  --csv data/sample_AAPL.csv --symbol AAPL --venue NASDAQ

uv run python -m src.cli.main backtest run \
  --strategy sma_crossover --symbol AAPL \
  --start 2024-01-02 --end 2024-01-02
```

### 2. Import Your Own CSV Data

```bash
# CSV format: timestamp,open,high,low,close,volume
uv run python -m src.cli.main data import \
  --csv /path/to/your/data.csv \
  --symbol YOUR_SYMBOL \
  --venue YOUR_VENUE

# Verify import
uv run python -m src.cli.main data list
```

Bars are stored at their **close** (`ts_event == ts_init == close`, Nautilus' convention). CSV
timestamps are read as bar opens by default and shifted by one bar (a daily row to the end of
its UTC day); pass `--bar-timestamp close` for a file already labelled at the close. Every
importer follows the same rule; catalogs imported before it are open-stamped. A FirstRate or
Kraken catalog is rebuilt by re-running its `import` command; a CSV series by re-importing the
same file with `--conflict-mode replace` (the default `skip` keeps the old bars). See
`docs/agent/data-pipeline.md`, "Bar timestamps".

### 3. Bulk Import FirstRate Data

FirstRate ships per-asset-class bundles laid out by timeframe (e.g.
`~/Data/Stocks/Stocks_1day`, `Stocks_1hour`, `Stocks_1min`, `Stocks_5min`) with a
`company_profiles.csv` at the bundle root. Import into a **named catalog** so
datasets stay isolated.

```bash
# 0. Configure catalog env vars in .env (see Configuration below)
#    CATALOG_BASE_PATH=./data/catalogs
#    DEFAULT_CATALOG_NAME=firstrate-stocks
#    NAUTILUS_PATH=./data/catalogs/firstrate-stocks

# 1. Dry-run first — preview tickers, file counts, and estimated catalog size
uv run python -m src.cli.main import \
  --format firstrate \
  --catalog firstrate-stocks \
  --asset-class stock \
  --dry-run \
  ~/Data/Stocks/Stocks_1day

# 2. Import the timeframes you need (one or many)
uv run python -m src.cli.main import \
  --format firstrate \
  --catalog firstrate-stocks \
  --asset-class stock \
  --timeframe daily \
  ~/Data/Stocks/Stocks_1day

# 3. Verify — list what's in the named catalog (`data list` reads NAUTILUS_PATH,
#    so point it at the catalog you just imported into)
NAUTILUS_PATH=./data/catalogs/firstrate-stocks uv run python -m src.cli.main data list

# 4. Run a backtest against the named catalog
uv run python -m src.cli.main backtest run \
  --strategy sma_crossover \
  --symbol AAPL \
  --start 2023-01-01 --end 2023-12-31 \
  --timeframe 1-day \
  --catalog firstrate-stocks

# 5. Explore in the web UI (see "Use the Web Dashboard" below) → http://127.0.0.1:8000/explorer
```

**Importing a subset of tickers.** The importer ingests *every* ticker in the
source directory. To import a few, build a symlink tree with a matching subset
`company_profiles.csv` and point `import` at that tree. Loading the full
`company_profiles.csv` writes thousands of zero-bar rows to the DB — prefer a
subset CSV.

**Supplementary data (dividends & splits).** FirstRate dividend
(`{TICKER}_divs.txt`) and split (`{TICKER}.txt`) files are auto-discovered next to
the bars and persisted per ticker. Override with `--dividends-dir` / `--splits-dir`
if they live elsewhere. Supplementary failures are reported but never fail the import.

> **Note:** `data list` and `data check` have no `--catalog` option; they read the catalog at
> `NAUTILUS_PATH`. Only `import`, `backtest run`, `backtest run-multi` and `catalog ...` take `--catalog <name>`.

> **Tip:** After changing `NAUTILUS_PATH`, restart the web server — `--reload` does
> not pick up env changes.

### 4. Fetch Data from Interactive Brokers

```bash
# Test connection first
uv run python -m src.cli.main data connect

# Fetch historical data
uv run python -m src.cli.main data fetch \
  --instruments AAPL,MSFT \
  --start 2024-01-01 \
  --end 2024-01-31 \
  --timeframe daily
```

For detailed IBKR setup, see [docs/setup/IBKR_SETUP.md](docs/setup/IBKR_SETUP.md).

### 5. Fetch Crypto Data from Kraken

`--data-source kraken` reads Kraken's public **spot** OHLC endpoint (no API key needed), which
serves only the latest 720 candles of an interval (30 days of hourly bars, about 2 years of
daily ones). An older range exits 2 and points at the `kraken-crypto` catalog (section above).
The pair is the coin spec's `BTC/USD.KRAKEN`, charged the Kraken Pro spot schedule at the run's
`--fee-tier`. Fetched bars are not saved to a catalog.

```bash
# Run a backtest on the last ~4 weeks of Kraken hourly spot candles
uv run python -m src.cli.main backtest run \
  --strategy sma_crossover \
  --symbol BTC/USD \
  --start 2026-10-27 \
  --end 2026-11-24 \
  --timeframe 1-hour \
  --data-source kraken
```

### 6. Compare Strategy Performance

```bash
# Run multiple strategies on same data
uv run python -m src.cli.main backtest run \
  --strategy sma_crossover --symbol AAPL --start 2024-01-02 --end 2024-01-02

uv run python -m src.cli.main backtest run \
  --strategy momentum --symbol AAPL --start 2024-01-02 --end 2024-01-02

# View history and find best performers (`history` is a top-level command)
uv run python -m src.cli.main history --sort sharpe

# Compare specific runs
uv run python -m src.cli.main backtest compare <uuid1> <uuid2>
```

### 7. Use the Web Dashboard

```bash
# First run (or after changing styles): build CSS, then serve
make dev

# Subsequent runs (CSS already built): just serve
make web

# (make web is equivalent to: uv run uvicorn src.api.web:app --reload --host 127.0.0.1 --port 8000
#  — plus the Linux glibc setting described under Troubleshooting. Use `make web WEB_PORT=3001`
#  if port 8000 is taken.)

# Open in browser:
#   http://127.0.0.1:8000              — dashboard / backtest results
#   http://127.0.0.1:8000/explorer     — data explorer (tickers, charts, stats, dividends/splits)
#   http://127.0.0.1:8000/backtests/run — configure and run a backtest
```

The **data explorer** browses the catalog at `NAUTILUS_PATH`: pick a ticker to see
its price chart (switchable timeframes), bar statistics and date coverage, and any
imported dividend/split data. It pre-selects `DEFAULT_CATALOG_NAME` when set.

**Run a backtest from the UI.** Open `/backtests/run` — the form pre-fills the
**Catalog** field from `DEFAULT_CATALOG_NAME`, so a run against the default catalog
works straight from the nav. To target a different catalog, start from the explorer
(pick a ticker → *Run Backtest*) or pass `?catalog=<name>` in the URL. Selecting a
non-catalog data source (mock / ibkr / kraken) ignores the catalog field.

### 8. Research with Claude (MCP server)

The research MCP server exposes NTrader to Claude Desktop (or any MCP client) over
stdio. It must run natively on the Mac, where Postgres and the Parquet catalogs live.

```bash
# Run it by hand (it waits for an MCP client on stdin)
uv run python -m src.mcp_server

# Inspect it interactively
npx @modelcontextprotocol/inspector uv --directory "$PWD" run python -m src.mcp_server
```

Add it to Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "ntrader-research": {
      "command": "uv",
      "args": ["--directory", "/Users/<you>/dev/Trading-ntrader", "run", "python", "-m", "src.mcp_server"],
      "env": {
        "NTRADER_MCP_VAULT_PATH": "/Users/<you>/Library/Mobile Documents/com~apple~CloudDocs/Trading Research"
      }
    }
  }
}
```

**Tools (phase 1):** `server_info`, `list_strategies`, `describe_strategy`, `list_catalogs`,
`catalog_availability`, `validate_config`, `submit_backtest`, `get_job`, `list_jobs`,
`cancel_job`, `get_run`, `compare_runs`, `export_results`.

**Tools (phase 2, studies):** `create_study`, `get_study`, `list_studies`, `update_study`,
`freeze_candidate`, `new_candidate_version`, `submit_benchmark`, `reproduce_run`,
`run_out_of_sample`, `get_scorecard`, `get_trades`, `get_equity_curve`,
`get_regime_breakdown`, `export_bars`, `search_runs`.

**Tools (phase 3, paper):** `paper_commands`, `list_sessions`, `get_session`.

**Tools (phase 4, robustness):** `submit_sweep`, `run_sensitivity`, `run_monte_carlo`,
`submit_breadth`, `submit_cost_stress`, `submit_walk_forward`, `get_analysis`
(`cancel_job(analysis=…)` stops a batch). A sweep runs a grid, or a ±20 % neighbourhood around
a parameter set, as counted in-sample trials; `run_sensitivity` scores each cell by its grid
neighbours and recommends the plateau centre over the raw best. `run_monte_carlo` resamples a
run's closed trades into 5/50/95 percentiles of CAGR, drawdown, losing streak and time under
water, with bootstrap confidence intervals and the 30-trade verdict. Once a candidate is
frozen: `submit_cost_stress` reruns it with every commission term scaled, `submit_breadth`
runs its parameters on untuned symbols, and `submit_walk_forward` runs every grid cell over
the whole span and slices rolling (or anchored) windows from the stored daily equity, picking
the best in-sample cell per window (it sees the holdout, so a later candidate version is
contaminated). Each is stored as an analysis of the study (`get_analysis`, listed by
`get_study`), and the scorecard's G2/G3 rows — neighbourhood, cost stress, breadth,
walk-forward efficiency, deflated Sharpe, out-of-sample drawdown within the Monte Carlo band
— cite them; the expectation band's trade axis is Monte Carlo too.

**Tools (phase 5a, portfolio from stored runs):** `get_sleeve_correlation`,
`run_portfolio_backtest`. Both read the stored daily mark-to-market curves of existing runs
and combine them as a daily constant-mix on the days every curve shares — weights apply to
returns, not dollars; there is no engine run, no job, no counted trial and no gate.
`get_sleeve_correlation` takes any runs: Pearson correlation of daily returns, shared
drawdown days and episodes per pair, each sleeve's and the total's summary, and a regime
table by year, trend and volatility tercile side by side. `run_portfolio_backtest` judges a
study's candidate (its newest out-of-sample run by default) inside the held sleeves, with and
without it: metrics, per-sleeve contribution, the delta per metric, the candidate's
correlation with the held portfolio, both curves; stored as a `portfolio` analysis of the
study (`get_analysis(kind="portfolio")`) and exported with it. A run that is not a frozen
candidate's out-of-sample run is warned about, not refused; before a freeze a study may only
bring its own in-sample runs. Phase 5b — an engine-backed multi-strategy backtest with shared
capital and exposure limits, scan-driven universes, a portfolio gate — is not built.

**Tools (regime attribution phase 1, the regime calendar):** `build_regime_calendar`,
`get_regime_labels`. `build_regime_calendar` (default `SPY` in `firstrate-etf`) stores a
versioned, append-only calendar in Postgres: ground-truth labels (hindsight wave legs at
3 / 6 / 12 × ATR20, centred ranging and volatility) and detector labels (`sma200`, past data
only, 272-session warm-up). A rebuild verifies the stored bar hashes, appends new sessions and
fills ground-truth values once final; a changed definition is a new version.
`get_regime_labels` reads labels by date, optionally as of an earlier build; ground-truth
output is stamped "hindsight, not tradeable". See `docs/agent/regime-attribution.md`.

**Tool (regime attribution phase 3, the detector panel):** detector version 2 is the default
panel: `sma200`, `sma50`, `channel100` (close vs the 100-session range midpoint), `swing5`
(higher highs and higher lows, swings confirmed 5 sessions later; mixed structure keeps the
previous state) and `volatility` (20-session realised volatility vs its trailing 252-session
median), with one shared 272-session warm-up. Version 1 (`sma200` alone) stays stored and
reproducible. Whenever a version changes, `build_regime_calendar` grades each trend detector's
lag-1 label against each ground-truth scale (agreement, median lag at turns, missed flips,
flips per year; volatility on agreement only) and stores it; `get_regime_scorecard` reads it.
On a version 2 calendar, `run_regime_attribution`'s detector families are each trend detector
× `volatility` (4 buckets each).

**Tool (regime attribution phase 2, the regime profile):** `run_regime_attribution` profiles
1-10 stored mark-to-market runs against one stored calendar version (`label_set="detector"`,
lag 1 by default, or `"ground_truth"`, which takes no lag). Per label family it reports the
daily view (days, P&L and shares, annualised return and volatility, Sharpe, worst day, a 90%
stationary-bootstrap interval on each bucket's mean daily return and on each regime-conditional
difference, exposure, the reference's return and drift), the stop-rule outcome
(`strong_dependence` / `no_dependence` / `insufficient_evidence`), a trade view, the
with/counter-trend split and, for several runs, correlation overall and per bucket. Every
family's P&L sums to the run's. The report is stored append-only (`regime_reports`) with the
calendar version, build and `labels_hash`, so `calendar_version` + `as_of_build` rerun it
exactly; `export_results(slug, regime_report=<id>)` writes `<slug>.regime.json` and
`<slug>.regime.md`. `drift_scaling="position"` weights the drift by the position actually
carried in (quantity × previous close / previous equity) instead of +1 / −1 / 0 by side.
`report_version=2` adds each ground-truth run's stop-rule verdict over the single families
and marks the scale × volatility cross exploratory (design.md Q16); the default is unchanged.
`report_version=3` (phase 4) adds the fixed verdicts of the source spec's "Reading the
results" (`reliable_loss_bucket`, `no_regime_harm`, `fragile_concentration`,
`differences_are_noise`, `direction_gate_candidate`, `drift_not_edge`), each raw and
Holm-corrected across the run's families (family-wise alpha 0.10), trade-view expectancy
intervals, a trade-count reconciliation against `total_trades`, exploratory leads that never
count, and for detector reports the panel (one row per trend definition; a verdict under ≥ 3
of the 4 holds across definitions). A ground-truth version 3 call with
`detector_report=<id>` (a stored detector version 3 report of the same runs and settings)
adds the ground truth vs detector conclusion (`regime_irrelevant`, `regime_detectable`,
`detected_too_late`) from the stored scorecard. `report_version=4` (phase 5) is version 3
per run plus, for two or more runs, a `multi_run` block: an equal-risk combination (constant
weights ∝ 1 / volatility over the full shared window, which is hindsight; `null` with
`reason: "zero_volatility"` naming a run that never moved) profiled per family like a run,
and `uncovered_regime` where two runs lose reliably in the same bucket. The combination's
`reliable_loss` in `loss_buckets` is raw, uncorrected (no Holm correction).

**Tool (regime attribution phase 6, the filter test):** `run_regime_filter_test(run_id,
family, bucket, mode="half")` asks whether gating one **detector** bucket (a label bucket such
as `sma200/volatility` `down/high`, or `counter_trend` / `with_trend` for a trend family)
beats removing random days. It refuses `label_set="ground_truth"`. The run's labelled days are
split in half by date; the bucket must be confirmed in the first half (interval entirely below
zero), else it is filed and refused `bucket_not_confirmed`. The second half's bucket days are
scaled ×0.5 (`half`) or ×0 (`off`), and the filtered Sharpe and max drawdown must both beat
the 95th percentile of 1,000 seeded random removals of the same day count (runs of the first
half's median spell length). A pass is `candidate` until another instrument or period passes
(`rule`). Stored as `kind = filter_test` with its limits (no commission, intraday path or entry
interaction; a pass still needs an engine run with the gate built in);
`export_results(regime_report=<id>)` files it.

A quick, unattributed check: `validate_config` → `submit_backtest` for the strategy and
for `buy_and_hold` on the same window → `get_job` until both finish → `compare_runs` →
`export_results` (writes `<slug>.json` and `<slug>.trades.csv` to `Lab/results/` in the
vault, in the same format as the vault's queue runner). Runs appear in
`backtest history` and the web UI like any other run.

Research proper happens in a **study**, one per vault Idea:

1. `create_study` names the strategy, symbols, parameter space, an in-sample and a later
   out-of-sample window, the gates to pass and a trial budget. The out-of-sample window is
   locked from then on. `fill_model="gap_aware"` (default `default`) makes every run of the
   study fill `NEXT_OPEN` orders at the next bar's open; `submit_backtest` and
   `validate_config` take it too for runs outside a study.
2. `submit_backtest(study=…)` runs an in-sample trial; it is counted against the budget the
   moment it is queued (past the budget it needs `over_budget_reason`, which is recorded),
   and any window reaching past the in-sample end is refused. `submit_benchmark` runs
   buy-and-hold (or an incumbent) beside it, uncounted. Every ledger row has an `entry`
   number; only in-sample trials have a `trial` number. `export_bars` writes in-sample bars
   to the vault for a concept probe, always clamped to the in-sample window (the clamp is
   recorded on the study). `describe_strategy` and `validate_config` warn when a `.env`
   setting (such as `TRADE_SIZE`) overrides a parameter's schema default.
3. `get_regime_breakdown`, `get_equity_curve`, `get_trades` and `compare_runs` read the runs.
4. `freeze_candidate` freezes the chosen run's parameters, code commit and candidate hash,
   with an optional `benchmark_rationale`: G1's `beats_benchmark_on_one` stays missing
   without one.
   `run_out_of_sample` tests it once on the locked window; a second run needs
   `override_reason` and marks the study contaminated.
5. `get_scorecard` judges the candidate against every gate: pass, fail or missing, with the
   number, threshold and runs behind each check. Checks that need phase 4 (sensitivity,
   walk-forward, breadth, cost stress) are always missing, never passed. G0 always checks
   `equity_stays_positive`: a run whose drawdown reaches -100% fails it.
6. `new_candidate_version` iterates in the same study (contaminated if the holdout was
   already seen); `update_study` rejects, parks, resumes or promotes, always with a reason.
   `export_results(study=…)` files `<slug>.study.json` with the ledger, the current
   scorecard and one scorecard per frozen version.
7. `paper_commands` gives the commands that start a paper session of the tested candidate:
   `live check`, `live create` with every parameter the candidate sets passed explicitly (so
   `.env` cannot change one; a parameter frozen as `None` cannot be passed and is left out
   with a warning) and `--compare-to` the candidate's out-of-sample run, `live start`. The
   `script` chains them with `&&`, so a failed `live check` stops it. It is refused until
   that run exists; failing gates, code changed since freezing, parameters a setting would
   change, a rejected or parked study and a version that is no longer current come back as
   warnings. You run the commands; the server never starts, stops or creates a session.
8. `get_session` (weekly) reads the session, in a read-only transaction, against its
   **expectation band**: percentiles over the compare-to run's own rolling windows, trade
   count over stretches as long as the session has run, win rate, average trade and drawdown
   over runs of as many trades as it has closed. That run length is capped so the
   out-of-sample run still gives 20 windows; the session's rates are then those of its
   newest trades of that length. A trade's return is its net P&L over its entry notional,
   so a session trading another size still compares. Weeks run from the session's creation
   (the row keeps only its last start), so time spent stopped counts and is warned about.
   Drift flags name a likely cause from what NTrader stores: signals (trade count outside
   the band, stale bars, a dead node, a failed strategy), execution (rejections,
   commission), config (the stored spec differs from the frozen candidate) or
   strategy/regime. Slippage and fill quality are not measurable: trades store only average
   fill prices. A lost broker connection is not reported yet: NTrader does not record one.
   Rejections and failures cover only the session's current run, since NTrader clears them
   on every start.
9. `get_scorecard` judges **G4** on the newest linked session that has been started, and
   carries the band for G4's horizon. G4 is missing until `min_weeks` **and** `min_trades`
   are both met (8 weeks and 20 trades when the vault sets none). `paper_inside_band` then
   fails only on the bad side: a win rate, average trade or drawdown *below* the band; a
   result above it is noted, not failed. A band with fewer than 20 windows judges nothing:
   the row stays missing and says why. `paper_clean` fails on any signal, execution or
   config flag, a trade count outside the band in either direction included.
   The scorecard and `paper_commands` read sessions inside the study's own transaction
   (they settle the ledger first); only `list_sessions`, `get_session` and the session
   export run in a transaction Postgres itself refuses to write in.
10. `export_results(session=…)` files one reading per day, so the weekly checks accumulate:
   `<slug>.<date>.session.json` and `<slug>.<date>.session.trades.csv`, beside the
   compare-to run (`<slug>.json`, written once). The weekly row in the vault's paper note
   is written by the vault's research skill from that reading, not by the server.
11. `get_sleeve_correlation` on the candidate's run and the sleeves already held asks whether
   it adds anything (low correlation, drawdowns that do not coincide, regimes that offset);
   `run_portfolio_backtest(study=…, sleeves=[{run_id, weight}])` then reports the held
   portfolio with and without the candidate, from stored curves at constant weights. The
   numbers are reported, not judged: `System/Gates.md` has no portfolio block yet.

Gate thresholds are read from the vault's `System/Gates.md`, from a fenced block the
server parses (the prose stays the human copy):

````markdown
```yaml ntrader-gates
G0:
  min_trades: 30
G1:
  is_profit_factor: 1.3
```
````

Known checks: `min_trades`, `clean_tree`, `benchmark_present`, `is_profit_factor`,
`is_expectancy_gt`, `beats_benchmark_on_one`, `equity_stays_positive`, `positive_sub_periods`,
`oos_sharpe_vs_is`, `oos_profit_factor`, `trials_warn_above`, G4's `min_weeks` and
`min_trades` (paper weeks and trades; G4 also always checks `paper_inside_band` and
`paper_clean`), and the phase-4 placeholders
`neighbourhood_sharpe`, `cost_stress_multiplier`, `breadth`, `walk_forward_efficiency`.
`oos_sharpe_vs_is` takes a bare ratio or `{ratio: 0.5, min_is_sharpe: 0.3}`: below the
floor the in-sample Sharpe is too small for a ratio to mean anything, so the check fails.
`server_info` reports whether the block was found.

| Variable | Default | Meaning |
|---|---|---|
| `NTRADER_MCP_VAULT_PATH` | unset (export disabled) | Trading Research vault root |
| `NTRADER_MCP_EXPORT_FOLDERS` | `["Lab/results"]` | Vault folders export may write to |
| `NTRADER_MCP_JOBS_DIR` | `~/.ntrader/mcp/jobs` | One directory per job (request, status, log, result) |
| `NTRADER_MCP_DEFAULT_CATALOG` | `DEFAULT_CATALOG_NAME` | Catalog used when a request names none |
| `NTRADER_MCP_JOB_TIMEOUT_S` | `3600` | Worker wall-clock limit |
| `NTRADER_MCP_GATES_FILE` | `System/Gates.md` | Vault file holding the `ntrader-gates` block |
| `NTRADER_MCP_MAX_BAR_ROWS` | `200000` | Most rows `export_bars` writes |
| `NTRADER_MCP_MAX_EQUITY_POINTS` | `1000` | Most points `get_equity_curve` returns |
| `NTRADER_MCP_MAX_TRADES_PAGE` | `500` | Most trades `get_trades` returns per page |

One job runs at a time; `cancel_job` stops a running worker within five seconds. Apply
migrations first (`alembic upgrade head`): runs store their provenance in new columns, and
studies live in the `research_*` tables.

- **Every server can submit; one runs the jobs.** The jobs directory is the queue. Claude
  Desktop starts one server per consumer of the same config entry (the chat and a linked
  session), so a second server is normal: it submits and cancels jobs like the first. The
  server holding the lock on the directory runs them one at a time, oldest first; the
  others take over within a second of it exiting. `server_info`'s `jobs.owner` says whether
  this server is the one running jobs, and `jobs.owner_process` names the one that is.
- **A worker outlives its server.** If the client restarts mid-run, the worker carries on;
  the next server waits for it before starting anything else, then reports its result.
- **A saved run is never reported cancelled.** If `cancel_job` arrives after the run was
  written to the database, the job ends `succeeded` with `cancel_requested: true`.

**Risk metrics are marked to market.** For every run made through the orchestrator (CLI
`backtest run`, web UI and MCP), max drawdown, Sharpe, Sortino, volatility and Calmar are
computed from daily account equity at bar closes, so a drawdown inside an open trade counts.
Runs saved before this change used closed-position returns and understate those numbers:
`get_run` reports `metrics_basis` and warns on such runs, and `compare_runs` warns when
bases are mixed. Re-run an old run before comparing its risk metrics with a new one.

## Available Strategies

### Built-in Example Strategies

| Strategy | Type | Key Parameters | Description |
|----------|------|----------------|-------------|
| `sma_crossover` | Trend Following | fast_period, slow_period | Moving average crossover; one-sided — trades only the side of its first cross (use `sma_crossover_long_only` for a long-only baseline) |
| `momentum` | Momentum | fast_period, slow_period | Golden/death cross detection |

### Adding Custom Strategies

Custom strategies can be placed in `src/core/strategies/custom/` directory.
They will be auto-discovered if they use the `@register_strategy` decorator.

#### Using Git Submodule (Recommended for Private Strategies)

```bash
git submodule add git@github.com:username/private-strategies.git src/core/strategies/custom
git submodule update --init --recursive
```

#### Creating a Custom Strategy

```python
from nautilus_trader.trading.strategy import Strategy, StrategyConfig
from src.core.strategy_registry import register_strategy, StrategyRegistry

class MyStrategyConfig(StrategyConfig):
    instrument_id: InstrumentId
    bar_type: BarType
    my_param: int = 10

@register_strategy(
    name="my_strategy",
    description="My custom trading strategy",
    aliases=["mystrat"],
)
class MyStrategy(Strategy):
    def __init__(self, config: MyStrategyConfig):
        super().__init__(config)
        # ... strategy implementation

# Register config and param model
StrategyRegistry.set_config("my_strategy", MyStrategyConfig)
```

After placing the file in `src/core/strategies/custom/`, the strategy will be auto-discovered and available for use.

## Configuration

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `DATABASE_URL` | PostgreSQL connection string | Required |
| `IBKR_HOST` | IBKR TWS/Gateway host | `127.0.0.1` |
| `IBKR_PORT` | IBKR port (7497=paper, 7496=live) | `7497` |
| `IBKR_CLIENT_ID` | Client ID for historical data fetch. Rotates up to `+ 5` on connect retry, so keep it `1`–`4` | `1` |
| `IBKR_LIVE_CLIENT_ID` | Client ID for the live trading session; also reserves `+ 1` for reconcile. Its range must not overlap `IBKR_CLIENT_ID`'s (enforced at startup) | `10` |
| `TWS_USERNAME` | IBKR username | - |
| `TWS_PASSWORD` | IBKR password | - |
| `TWS_ACCOUNT` | IBKR account ID | - |
| `REDIS_HOST` | Redis host for the live session's engine cache. Inside `docker compose` this must be the service name `redis`, not loopback | `127.0.0.1` |
| `REDIS_PORT` | Redis port for the engine cache | `6379` |
| `REDIS_DB` | Redis logical database index. Only `0` is accepted — nautilus-trader 1.220.0 has no database-index field, so any other value would isolate nothing. Sessions are isolated by `trader_id` instead | `0` |
| `DEFAULT_BALANCE` | Starting balance for backtests | `1000000` |
| `TRADE_SIZE` | Default trade size | `1000000` |
| `CATALOG_BASE_PATH` | Base dir holding named catalog subdirectories (import target) | - |
| `DEFAULT_CATALOG_NAME` | Catalog the explorer pre-selects | - |
| `NAUTILUS_PATH` | Catalog path read by `data list`, backtests, and the explorer | `./data/catalog` |
| `FIRSTRATE_SOURCE_PATH` | Default FirstRate source directory | - |
| `FIRSTRATE_CATALOG_NAME` | Default catalog name for FirstRate imports | `firstrate-etf` |
| `FMP_API_KEY` | Financial Modeling Prep API key (metadata import + `catalog validate-fmp`) | - |
| `FMP_RATE_LIMIT` | Max FMP requests/min | `300` |
| `KRAKEN_API_KEY` | Kraken API key (optional: the backtester reads public endpoints) | - |
| `KRAKEN_API_SECRET` | Kraken API secret (base64; set with the key or not at all) | - |
| `KRAKEN_RATE_LIMIT` | Kraken requests/sec | `10` |

> **Redis.** The engine cache reads `REDIS_HOST` / `REDIS_PORT` / `REDIS_DB` only. The
> `REDIS_URL` still present in `.env.example` predates them and is read by nothing —
> setting it has no effect. `docker compose up -d redis` starts the provisioned instance.

> **Catalog paths.** `import --catalog <name>` writes to `<CATALOG_BASE_PATH>/<name>`.
> Reading tools (`data list`, backtests, the explorer) use `NAUTILUS_PATH`, so set it
> to the same `<CATALOG_BASE_PATH>/<name>` to read back what you imported. Restart the
> web server after changing `NAUTILUS_PATH` (`--reload` ignores env changes).

### YAML Strategy Configuration

Create strategy configs with `strategy create`:

```yaml
# my_strategy.yaml
strategy_type: sma_crossover
instrument_id: AAPL.NASDAQ
start_date: "2024-01-01"
end_date: "2024-12-31"
parameters:
  fast_period: 10
  slow_period: 20
  trade_size: 100000
```

## Development

### Project Structure

```
src/
├── api/              # FastAPI web application
├── cli/              # Command line interface
├── core/             # Core business logic
│   ├── benchmarks/   # Backtest-only benchmarks (buy_and_hold); not live-selectable
│   └── strategies/   # Trading strategy implementations
├── mcp_server/       # Research MCP server (stdio) and its backtest worker
├── models/           # Pydantic data models
├── services/         # Business services (IBKR, Kraken, analytics)
├── db/               # Database models and migrations
└── utils/            # Utilities

tests/
├── unit/             # Fast unit tests (315 tests)
├── component/        # Component tests (421 tests)
├── integration/      # Integration tests (135 tests)
└── e2e/              # End-to-end tests
```

For how these parts fit together, open the interactive
[system design page](docs/architecture/system-design.html) in a browser from a local clone (GitHub
shows it as source; it is one self-contained file and works offline). For other topics, start from
the [documentation index](docs/index.md).

### Running Tests

```bash
# Fast unit tests (run constantly during development)
make test-unit

# Component tests (run before commits)
make test-component

# Integration tests (run in CI/CD)
make test-integration

# All tests
make test-all

# With coverage
make test-coverage
```

### Code Quality

```bash
# Format code
uv run ruff format .

# Lint code
uv run ruff check .

# Type checking (same scope as CI / the commit hook)
make typecheck
```

## Troubleshooting

### `nautilus_trader` fails to import: "cannot enable executable stack"

On newer Linux (glibc ≥ 2.41, e.g. Ubuntu 26.04 with glibc 2.43) importing the engine fails with:

```
ImportError: .../nautilus_trader/backtest/engine.cpython-311-x86_64-linux-gnu.so:
cannot enable executable stack as shared object requires: Invalid argument
```

The compiled extension asks for an executable stack, which recent glibc refuses by default.
Tell the loader to allow it with `GLIBC_TUNABLES=glibc.rtld.execstack=2`:

- **`make` targets** (`make test-*`, `make web`, `make dev`, …) and the shell scripts under
  `scripts/` set it automatically on Linux. Nothing to do.
- **Running `uv run ...` directly** (CLI, `uvicorn`, `pytest`, the MCP server): export it first,
  e.g. `export GLIBC_TUNABLES=glibc.rtld.execstack=2`, or prefix a single command with it.
- **Docker:** the `Dockerfile` sets it in the image environment.
- **Claude Desktop MCP server on Linux:** add `"GLIBC_TUNABLES": "glibc.rtld.execstack=2"` to the
  server's `env` block.

glibc reads the variable once, when the process starts, so it cannot be set from inside Python.
It is not needed on macOS, and glibc older than 2.41 ignores it, so it is safe to set anywhere.

### Database Connection Errors

```bash
# Check if PostgreSQL is running
docker ps | grep pgdb

# Start if stopped
docker start pgdb

# Verify connection
PGPASSWORD=ntrader_dev_2025 psql -h localhost -U ntrader -d trading_ntrader -c "SELECT 1;"
```

### Data Not Found

```bash
# Check available data (reads the catalog at NAUTILUS_PATH)
uv run python -m src.cli.main data list

# Verify symbol and date range match your imported data
uv run python -m src.cli.main data check --symbol <SYM> --venue <VENUE>
```

### IBKR Connection Issues

1. Ensure TWS/Gateway is running
2. Enable API: File → Global Configuration → API → Settings
3. Check "Enable ActiveX and Socket Clients"
4. Verify port matches your `.env` configuration
5. See [docs/setup/IBKR_SETUP.md](docs/setup/IBKR_SETUP.md) for detailed troubleshooting

### Kraken Data Issues

1. "serves only the latest 720 ... candles" — the spot OHLC endpoint's window; use the
   `kraken-crypto` catalog (`import --format kraken`) for older ranges
2. Check symbol format — use standard pairs like `BTC/USD`, not Kraken-native formats
3. Rate limit errors — reduce `KRAKEN_RATE_LIMIT` (default: 10 req/s)
4. Keys are optional; if you set one, set both `KRAKEN_API_KEY` and `KRAKEN_API_SECRET`

### FirstRate Import Issues

1. **Exit code 2, "Instrument profiles not loaded"** — the importer could not find a
   `company_profiles.csv` in the source directory or its parent. Stock bundles ship
   one; ETF bundles do not. Supply a (subset) profiles CSV alongside the data.
2. **"Database not configured"** — set `DATABASE_URL`; import persists instrument
   metadata and supplementary data to PostgreSQL.
3. **Imported data not showing up** — `data list` and the explorer read `NAUTILUS_PATH`,
   not `--catalog`. Point `NAUTILUS_PATH` at `<CATALOG_BASE_PATH>/<catalog-name>` and
   restart the web server.
4. **Too many zero-bar tickers** — a full `company_profiles.csv` loads every row. Use a
   subset symlink tree with a matching subset profiles CSV to import only what you need.
5. **Always dry-run first** — `--dry-run` reports ticker/file counts, schema mismatches,
   and estimated catalog size without writing anything.

### Date Range Errors

Always check available data ranges before running backtests:

```bash
uv run python -m src.cli.main data list
```

Use dates within the available range shown for each symbol.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

---

Built with [Nautilus Trader](https://nautilustrader.io/) | [Documentation](docs/) | [Issues](https://github.com/allaydesai/Trading-ntrader/issues)
