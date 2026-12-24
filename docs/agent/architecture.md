# Architecture Overview

High-level map. For details, read the topic-specific doc for your area of work.

## Source Layout

```
src/
├── config.py              # Settings + IBKRSettings + KrakenSettings (Pydantic, from env vars)
├── api/                   # → see docs/agent/web-ui.md
│   ├── web.py             # FastAPI app entry point
│   ├── dependencies.py    # DI providers
│   ├── models/            # Pydantic response/presentation models
│   ├── rest/              # JSON API: equity, indicators, timeseries, trades, chart data
│   └── ui/                # HTML routes: backtests, dashboard (Jinja2 + HTMX)
├── cli/
│   ├── main.py            # Click CLI entry point
│   └── commands/          # backtest, compare, data, history, report, reproduce, run, show, strategy;
│                          # live (+ live_start/status/reconcile/seal — `ntrader live …`)
├── core/                  # → see docs/agent/nautilus.md for engine details
│   ├── baselines/         # pure numpy random-entry baseline (every run vs seeded random longs);
│   │                      #   adapter.py is the one Nautilus-aware module (engine run → inputs)
│   ├── robustness/        # pure numpy/scipy: grids, Monte Carlo, bootstrap CIs, deflated Sharpe,
│   │                      #   sensitivity, sliced walk-forward (research MCP phase 4);
│   │                      #   portfolio.py: constant-mix of stored curves (phase 5a)
│   ├── strategy_registry.py   # @register_strategy decorator + StrategyRegistry
│   ├── strategy_factory.py    # StrategyFactory + StrategyLoader (dynamic import)
│   ├── backtest_orchestrator.py  # Preferred: takes BacktestRequest, handles persistence
│   ├── backtest_runner.py     # Legacy: MinimalBacktestRunner, direct params
│   ├── results_extractor.py  # Nautilus metrics + custom calcs (drawdown, CAGR, Calmar)
│   ├── mark_to_market.py     # daily equity from fills + bar closes; risk metrics computed from it
│   ├── session_equity.py     # Sealed paper session: trade rows → the same extractor (Epic 5)
│   ├── analytics.py / metrics.py / fee_models.py / position_sizing.py / risk_management.py
│   ├── fill_model.py / fill_models.py  # seeded make_fill_model; GapAwareFillModel + next-bar exec
│   ├── next_open.py       # opt-in next-bar-open entries: tagged order, stop/target from the fill
│   ├── benchmarks/        # buy_and_hold: backtest-only, NOT in StrategyRegistry (never live)
│   └── strategies/
│       ├── sma_crossover.py / sma_momentum.py  # Built-in strategies
│       └── custom/            # GIT SUBMODULE (private strategies)
├── db/                    # → see docs/agent/persistence.md
│   ├── session.py / session_sync.py   # Async (web) + sync (CLI) sessions
│   ├── exceptions.py / models/ / repositories/
├── mcp_server/            # Research MCP (stdio): python -m src.mcp_server
│   ├── server.py          # build_server + REGISTERED_TOOLS (pinned by test)
│   ├── tools/             # thin tool wrappers; failures returned as {code, message, fix}
│   ├── request.py         # spec → named-catalog BacktestRequest + config hash (one path)
│   ├── jobs/              # file-backed store + single-worker runner (process per job);
│   │                      #   recovery.py: one owning server (flock) + adoption of live workers
│   ├── studies/           # studies: holdout split, trial ledger, candidates, gates, scorecard;
│   │                      #   phase 4: batch.py (sweeps/breadth/walk-forward as analyses),
│   │                      #   variability.py (Monte Carlo), checks_robustness.py (G2/G3 rows);
│   │                      #   phase 5a: portfolio.py (candidate sleeve inside the held portfolio)
│   ├── analysis/          # reads of stored runs: trades, equity, regimes, bar export;
│   │                      #   phase 5a: sleeves.py (runs as sleeves, regime table side by side),
│   │                      #   correlation.py (get_sleeve_correlation)
│   ├── paper/             # paper loop: commands text, read-only session reads, band, drift
│   └── worker.py          # child process: load_from_catalog → orchestrator → verify row
├── models/                # Domain Pydantic models (request, result, trade, strategy)
├── services/              # → see docs/agent/data-pipeline.md
│   ├── data_catalog.py / data_service.py / data_fetcher.py
│   ├── ibkr_client.py / kraken_client.py
│   ├── exceptions.py / csv_loader.py / nautilus_converter.py
│   ├── backtest_persistence.py / backtest_query.py
│   ├── provenance.py      # git commit/dirty + compute_config_hash, stamped on every run
│   ├── session_service.py     # The session state machine (AR37) + sealed_run_id link
│   ├── session_seal_service.py  # `live seal`: stopped session → one paper run row; `--force` records open positions as open trades (Epic 5)
│   ├── session_conditions.py  # AR7's `session_conditions` keys a seal records (Story 5.4)
│   ├── seal_open_positions.py  # what a seal does with held positions/orders: dispositions, the open-trade row (Story 5.5)
│   └── reports/           # CSV, JSON, text exporters
└── utils/
    ├── logging.py         # structlog config + Nautilus LogGuard
    ├── config_loader.py   # YAML strategy config loading
    └── bar_type_utils.py / data_wrangler.py / error_formatter.py
```

## Data Flow

```
IBKR/Kraken/CSV → Parquet catalog → BacktestEngine → ResultsExtractor → PostgreSQL → Web UI
```

1. **Ingestion** — CSV / IBKR TWS / Kraken API → `nautilus_converter` / `kraken_client` → Parquet
2. **Routing** — `DataCatalogService` selects source (`catalog` → `ibkr` → `kraken` → `mock`)
3. **Execution** — Parquet → Nautilus `BacktestEngine` → fills/positions
4. **Extraction** — `ResultsExtractor`: Nautilus metrics + custom calcs (drawdown, CAGR, Calmar)
5. **Storage** — `BacktestPersistenceService` validates (no NaN/Infinity) → PostgreSQL
6. **Presentation** — PostgreSQL → FastAPI REST/UI → Jinja2 + HTMX + Tailwind

## Strategy System

Strategies register via decorator at import time:

```python
@register_strategy(name="sma_crossover", aliases=["sma", "smacrossover"])
class SMACrossover(Strategy): ...
```

**Alias resolution**: direct name → alias (case-insensitive) → fuzzy match (strips underscores/dashes).
**Discovery**: `StrategyRegistry.discover()` scans `src/core/strategies/` + `custom/` submodule.
**Config resolution**: CLI overrides → settings map → Pydantic defaults.
**Prefer** `BacktestOrchestrator` over `MinimalBacktestRunner` for new code.

## Docker & Infrastructure

`docker-compose.yml`: `postgres` (timescaledb:pg16), `redis` (7-alpine), `ib-gateway` (paper trading).
Feature specs: archived in `docs/Archive/specs/` (legacy speckit artifacts).

## Progressive Disclosure

Read the topic doc for your area of work:

| Working on... | Read |
|---------------|------|
| Nautilus engine, LogGuard, strategies | `docs/agent/nautilus.md` |
| Data loading, IBKR/Kraken, Parquet | `docs/agent/data-pipeline.md` |
| Futures margin, commission, sizing, returns | `docs/agent/futures-backtesting.md` |
| Spot FX pairs, instruments, USD conversion | `docs/agent/fx-backtesting.md` |
| FX end-to-end QA (2026-11-23): results, hand checks, open questions | `docs/agent/fx-qa-2026-11-23.md` |
| Spot crypto (Kraken): coin specs, instruments, account model | `docs/agent/crypto-backtesting.md` |
| `donchian_breakout` rules, configs, per-asset smoke runs | `docs/agent/donchian-breakout.md` |
| Web UI, HTMX, templates, charts | `docs/agent/web-ui.md` |
| Database, repositories, persistence | `docs/agent/persistence.md` |
| Regime calendar and attribution (versions, labels, hindsight rules) | `docs/agent/regime-attribution.md` |
| Random-entry baseline: what it mirrors, variants, reading the verdict | `docs/agent/random-entry-baseline.md` |
| Per-trade strategy metadata: the annotation port, normalisation, reads, upgrade | `docs/agent/trade-metadata.md` |
| Tests, fixtures, TDD | `docs/agent/testing.md` |
| Reviewing a PR or diff: blocking vs nitpick, high-risk invariants, what to ignore | `docs/agent/code-review.md` |
| Git, style, dependencies | `docs/agent/conventions.md` |
