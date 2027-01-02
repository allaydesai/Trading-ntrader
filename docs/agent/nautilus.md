# Nautilus Trader Reference

## LogGuard Pattern

Nautilus Trader's C/Cython logging subsystem **panics if initialized twice** in a process.
When `IBKRHistoricalClient` starts first, it initializes logging. If a `BacktestEngine` is
created later, it would try to re-initialize and crash.

**Solution** — `src/utils/logging.py` stores a module-level `_nautilus_log_guard`:

```python
_nautilus_log_guard: Any = None

def set_nautilus_log_guard(log_guard: Any) -> None:
    global _nautilus_log_guard
    if _nautilus_log_guard is None:
        _nautilus_log_guard = log_guard
```

Always call `set_nautilus_log_guard()` when creating a Nautilus component that initializes
logging. Never let the guard go out of scope — it must live for the process lifetime.

**Web context**: `init_logging()` called at module level in `src/api/web.py`.
**IBKR context**: `_guard_nautilus_logging()` context manager in `ibkr_client.py` prevents double-init.

**Symptoms of double-init**: Process crashes with "logger already initialized" panic — no
Python traceback, just a segfault or abort.

## C Extension Isolation

Nautilus uses C/Rust extensions that don't survive `fork()` cleanly. This causes:
- Segfaults in child processes
- Corrupted global state across tests

**Fix**: Integration tests run with `--forked` (pytest-forked) so each test gets a fresh
process. See `make test-integration`. Always double `gc.collect()` after engine disposal
(see `integration_cleanup()` fixture in `tests/integration/conftest.py`).

## BacktestEngine Lifecycle

`BacktestEngine` is **single-use** — it cannot be reset or reused after a run completes.
Create a new engine instance for each backtest.

**Prefer `BacktestOrchestrator`** (takes `BacktestRequest`, handles persistence) over `MinimalBacktestRunner` (legacy, direct params).

`engine.dispose()` empties the engine's cache (since 1.231): read orders and positions first.

### Bar timestamps

The engine orders data and sets its clock by `ts_init`, and processes data before any timer
due at the same timestamp. Nautilus' convention, and this repo's importers, stamp a bar at
its **close** (`ts_event == ts_init == close`; rules and the catalog rebuild in
`docs/agent/data-pipeline.md`, "Bar timestamps"). A bar stamped at its open is seen one bar
early: time-of-day logic and internal aggregation then have one bar of look-ahead.

### Engine Setup Sequence (Strict Order)

The engine must be configured in this exact order. Violations cause cryptic errors:

```python
config = BacktestEngineConfig(trader_id=TraderId("BACKTESTER-001"))
engine = new_backtest_engine(config)  # src.core.backtest_venue: our risk statistics too

# 1. Add venue FIRST (before instrument)
engine.add_venue(venue=venue, oms_type=OmsType.HEDGING,
    account_type=AccountType.MARGIN, starting_balances=[Money(1_000_000, USD)],
    fill_model=fill_model, fee_model=fee_model)

# 2. Add instrument (venue must exist)
engine.add_instrument(instrument)

# 3. Add data
engine.add_data(bars)

# 4. Add strategy (last, after all data)
engine.add_strategy(strategy=strategy)

# 5. Run
engine.run()
```

### Result Extraction

Extract results **before engine goes out of scope**:

```python
# Portfolio metrics
analyzer = engine.portfolio.analyzer
# NOT analyzer.get_performance_stats_returns(): since 1.221 its Sharpe, Sortino and volatility
# leave out days with no close, so a strategy that trades rarely reads far too good. Since 1.231
# analyzer.returns() is the account's daily return; the per-trade series is position_returns().
stats_returns = performance_stats_returns(analyzer)  # src.core.metrics: Sharpe, Sortino, etc.
stats_pnls = performance_stats_pnls(analyzer, USD)  # PnL metrics; the stock expectancy of
# 1.231 skips break-even trades. A run that ended holding a position reads differently from one
# stored on 1.221, which dated the open trade 1970 and so diluted the Sharpe over ~50 idle years

# Key metric keys
sharpe = stats_returns.get("Sharpe Ratio (252 days)")
sortino = stats_returns.get("Sortino Ratio (252 days)")
# NOT stats_returns["Profit Factor"]: that sums price-only realized_return, so commission
# and size never move it. The stored figure is net: src.core.metrics.net_profit_factor
profit_factor = net_profit_factor(analyzer.realized_pnls(USD))
total_pnl = stats_pnls.get("PnL (total)")

# Account balance
account = engine.cache.account_for_venue(venue)
final_balance = float(account.balance_total(USD).as_double())

# Trade history (closed positions only, not open)
closed_positions = engine.cache.positions_closed()
positions_report = engine.trader.generate_positions_report()
```

**Custom metrics** calculated by `ResultsExtractor` (Nautilus doesn't provide): max drawdown, CAGR, Calmar ratio, max drawdown duration. Starting balance must be passed separately.

**The analyzer is primed by `BacktestEngine.end()` only.** `PortfolioAnalyzer.calculate_statistics(account, positions)` is called in exactly one place in the 1.231 wheel — `BacktestEngine._log_post_run`, with `cache.positions() + cache.position_snapshots()`. Nothing on the live path calls it, so a `TradingNode`'s analyzer is empty: unprimed, every statistic reads `None`. `calculate_statistics` reads only `account.starting_balances()`, `account.balances_total()` and `account.events`. For a live host, use `LiveHost.settle` (`src/core/results_extractor.py`, Story 5.1). It primes a copy of the analyzer from the session's own legs and a realized-P&L ledger — never from IB's `AccountState`, whose total is `NetLiquidation`.

**A NETTING cache is not a complete record of closed legs.** Every production backtest venue is HEDGING (one position per round trip), so the backtest path never meets any of this:

- **Re-entry after flat.** The engine calls `cache.snapshot_position()` (a pickled copy with id `{position_id}-{uuid4}`, kept in an in-memory dict), then reopens the same object in place. `positions_closed()` never returns the snapshots.
- **Flip in one order.** `ExecutionEngine._flip_position` calls `_open_position(instrument, None, …)`, which builds a *new* `Position` and overwrites the closed one in `cache._positions`. Since 1.231 the closed leg is snapshotted first, as on a re-entry (up to 1.221 it was simply gone). Pinned by `test_a_netting_flip_keeps_its_closed_leg_as_a_snapshot`.
- **Redelivered closing fill.** Since 1.231 it is ignored with a warning (up to 1.221 the closed leg was snapshotted twice).
- **Reduce-only fill with nothing to reduce.** Since 1.231 the engine logs an error and opens no position, although the broker did trade. Story 4.3's position cycle is what notices.
- **Restart.** Snapshots are never written to the cache database, and a Redis-loaded position replays to its current leg.

So a session's closed legs are complete only in the `trades` table (one row per `PositionClosed`).

### Venue Configuration

```python
venue = Venue("SIM")  # mock data
venue = bars[0].bar_type.instrument_id.venue  # real data (e.g., "NASDAQ")
```

The venue must match between instrument, bars, and engine setup.
`BacktestOrchestrator` tracks `_venue`, `_backtest_start_date`, `_backtest_end_date` since Nautilus doesn't retain them.

### Changed in 1.231

- **Bar steps.** A step must divide its unit and be smaller than it: `60-MINUTE` and `45-MINUTE` raise; use `1-HOUR`.
- **Internal bars.** A first source bar stamped exactly on a window boundary closes a window of its own. 1.221 folded it into the next one. Later bars are the same.
- **Bracket exit filled in part.** The other exit shrinks to the quantity still open. 1.221 cancelled it, which left the rest without a stop.
  **If the second exit then also fills only in part**, 1.231 cancels it and the remainder is held with no stop
  (an upstream defect, backtests only; it needs two bars too thin for the order). Pinned in
  `tests/integration/core/test_default_fills.py`.

### Fill and Fee Models

```python
from src.core.fee_models import IBKRCommissionModel
from src.core.fill_model import make_fill_model

fill_model = make_fill_model(request.fill_seed, kind=request.fill_model)  # seeded
fee_model = IBKRCommissionModel.from_settings(settings)  # commission + SLIPPAGE_PER_SHARE
```

`make_fill_model` gives Nautilus' `FillModel(0.95, 0.95, 0.01)`, seeded. A YAML config can
ask for `backtest.fill_model: gap_aware` (`configs/riptide.yaml` does): `GapAwareFillModel`
(`src/core/fill_models.py`) with the same probabilities, plus **next-bar execution** at the
venue. A stop gapped through overnight fills at the bar's open, a limit already marketable at
the open fills at that open (see "Limits across a gap" below), and a market order tagged
`NEXT_OPEN_TAG` or the older `MOO_EXIT_TAG` sent on bar T fills on bar T+1 at its open, with
T+1's timestamp. A fill model alone cannot do that (it only reprices a fill that happens on T;
an empty book rejects the order), so `backtest_venue.py` adds a 1 ns `LatencyModel` and
`NextBarExecutionModule`, which releases in-flight commands at the start of each bar, before
its prices are matched. The orchestrator calls `bind_fill_model(fill_model, engine, bars)`.
Caveats: an untagged market order on such a venue fills at T's close but is stamped T+1; a
next-open order on the final bar does not fill, nor does a close sent from `on_stop` unless it is
tagged `RUN_END_TAG` (buy-and-hold's is; it then fills at the last close, unless its cancel was
requested first; the tag does nothing on a limit or stop); a stop
already through the market when it
arrives is rejected, as Nautilus does by default (the strategy receives `OrderRejected`).
An order tagged only `MOO_EXIT` behaves exactly as it did before `NEXT_OPEN` existed.

**Limits across a gap.** Nautilus fills a resting limit the market moved through at its limit
price. When the bar opens beyond it (a long's 243.50 target on a bar that opens at 250 and trades
249-252), that is a price the bar never traded. On a gap-aware venue a `LIMIT` already marketable
at the open fills at the open, in full, snapped to the tick but never past its limit. That holds
for resting limits, bracket targets on their entry bar (entry and target both fill at the open)
and limits arriving with the bar. Pinned in `tests/integration/core/test_gap_aware_fills.py`.
- A limit passive at the open fills at its limit price when touched. So does one activated later
  in the bar (the target of an entry triggered intrabar): it was not live at the open. The target
  of a stop entry that triggers *at* the open fills at the open too.
- A limit a timer sends while the bar trades cannot have that earlier open, and the price when it
  was sent is unknown: if marketable at the open, it fills at the worst price of the bar, bounded
  by its limit. So does the target of a stop entry sent that way.
- A cancel or modify a timer sends after the open is too late for a limit that was live and
  marketable at it: the limit fills at that open first, stamped with the timer's time. This needs
  a certain open time: a daily bar stamped at its session close, or an intraday bar that directly
  follows the last one. Otherwise (IBKR's daily stamp, the first intraday bar after a break) the
  command holds, since the open may not have been known yet. A GTD limit that expired before the open does not fill at it.
- A time alert between bars makes Nautilus release queued commands with no bar to match. A limit
  released that way rests until the next bar and fills at its open if marketable there, as it
  would without the alert. One that is not marketable there keeps resting (without the alert, an
  untagged one is matched on arrival at the previous close), and an IOC/FOK one is cancelled.
- A cancel or modify sent on the signal bar is queued behind the submit. The limit rests until
  that command is processed, so a cancelled one does not fill first (one "no fills from book"
  error is logged).
- A resting limit *exactly at* the open is a touch, so `prob_fill_on_limit` (0.95 in
  `make_fill_model`) still decides it: Nautilus draws that before asking the model for a price.
- The margin gate checks an entry at its limit or trigger price. A gapped sell-limit entry fills
  higher, so on spot FX its notional and margin can exceed what was checked by the size of the
  gap, as a gapped stop entry's already can.
- An IOC/FOK limit not marketable at the signal bar's close is cancelled on arrival by Nautilus
  before the fill model is asked, even if the bar opens beyond it.
- The limit child of a `NEXT_OPEN` entry is never matched against the signal bar's close; if not
  marketable at the open it rests. `OrderFactory.bracket` makes the target post-only by default,
  and Nautilus rejects a post-only limit that is marketable on arrival (the signal bar's close is
  already beyond it, or its entry triggered beyond it) before the fill model is asked: pass
  `tp_post_only=False` if a target can sit there.
- Stop-limit, limit-if-touched and trailing orders keep Nautilus' logic, as does every order on
  the default fill model. The configured one tick of slippage still applies on top.

**Next-bar-open entries (opt-in, no look-ahead).** A strategy that decides on bar N's close
and must enter at N+1's open uses `src/core/next_open.py`: `next_open_market_order(...)` for
the entry (tagged `NEXT_OPEN`), `bracket_from_fill(instrument, side, event.last_px,
stop_distance, target_distance)` in `on_order_filled` for a stop and target snapped to the
tick toward the fill, and `filled_after_signal(order, event)` (judged from the submit time) to
catch a run without `fill_model: gap_aware` (the entry then fills at N's close). Both halves
are needed: the tag and the gap-aware config. Only `NEXT_OPEN` orders get the rules below.
Edge cases (tests in `tests/integration/core/test_next_open_entries.py`):

- **Gaps:** the fill is N+1's open wherever it gapped, snapped to the instrument's
  `price_increment` (`snap_against`; nearest tick, a half tick against the order; bar opens
  kept exact as `Decimal`). Place stops from the fill, not the signal close. The open is the
  reference price: `make_fill_model`'s one tick of slippage (probability 0.01) still applies
  on top, as to every market fill.
- **Submit the stop and target reduce-only, tied to the position.** In `on_order_filled`,
  build both legs with `reduce_only=True` and `submit_order(..., position_id=event.position_id)`
  (the HEDGING venue needs the position id for a reduce-only order), so neither can open a
  reverse position: Nautilus cancels a reduce-only leg that would increase exposure once the
  position is flat. `OrderFactory.stop_market` / `limit` set no OCO link, so when one leg
  fills, cancel the other. The worked example is in the `src/core/next_open.py` docstring.
- **Stops and targets from the fill activate on the following bar.** The entry fills as N+1
  starts; what `on_order_filled` submits is in flight like any other command and reaches the
  venue at the start of N+2. Bar N+1's high, low and close are therefore not protected: a
  stop N+1 trades through but closes back above is still working on N+2 (and fills at N+2's
  open if N+2 gaps through it), and a stop N+1 has already closed through arrives triggered
  and is **rejected**, leaving the position open. Handle `OrderRejected` (for example with a
  next-open exit), and allow for this one-bar gap in protection when sizing. **Tag limit
  targets placed from the fill with `NEXT_OPEN`** (`tags=[NEXT_OPEN_TAG]`): such a limit is
  matched only against prices of a bar it was live for. On arrival (the book still holds
  N+1's close, whichever venue or timer drained the queue) it gets no liquidity and rests, so
  a target N+1 closed through does not fill at that stale close; it fills only if N+2 reaches
  it. An IOC/FOK tagged target is cancelled on arrival, even if N+2 opens beyond it. Nautilus logs one `Cannot fill order:
  no fills from book` error for that arrival (expected, not a data problem). An untagged limit
  keeps the venue's existing behaviour: matched on arrival against N+1's close, a price that can
  lie outside N+2's range. Tagged or not, a resting (GTC) target already marketable at N+2's
  open fills there.
- **To protect the entry bar, send the stop with the entry.** The children of an order list whose
  entry is tagged `NEXT_OPEN` are released with it and matched against N+1's own prices, so the
  one-bar gap above does not apply. Use `order_factory.bracket(..., entry_tags=[NEXT_OPEN_TAG])`,
  or for a stop with no target an `OrderList` of the entry (`contingency_type=OTO`, linked to the
  stop) and the stop (`parent_order_id` = the entry); the factory's bracket always adds a target.
  If N+1 opens beyond the stop, entry and stop both fill at that open. The trade-off: the levels
  are set from bar N, before the fill is known, so the risk per share differs from the plan by the
  gap. Pinned in `tests/integration/core/test_next_open_brackets.py`.
- **Next-open orders sent from a fill callback** fill at the following open (N+2), like any
  next-open order sent at N+1.
- **No next bar:** an entry on the last bar stays `SUBMITTED`, never fills, opens nothing.
- **A timer between bars:** Nautilus drains every venue's queue after each timer callback. A
  next-open order released that way has no bar at the clock: it is **rejected** (never filled
  at N's close). Strategies using next-open orders should not run time alerts or
  internally aggregated bars that fire between their signal bar and the next bar.
- **Sent after the next bar opened:** bars are stamped at their close, so a bar opens before
  the engine reaches it. `GapAwareFillModel.opened_by` takes the open as one step before the
  close (intraday) or, for a daily bar stamped at its session close as the importers stamp
  it, one session before (US equity 6h30m, CME 23h, FX 24h, crypto a UTC day). A US equity
  bar stamped like IBKR's daily bars (`D 23:59:59.999999999` UTC) opened by `D 00:00` UTC, so
  a weekly entry at Monday 00:00 UTC fills at Monday's open. Any other daily stamp (a generic
  CSV's end of UTC day, an open stamp) or instrument takes 24h. A next-open entry or cancel counts only when sent at or
  before that open: one a timer sends while the bar trades (a noon alert on a daily equity
  bar) is rejected, never filled at the bar's earlier open
  (`tests/integration/core/test_next_open_close_stamped.py`).
  An order tagged only `MOO_EXIT` sent after its release bar opened (a coarser bar in a
  mixed-timeframe run) is not repriced to that open either: it takes the default fill.
- **Cancelled signal:** `cancel_order` before N+1 is processed (on bar N, or from any handler
  at N's timestamp) ends the order `CANCELED` with no fill, whichever venue's bar drains the
  queue first. A cancel requested after N+1 has started (for example from another next-open
  order's fill callback) is too late: the order fills at the open, as a market-on-open order
  would. The submit and the cancel are both in flight and a market order matches on
  arrival, so `GapAwareFillModel` cancels the order at its matching engine when the submit
  arrives and offers it one fill of zero quantity. (Not an empty book: since 1.221 the engine
  answers a market order whose simulated book yields no fills from the venue's own book, which
  is the stale price being refused.) Side effect: the strategy then also receives an
  `OrderCancelRejected` ("not found") for the queued cancel. A cancel sent
  from a time alert between N and N+1 (whose drain reaches the venue before N+1 exists) is
  honoured the same way.
- **Auction time in force:** `next_open_market_order` refuses `AT_THE_OPEN` / `AT_THE_CLOSE`
  (the simulated exchange never fills auction market orders); the tag is the mechanism.
- **Spot FX and spot crypto on a gap-aware venue:** the margin gate refuses `NEXT_OPEN`
  entries (`FX_`/`CRYPTO_MARGIN_NEXT_OPEN_UNCHECKED`): their margin moves with price and the
  fill price is unknown at submit, so a gapped open could buy more than the cash. Futures
  (margin per contract) and equities are allowed; next-open exits are allowed everywhere. On
  the default fill model the order fills at once and is margined like any market order.
- **Weekly bars from daily bars:** subscribe to `<id>-1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL`;
  an entry on a weekly bar fills at the first daily open after that week (the following
  Monday's open). The daily bars must be stamped at their close, as the importers stamp them
  (`docs/agent/data-pipeline.md`, "Bar timestamps"); a bar stamped at Monday 00:00 UTC (a
  crypto daily open in a catalog not yet rebuilt) is folded into the week that just closed,
  because Nautilus processes data before a timer at the same timestamp.
  The weekly bar fires at Monday 00:00 UTC: an equity entry fills at Monday's 09:30 open; a
  CME or FX entry is rejected (Monday's session opened on Sunday evening, before the order).

**Fill model in the research MCP.** `submit_backtest` and `validate_config` take `fill_model`
(`default` | `gap_aware`); the MCP does not read a config's `backtest` section, so a strategy that
enters at the next open needs it said. A study has one model, given to `create_study` and used by
every run made for it (in-sample, sweep, out-of-sample, walk-forward, breadth, cost stress,
benchmark); a different one on a study run is `study_mismatch`. The candidate records it, and
`reproduce_run` rebuilds it from the snapshot. `default` is never part of a config or candidate
hash, and a snapshot without the field means `default`.

Backtest only: IBKR does not read the tag. A live next-open entry needs a market-on-open time
in force (not built).

`SLIPPAGE_PER_SHARE` (default 0) adds a fixed per-share cost to every equity fill on top of
the capped commission. It never applies to a futures contract (see
`docs/agent/futures-backtesting.md`).

## Strategy Config Pattern

Each strategy defines a `StrategyConfig` subclass with Pydantic-validated parameters.
The `@register_strategy` decorator links the config class to the strategy:

```python
@register_strategy(
    name="sma_crossover",
    aliases=["sma", "smacrossover"],
)
class SMACrossover(Strategy):
    ...
```

**Strategy lifecycle**: `on_start()` → `on_bar()` → `on_stop()` → `on_dispose()`.
**Extract pure logic** into framework-free classes (e.g., `SMATradingLogic`) for testability.
**Position sizing**: Must respect instrument precision (fractional crypto, whole equities).

`StrategyFactory.build_strategy_params()` resolves parameters via:
overrides → settings map → Pydantic defaults.

Config and parameter validation happen separately — a strategy can be registered without a config class.

For data sources and exchange clients, see `docs/agent/data-pipeline.md`.

### Warming indicators from history (Story 4.4)

Both built-ins warm the same, mode-agnostic way (AR40 — never `if self.is_live:`):
`on_start()` calls `register_indicator_for_bars(...)` for each indicator, then
`request_bars(bar_type, start=now - warmup_lookback(bar_type, period), callback=...)`;
the callback records the crossover baseline and calls `subscribe_bars` **last**.
`tests/unit/strategies/test_strategy_warmup_shape.py` enforces that shape. Measured
facts (`nautilus-trader 1.220.0`, still holding on 1.231.0) that bite:

1. **A registered indicator is fed by `Actor.handle_bar`, before `on_bar`.** Feeding
   it again inside `on_bar` counts every bar twice; calling `on_bar` directly in a
   test no longer moves it — drive `handle_bar`.
2. **History reaches `on_historical_data`, never `on_bar`**, so crossover state
   (`_prev_*`) has to be set in the callback or the strategy is warm but deaf for a bar.
3. **In a backtest the request is answered with nothing, synchronously**, inside
   `on_start` (no `DataEngine` catalog is registered) — backtests behave exactly as
   before. A test harness with **no** `DataEngine` behind its bus never answers at
   all, and the strategy never subscribes: give it one.
4. **Live, the IB adapter can finish a request without ever calling the callback**
   (missing contract, empty or timed-out history, a same-second duplicate). The
   runner's `WarmupWatch` (`src/core/live_session_warmup.py`) bounds that wait and
   contains the strategy (`warmup.failed`) instead of leaving it silent.
   A strategy that raised on a history bar is contained by the guard, and the answer still
   arrives; the watch then fails its warm-up too, so it never counts as started.
5. **Ask in whole days for `>= 1 minute` bars.** The adapter sends a sub-day span as
   seconds, and a seconds window ending pre-open returns nothing — see
   `src/core/strategy_warmup.py`.
6. **The history/live seam** (Story 4.5, PO ruling B). A live bar the history
   already held (IB republishes bar X on X+1's first update) is dropped by the
   watch — `warmup.seam_duplicate_dropped` — and a bar published while the
   request was in flight, which the strategy never saw, is named, one
   `warmup.seam_gap` WARNING each, **never replayed**. The watermark comes from
   the history bars themselves, not `cache.bar()`, which mixes in live bars.
   Since 1.231 each history bar arrives as `handle_bar(bar, True)` (before, the
   list came through `handle_bars`, which is gone), so **any wrapper of
   `handle_bar` must accept and pass on that second argument**: one that does
   not leaves every indicator cold.

## Live Session Cache (Redis)

A live paper-trading session's engine state lives in Redis, namespaced per
session. `src/core/live_cache.py` builds the `CacheConfig`;
`src/core/live_trader_id.py` derives the `trader_id` that names the namespace
(`PAPER-<8 hex of session UUID>`). Keys land as
`trader-PAPER-a1b2c3d4:general:<key>`.

**Redis is a disposable cache. IBKR is authoritative.** It holds engine cache
state — orders, positions, accounts, instruments — all of which is rebuildable
from the broker. Flushing it loses no system of record: closed trades are in
PostgreSQL and session identity is in `trading_sessions`. A conflict between
cached state and broker state is detected and resolved at every session start
by the `reconcile` phase — see "Startup Reconciliation" below (Story 4.2, FR35,
AR25).

Four things that bite:

1. **An unreachable Redis hangs forever, it does not raise.**
   `CacheDatabaseAdapter.__init__` blocks indefinitely and
   `DatabaseConfig(connection_timeout=...)` does not bound it. `NautilusKernel` builds that
   adapter eagerly, so `TradingNode(config=...)` inherits the hang. Always call
   `check_redis_reachable()` first — `build_trading_node()` already does.
2. **Three `CacheConfig` fields decide the namespace, and all three are silent
   defaults**: `use_trader_prefix=True`, `use_instance_id=False`,
   `flush_on_start=False`. `use_instance_id=True` sends every restart to a new
   namespace (it is a fresh UUID4 per process); `flush_on_start=True` wipes it.
   `build_cache_config()` passes all three explicitly — do not "tidy" them away.
3. **Writes are asynchronous.** `add()` then `keys()` on the same open adapter
   returns `[]`. `close()` is what makes a write readable.
4. **`flush()` is `FLUSHDB`** — it clears the whole database, not the trader's
   namespace. Never call it in a test against a developer's Redis.

`DatabaseConfig` at 1.231.0 has no database-index field, so `REDIS_DB` cannot be
honoured; `RedisSettings` refuses any non-zero value rather than ignoring it.

## Reading Broker State (Story 4.1)

To ask IBKR what the account actually holds, call
`await src.core.live_broker_state.read_broker_state(node)` on the node's loop. It
returns a `src.models.broker_state.BrokerState` (positions, and cash as
`TotalCashValue`), or raises `BrokerStateUnavailableError` with a reason. A flat
account is `positions == ()`, which is a success; a failure never returns a state.

Do **not** reach for the obvious Nautilus APIs. Each of these was measured against
1.220.0:

- **`get_positions` / `generate_position_status_reports` do not say why they failed.**
  Up to 1.221 the adapter's `get_positions` returned `None` for a timeout, a lost
  connection *and* an empty account; since 1.231 an empty account is `[]`, and `None`
  is still either failure. `reconcile_execution_state` counts a client whose mass status raised as
  reconciled. So "Execution state reconciled" proves nothing about positions. The
  reader classifies IBKR's answer from the adapter's own `OpenPositions` request
  future instead: a list is `positionEnd`, and `ConnectionError` is a dropped
  socket. A *cancelled* future means some awaiter's `wait_for` gave up on the
  request: normally the adapter's own request timeout (60 s), though any cancelled awaiter
  has the same effect. Either way IBKR's answer never arrived. A cancelled
  awaiter also leaves the dead request registered, so every later
  `get_positions` fails immediately (`deferred-work.md`, story-4.1 review).
- **`cache.account(...).balance_total()` is not cash.** The IB adapter sets
  `total = NetLiquidation`. (Up to 1.220 it substituted a literal `400000` when
  maintenance margin exceeded half of that; 1.221 fixed it.) Cash is the
  `TotalCashValue` tag in the exec client's in-memory `_account_summary`. The
  `accountSummary:<acct>` general-cache key holds the same data, but it is
  Redis-persisted, so after a restart it serves the previous process's values.
- **Never `wait_for` an adapter request you might share.** Cancelling
  `get_positions` cancels the `OpenPositions` future that Nautilus's own
  reconciliation may also be awaiting. Its joiner then gets `CancelledError`, a
  `BaseException` that `generate_mass_status`'s `except Exception` does not
  catch. Wait with `asyncio.wait(..., timeout=...)` and leave the request alone.
- **`provider.get_instrument(contract)` raises `ValueError`** for a contract it
  cannot resolve. The reader keeps such a position as `IB-CONID-<conId>` rather
  than dropping it, and does the same if a provider ever returns no instrument.
- **ibapi's "unset" sentinels arrive as values.** `UNSET_DOUBLE` is
  `sys.float_info.max`, and the decoder returns `UNSET_DECIMAL` (`2**127-1`) for
  an empty field. The reader treats an unset average cost or cash value as
  absent, and refuses an unset quantity.

The operator surface is `scripts/diagnostics/live_node_probe.py
--read-broker-state` (Procedure P15).

**Finding the client: `cached_ib_client(settings)`** (`src/core/live_connection_probe.py`), never a
hand-built `IB_CLIENTS` key. The key's shape changed in 1.221 and again in 1.231 (now `(host, port,
client_id)`), and a stale key reads as "no client": the account gate refuses every session and the connection reads as down. Seed test
doubles with `ib_client_cache_key`; `TestTheAdaptersOwnCacheKey` checks it against the adapter.

### Reading a session's engine cache (Story 4.6)

To read what a session *believes* it holds, from outside any node, call
`src.core.live_session_view.read_session_view(session_id, account, redis)`. It
returns a `src.models.reconciliation.SessionView` (net open quantity per
instrument, and the last `TotalCashValue` the session's engine received), or
raises `SessionViewUnavailableError`. This is the local side of `ntrader live
reconcile`. The `trades` table cannot be that side: it holds closed round trips
only, so a trades-derived position is always flat.

Each point below was measured against 1.220.0:

- **Load-only reads are write-free.** A fresh `CacheDatabaseAdapter` on the
  session's `trader_id`, calling only `keys` / `load_position` / `load` (plus
  `close()`; the set is pinned by a test), issues
  `SCAN`, `LRANGE`, `GET`, `MGET`, `INFO` and `CLIENT SETINFO`. The namespace
  stays byte-identical, and constructing the adapter does not initialise C
  logging. **Never** call an adapter `add*` / `update*` / `delete*` /
  `heartbeat` / `snapshot*` / `index_*` on a session's namespace. `flush()` is
  `FLUSHDB` on the *whole* database.
- **An unreachable Redis hangs the adapter's constructor forever.** Run
  `check_redis_reachable` first.
- **`load_positions()` silently drops a position whose instrument key is
  missing.** `load_position` returns `None`, and the dict just lacks it. The
  reader enumerates `keys("positions:*")` itself and fails loudly instead.
- **Replay is correct across reuse of a position id.** A NETTING close then
  reopen, or a flip, appends to one fill list. `Position.apply` resets at FLAT,
  so the replay ends on the current leg.
- **Nautilus's Rust-side `load_all()` returns no positions** for data the Python
  adapter wrote. That is a silent flat, so do not use it.
- **The serializer needs `msgspec`.** The reader builds `MsgSpecSerializer`
  exactly as `NautilusKernel` does. `msgspec` is declared in `pyproject.toml`
  for this reason; it was already a hard requirement of `nautilus-trader`.
- **The summary key embeds the raw account** (`general:accountSummary:<acct>`).
  Never log a key name. The account there, and on every position, is the
  builder's normalised form (`TWS_ACCOUNT.strip().upper()`), so look it up the
  same way.
- **`SCAN` may return a key twice.** Dedupe position keys before netting;
  Nautilus's own `load_positions` dedupes by id.
## Startup Reconciliation (Story 4.2)

Nautilus's own startup reconciliation stays switched on
(`EXEC_ENGINE_RECONCILIATION = True`) and runs **inside `node:connect`**:
`start_async` does engines-connected → reconcile → emulator → portfolio →
`trader.start()` in one coroutine (`system/kernel.py:1008-1027`), and returns
early, leaving the trader unstarted, if it reports failure. The `reconcile` phase
(`src/core/live_startup_reconcile.py`) therefore **verifies and completes** that pass,
after `gate:account` and before any strategy exists. It never re-runs it.

Five measured facts (1.220.0, Story 4.2 Task 1; re-checked on 1.231.0) that shape it:

1. **The framework's "Execution state reconciled" proves nothing about a flat
   instrument.** A position cached on an instrument the broker sends no row for is
   never touched, and the pass still reports success. (Up to 1.221 the sweep of cached
   positions skipped it; 1.231 asks the venue and takes "no report" as "no difference".) That is the `p7-fill-0901` phantom. A row IB does
   send with quantity zero is a `FLAT` report since 1.221 (1.220 skipped it): the
   pass then nets the phantom with `EXTERNAL`, and the strategy still believes
   it. So the phase compares the cache against `read_broker_state`, never
   against the framework's log line.
2. **Every framework correction is attributed to a synthetic owner**, `EXTERNAL`.
   (Up to 1.221 a net correction had an owner of its own, `INTERNAL-DIFF`. A position
   cached then keeps that name, so both ids count as synthetic.) Under NETTING the
   correcting fill lands in that owner's position (`{instrument}-{strategy}`), **never
   a strategy's**. Under Nautilus's defaults a normal mid-position restart therefore
   trades a phantom `EXTERNAL` round trip, because the IB adapter fabricates a
   `FILLED` order report per broker position. Since Story 4.5 the session's engine runs with `filter_unclaimed_external_orders=True`
   (enforced by the phase), so the fabricated order is dropped and the restart
   leaves only the strategy's own position — see "Resuming Mid-Position" below.
3. **Without the broker's average price, a correcting fill is priced 0.** The
   phase always passes `avg_px_open` when IBKR reported one.
4. **`reconcile_execution_report` returns `True` for an instrument excluded by
   `reconciliation_instrument_ids`**, having done nothing. That is why the phase
   re-reads and re-compares after correcting.
5. **1.231 can mistake an old fill for the correction it needs.** Before fabricating
   the correcting order it looks for any cached `FILLED` order of the same side,
   quantity and price, and reuses it, which changes nothing. A 2:1 split of a position
   opened in one fill matches the strategy's own entry. `build_trading_node` switches
   the search off (`src/core/live_exec_order_reuse.py`).

The phase's rules:

- **Internal position state** is the cache's net signed quantity per
  instrument, over every open position, compared exactly with the broker's.
- **A strategy's own position that the broker does not cover refuses the
  start.** This is the PO's 2026-09-27 ruling, narrowed by Story 4.7's
  coverage rule (PO, 2026-09-28): the broker holds fewer shares in the
  strategy's direction, none, or the opposite side. The framework cannot
  rewrite it (fact 2), and a started strategy would act on it: `sma_crossover`
  closes it, which is a real order against the broker. The refusal names the
  likely cause. A strategy position the broker holds *more* of is not refused
  — see "Corporate actions" below — but the excess is unowned, and Story 4.5's
  per-strategy resume check (PO ruling 2026-09-28) refuses the strategy on that
  instrument; see "Resuming Mid-Position". That check's startup exemption also
  lets a covered row through when strategies hold both sides of one instrument.
- **Anything else is corrected broker-ward** through
  `exec_engine.reconcile_execution_report(PositionStatusReport)`, and must then
  re-compare clean.
- **A holding the adapter cannot express is named, not refused** (Story 5.7, PO
  ruling D2, "same-symbol rule everywhere, name the rest"). Two shapes:
  - **An unresolved contract** (`IB-CONID-*`: a bond, a warrant, a BAG, a
    delisted symbol) refuses the start (`unresolvable_discrepancy`) only when
    its symbol is *held*: one a cached position (any owner) is held under —
    that row could be the holding the cache reads as "broker 0" — or one an
    instrument the session's strategies trade is (code review R1, PO ruling
    2026-10-07: a flat strategy must not buy on top of a holding it cannot
    see). Any other unresolved row is logged `resolution=unresolved` once and
    left out of the judgement. The match is the D1 normaliser (`BRK B` ≡
    `BRK-B`), on the symbol before the instrument id's **last** dot
    (`BRK.B.NYSE` is `BRK.B`). A row with no symbol matches whenever anything is
    held (fail closed), and its refusal says so rather than claiming a match.
  - **A broker quantity the instrument's size precision cannot express** (a
    DRIP's `+22.5` against a whole-share equity) is judged **truncated toward
    zero** to whole steps of `10**-size_precision`, and the remainder is named
    once (`reconcile.inexpressible_remainder`, WARNING, both quantities and
    `size_step`). The step is `size_precision`, never `size_increment`:
    `make_qty` rounds to the precision, and an increment can be coarser (FX,
    futures, lots), so truncating to it would cut an exact `150` to `100` (code
    review R2). It is never
    rounded: `Instrument.make_qty` rounds half-even, so it reads `23.5` as `24`,
    a share the account does not hold. Nautilus's own pass inside
    `node:connect` imports a whole extra share for that half
    (`EXTERNAL +1`, measured 2026-10-07; the IB adapter builds its report
    at the string's precision). The phase corrects that down like any other net
    disagreement. Records that *report* the broker (`reconcile.ok`'s
    `instruments`, the resume check's `broker_quantity`) keep its exact read.
    `reconcile.ok` carries `inexpressible_remainders`. `live reconcile` stays
    exact: the half share is a discrepancy there, exit `5` (FR36).

The records are `reconcile.discrepancy` (`resolution` is `framework`, `broker`,
`covered`, `unresolved` or `refused`), `reconcile.inexpressible_remainder` and
`reconcile.ok`. A refusal is `ReconciliationFailedError`, exit 1.

**Operator remedy for a refused start** (`strategy_position_contradicted`):
create a new session for the strategy. The alternative is clearing the
session's engine cache. That cache is disposable by architecture (D2): delete the
session's `trader-PAPER-<id>:*` keys with the process stopped. Doing so also
loses the restored client-order-id counter (Story 3.4), so prefer a new session.
Never use `flush()`, which is `FLUSHDB`.

**Orders are not checked here.** The phase counts the cache's open orders
(`open_orders`) but never asks IBKR about them, and Nautilus's own pass inside
`node:connect` reconciles only orders IBKR's report contains. An order `ACCEPTED`
before a restart and filled or cancelled at IBKR meanwhile stays `ACCEPTED`
through startup. The running session clears it; see "Stranded orders (Story 4.8)"
below.

## Runtime Reconciliation (Story 4.3)

Nautilus's one continuous task (`_continuous_reconciliation_loop`, created in
`LiveExecutionEngine._on_start`) runs the **in-flight sweep** — on for the whole
session since Story 3.4 — and two checks that are off unless given an interval: open
orders (`open_check_interval_secs`) and, new in 1.231, positions
(`position_check_interval_secs`). We leave both off: our own cycle owns positions, and
two correctors would race. So runtime alignment is split three ways:

1. **Orders — native.** The in-flight sweep queries the venue for a
   `SUBMITTED`/`PENDING_*` order gone quiet and resolves it locally; it never
   resubmits. Since 1.221 the sweep starts 10 s after startup reconciliation
   finishes, and it asks about one order at most once per 5 s threshold, so an
   order the venue never answers for is resolved locally after about 35 s (15 s on
   1.220). The **open-order check stays off** (PO ruling, 2026-09-27): with
   it on, a cached order the sweep already cancelled locally, which IB still
   lists open, is never corrected — the engine republishes an `OrderAccepted`
   for it on every check, forever (`execution/engine.pyx:1165-1178` publishes
   even after `apply` fails). The measured reason lives in
   `live_node_builder.py`'s comment; a canary in
   `test_live_runtime_reconcile_engine.py` pins it.
2. **The IB adapter's own position-update reports — switched off**
   (`src/core/live_exec_position_reports.py`, installed by the exec-client
   factory). The adapter reports any broker position that
   differs from its own `_known_positions` straight to the engine. A flat
   instrument is untracked, so the broker's `0 → 22` update arriving before the
   strategy's own `execDetails` is "external"; the `execDetails` then makes the
   tracked quantity 44 and the next `22` is reported again. That is the P11/P12
   phantom round trip on **every** entry. (Up to 1.221 it also never reported a
   position going flat.) Since 1.221 the
   adapter subscribes these updates only with
   `track_option_exercise_from_position_update`, which we leave off; the patch
   stays as a second line of defence.
3. **Positions — a verified cycle of ours, resolving through the framework**
   (`src/core/live_runtime_reconcile.py`, driven by the heartbeat tick). Every
   2 ticks (60 s) while `CONNECTED`: snapshot the cache, read the broker (Story
   4.1's reader, its own per-read records dropped), **skip** the cycle if the
   cache moved during the read, compare exactly, **defer** instruments with an
   order still in flight, and act only on a disagreement seen **identically on
   two checks at least 60 s apart**. A net disagreement is corrected broker-ward
   through `reconcile_execution_report` (the Story 4.2 path) and logged
   `reconcile.discrepancy scope=runtime resolution=broker`. An instrument the
   cache cannot express is logged `resolution=unresolved` once. A broker row
   the adapter could not resolve (`IB-CONID-*`) matters only when its symbol is
   held — a cached position's or a traded instrument's (Story 5.7; code review
   R1). Any other is logged `resolution=unresolved` once and never withholds the
   reconnect grant — from its first sighting, not once debounced (code review
   P4). One that matches withholds the grant (fail closed) and holds back only the cache
   row with the **same symbol** — the one holding it could be — and only for
   `HOLD_BACK_CYCLES` (3) consecutive cycles; past that it is a holding the
   adapter will never resolve (`reconcile.hold_back_expired`, once) and the
   held-back row is acted on, so a contradiction underneath it is refused rather
   than masked for the life of the session (PO ruling, PR #35 D1). A broker
   quantity the instrument's size precision cannot express is judged at whole
   steps, truncated toward zero, as at startup. Its remainder is named once per
   standing value per instrument (`reconcile.inexpressible_remainder
   scope=runtime`) — a strategy's own trade that leaves the same remainder
   standing (22.5 → 23.5) is not named again (code review P2) — and carried by
   every `reconcile.ok` while it stands (Story 5.7). A strategy's
   own position the broker no longer covers **stops the session** before
   anything is written (PO ruling 2A, narrowed by Story 4.7's coverage rule) —
   `ReconciliationFailedError` out of the tick, the ordinary teardown,
   positions untouched, exit 1, the likely cause named. The same happens when
   the framework refuses a correction or one does not take.

**Latency, accepted:** a change the execution stream did not explain (a manual
TWS trade, a split) is corrected one to two cycles after it happens, not on
arrival. `reconcile.ok scope=runtime` is logged on the first clean cycle, after
any problem, and otherwise at most hourly (`cycles` says how many it covers).

**A cycle that keeps failing is acted on** (Story 5.8, PO ruling PR #35 D3:
"withhold after 3, drift stops"):

- **The broker read keeps failing** (a positions request IBKR does not answer, a
  timeout, cash not yet reported). The first failure is one
  `reconcile.cycle_failed` WARNING. The **third consecutive** failed cycle
  (`WITHHOLD_AFTER_FAILED_CYCLES`) **withdraws trading permission**: the monitor
  moves `CONNECTED → RECOVERING` (`withhold_for_reconciliation`), every order is
  withheld (`order.suppressed`), and one `reconcile.cycle_failed` is logged at
  ERROR (`consecutive=3 action=trading_withheld`), past the hourly throttle.
  The next clean cycle (a reconnect cycle, every tick) grants permission back
  through `confirm_state_reestablished`, exactly as after a reconnect:
  `reconcile.ok scope=reconnect`, then `connection.restored`. While withheld,
  the halt clock runs as for any outage, so `connection.halted` may appear. A
  real disconnect while withheld is narrated as its own outage
  (`connection.lost`), and its downtime, reconnect time and halt clock are
  measured from the drop. If the session is already `RECOVERING` after a real
  disconnect, the outage owns that withhold: the third failure withdraws
  nothing and logs no ERROR. Only the reader's own failure reason is logged
  or persisted, never a third party's exception text.
- **Adapter drift** (`BrokerStateAdapterError`, e.g. two IB contracts resolving
  to one instrument id). It is never a streak: one `reconcile.cycle_failed` at
  ERROR (`action=session_stopped reason=adapter_incompatible`), then the session
  stops through the ordinary teardown, exit 1, positions untouched — as at
  startup.
- **The withheld period is recorded for the seal.** The tick writes each
  period (start, end, cause) to `runtime_flags["reconcile_withheld"]` through
  the record port. That is the one `runtime_flags` key the `-> running` edge
  carries forward (PO ruling Q1); every other key still clears per run. The
  runner's teardown writes any period the tick could not, then the stop closes
  a period it cut short (`ended_by: "session_stopped"`). A restart after
  a `kill -9` closes the dead process's open period at its last heartbeat
  (`"process_lost"`). A seal copies the whole history into
  `session_conditions.reconcile_withheld`, so a comparison can see when a
  session was not trading and why. Procedure P23 is the operator half.

### Stranded orders (Story 4.8)

An order `ACCEPTED` (or `PARTIALLY_FILLED`/`TRIGGERED`) before a restart or a
disconnect, then filled or cancelled at IBKR while the session was away, used to
stay open in the cache forever. Nothing native resolves it: Nautilus's startup
pass and its open-order check reconcile only orders a broker report contains,
never a cached order missing from one. The runtime reconciler's own position
cycle deferred only in-flight orders, so it never looked at this one either.
`src/core/live_stranded_orders.py` now runs on every **runtime** cycle (never a
reconnect cycle) after the position step:

- **Candidates** are the cache's open orders that are not in flight and carry
  a venue order id. When there are none, IBKR is not asked.
- **IBKR is asked through the exec client's own `get_open_orders`**, never
  `generate_order_status_reports`. That method returns `[]` on a flat account
  without asking for open orders at all, so a resting order still live at IBKR
  would look gone. One manual TWS order (empty `orderRef`) also makes it raise
  for the whole account. The verdict is read from the adapter's `OpenOrders`
  request **future**, the `live_broker_state` precedent. The adapter turns a
  timeout or a dropped socket into `[]`, so only IBKR's own `openOrderEnd`
  counts. Anything else is inconclusive, and an inconclusive read confirms
  nothing: one `reconcile.stale_order_check_failed` WARNING per streak.
- **An order absent on two conclusive reads at least 60 s apart** is reconciled
  `CANCELED`. The cycle hands the engine a synthetic `OrderStatusReport` built
  from the order's own fields — its price, and for a stop order its trigger
  price **and trigger type** (`OrderStatusReport` refuses a trigger price
  without one) — through
  `reconcile_execution_report`, so the clear is an `OrderCanceled(reconciliation=True)`.
  It never calls `cancel_order`. The clear is logged `reconcile.stale_order_cleared`
  (WARNING, naming the instrument, side, quantity and `client_order_id`) only
  once the re-read shows `CANCELED`. A refusal is retried every cycle, logged
  `reconcile.stale_order_clear_failed` once per reason, and is contained.
  Clearing is hygiene and never stops a session, with one exception: a fill in doubt by the end of
  the read (`UnplacedFillError`, "Changed in 1.231") does, before anything is cleared.
- **An order the strategy put in flight during the read** (`PENDING_CANCEL`,
  `PENDING_UPDATE`) is left alone: IBKR's answer to that command is coming, and
  Nautilus's own sweep owns it. A connection loss forgets every sighting, as it
  restarts the position debounce.
- **An instrument with a position row still standing this cycle, or deferred,
  is skipped**, so order hygiene never runs ahead of position correctness.
- **Always `CANCELED`, never a fabricated `FILLED`** (PO ruling D-C (A)). Whether
  the order filled or was cancelled at IBKR cannot be told from here, and the
  record says so. If it filled, the position cycle has already corrected the
  holding broker-ward (`EXTERNAL`). The cost is that the order's own history
  reads "cancelled" for what may have been a fill.
- **`reqOpenOrders` is client-id scoped**: it lists only orders placed from the
  session's own client id. A changed `IBKR_LIVE_CLIENT_ID` makes every older
  order read as absent. Whether a Gateway restart does the same is unmeasured;
  P21d is the check.

**What it does not close:** the historical `p7-position-test` stall happened
inside `node:connect`, before any of this code runs. It is still unreproduced
(Story 4.8 Task 1.4, as in 4.3 Task 1.5). A namespace that is already poisoned
heals only once a session runs past the debounce with this code. Procedure P21
in `docs/qa/phase3-live-verification.md` is the live check.

**Trading permission** (`ConnectionMonitor`): granted at the end of the
startup `reconcile` phase, and after a loss **only** by a clean reconnect cycle
(`scope=reconnect`, every tick while `RECOVERING`, no order in flight) followed
by `confirm_state_reestablished` — the one production caller is
`live_runtime_reconcile`. `submission_withheld` is `not trading_permitted`, so
`RECOVERING` withholds every order. A reconnect whose state cannot be verified
stays withheld; past the 60 s window the monitor logs `connection.halted`, and a
later clean cycle still restores (`connection.restored`).

## Resuming Mid-Position (Story 4.5)

A session stopped while holding a position leaves it at IBKR (Story 3.1). On the
next `live start` the strategy's own position comes back from the session's Redis
namespace — same position id, same fills, same commissions — and the `reconcile`
phase proves its side and quantity equal the broker's, or refuses the start. The
strategy then acts on it: the opposite crossover exits it, a same-side one enters
nothing, and the round trip closes as **one** trade in the same `session_id`.
Four rules make that true:

1. **The broker is imported once** (D-A). `EXEC_ENGINE_FILTER_UNCLAIMED_EXTERNAL_ORDERS
   = True` (`live_node_builder.py`) drops the IB adapter's fabricated per-position
   `FILLED` order, so no copy appears beside the strategy's position.
   A holding the cache cannot attribute (a manual trade, a lost cache) is imported
   once, as `EXTERNAL`, at the broker's average price. Trade-off: the switch
   holds for the engine's whole life, so a working order the cache never knew is
   not imported at startup or later (a manual TWS order has no `orderRef` and never
   reached the engine anyway); a strategy's own working orders still come back from
   Redis (AR25).
2. **Built-in strategies act on their own book only** (D-B). `sma_crossover` reads
   `cache.positions_open(instrument_id=..., strategy_id=self.id)`; `momentum` nets
   the same set instead of reading the portfolio, and sizes its exits and flips
   from that net, not `trade_size`. Backtests run one strategy per instrument, so
   their fills are unchanged (the Story 4.4 parity fingerprint). **A strategy's id
   is a pure function of the frozen spec:** the runner materialises each one with
   the `order_id_tag` its spec position resolves (`SessionSpec.order_id_tags`),
   never the one `Trader.add_strategy` would count from the strategies actually
   added — so a refused or failed earlier entry cannot renumber a sibling and
   orphan its restored position.
3. **A holding no strategy owns refuses only that instrument's strategy** (D-C,
   PO ruling B). `strategy.resume_refused` names the instrument, the unowned
   quantity, the strategies' own quantity and the broker's quantity; the strategy
   is contained through the start-failure path, its siblings start, and a session
   where none can fails closed (exit 1). The holding is **never** traded, flattened
   or resized — the remedy is manual, in TWS. Two amendments from PR #35's code
   review (PO rulings, 2026-09-30):
   - **Covered growth resumes beside the excess (D5a).** When the strategy's own
     position is non-zero and the unowned part is on the *same side* (+10 owned,
     IBKR +15 — a manual add, or a forward split while stopped), the strategy is
     started and resumes managing its own lot; the excess stays `EXTERNAL`,
     never traded, and one `strategy.resumed_beside_excess` WARNING names both
     quantities. That is the shape the running session already absorbs with the
     strategy left running (Story 4.7's coverage rule, below), so a stop no
     longer makes it stricter. A flat strategy beside an unowned holding, one on
     the opposite side, and strategies on **both** sides of the instrument are
     still refused — those are the FR38 and NFR14 shapes.
   - **A stale own-id is unowned (D4).** A position under a strategy id this
     session's spec does not resolve to (one a pre-fix run left under an id an
     earlier refusal renumbered) belongs to no strategy that will start; it is
     judged as above, so the entry that resolves to the new id cannot read its
     own book as flat and enter beside it.
   At `reconcile`, IBKR holding less, nothing, or the opposite side still refuses
   the whole session, and the running session's cycle still stops on any of them.
4. **A pre-4.5 namespace is refused before the framework runs** (D-D). One that
   cached the fabricated order aborted the process inside `node:connect`
   after a shrink, up to 1.221 (a Rust panic, uncatchable). `session.resume_refused
   reason=legacy_position_import`, exit 1: create a new session.

A strategy that restarts holding its own position logs `strategy.resumed`
(position id, quantity, `broker_quantity`, `ts_opened`, `opened_before_this_run`,
its own `open_orders`) after `reconcile.ok` and before its `warmup.completed`, so
its first live decision follows both. The operator procedure is P19
(`docs/qa/phase3-live-verification.md`).

## Corporate actions (Story 4.7)

IBKR's account is the truth for positions and cash (FR35). A split or a
dividend over a multi-week session changes that truth **underneath** the
session: IBKR reports no execution for it, and the IB adapter turns
no corporate action into an event. Reconciliation absorbs the change
and names it, and never silently corrects it.

**Positions: the coverage rule** (PO ruling, 2026-09-28). A strategy's own
position is refused only when the broker does not *cover* it:

| Broker vs the strategy's own net | Typical cause | What happens |
|---|---|---|
| more, same side (+10 → +20) | forward split, stock dividend, a manual add in TWS | **absorbed**: corrected broker-ward, `reconcile.discrepancy` names the before and after quantities; at a start, the strategy resumes beside the excess (`strategy.resumed_beside_excess`, PR #35 D5a) |
| fewer, same side (+10 → +5) | reverse split, a partial sale outside the session, a lost fill | **refused**: the start is refused, or a running session is stopped |
| none (+10 → 0) | cash merger, symbol change, a close outside the session | **refused** |
| the opposite side (+10 → −5) | a trade outside the session | **refused** |
| strategies on **both** sides of one instrument | — | the pre-4.7 rule: refused unless the strategies' net equals the broker's exactly. At a start a covered row passes `reconcile` (logged `resolution=covered`, PR #35 D5b) and D-C then refuses each strategy on the instrument; a running session stops on it |

- **Why covered growth is safe, and where that stops.** When a strategy closes
  **its own lot**, the broker is left at `broker − strategy`, on the broker's
  own side, so *that* close can never carry the account through zero into a
  position nobody asked for (NFR14). That hazard is the whole reason an
  uncovered strategy is refused.
  - With strategies on both sides of one instrument, their net says nothing
    about each lot, so the equality rule stays (the last table row).
  - **At startup, the strategy resumes beside the split's shares** (PR #35 D5a,
    PO ruling 2026-09-30; from the 4.5/4.7 integration merge until then it was
    refused). A split absorbed at startup leaves strategy +10 beside
    `EXTERNAL` +10, and the +10 belongs to no strategy. It is same-side growth beside
    the strategy's own lot, so the per-strategy resume check starts the
    strategy and names the excess once (`strategy.resumed_beside_excess`; see
    "Resuming Mid-Position"); the strategy manages its own 10 and the split's
    10 stay at IBKR, unowned and never traded, until removed by hand in TWS.
    (Before 4.5 this was the triple strategy +10, `EXTERNAL` +20,
    `INTERNAL-DIFF` −10, on which `sma_crossover`'s next SELL closed 30 against
    a broker at 20.)
  - A split absorbed *mid-session* leaves the same shape — strategy +10 beside
    `EXTERNAL` +10 — and the strategy keeps running. Since Story 4.5 the
    built-ins act on their own book only, so `sma_crossover` sells its own 10
    and the split's 10 stay at IBKR, unowned; the next start resumes beside
    them exactly as above.
- **How it is absorbed.** Nautilus's reconciliation writes the difference as a
  fill on a synthetic owner (`EXTERNAL`), exactly as for any
  net correction. The strategy's own lot is **never** adjusted, closed or
  flattened, and no zero-price adjustment fill is ever written for it.
  - At startup, Nautilus's own pass inside `node:connect` usually imports the
    split. The `reconcile` phase then names it from the pre-run snapshot:
    `resolution=framework`, with `local_quantity` = before and
    `broker_quantity` = after.
  - While the session runs, the minute cycle corrects it after its 60 s
    debounce: `resolution=broker`, `scope=runtime`.
  - The synthetic fill is priced so that the **combined** average equals the
    broker's: `(target·avg − current·avg) / difference`
    (`live/reconciliation.py`).
    - IBKR's average includes commission, so a long split solves to a small
      positive price (about 0.10).
    - An exact split solves to `0`, and a commission-inclusive short solves
      negative. `calculate_reconciliation_price` rejects both, and the fill
      falls back to the current average price (measured, both sides).
    - That fill price only ever lands on the synthetic position, and the
      combined cost basis still equals IBKR's.
- **What a refusal says.** `reconcile.discrepancy resolution=refused` carries
  `likely_cause`, and the operator message names it: "the broker holds fewer
  shares than the strategy believes — a reverse split, …". When the net already
  matches the broker, it also names this session's own orders against a
  reconciliation-owned position. That case arises when a strategy that reads
  the net sells a split's extra shares: the refusal is then not an outside
  event. Neither built-in does since Story 4.5 (`sma_momentum` read the net
  before it). The remedy is unchanged: create a new session (see
  "Startup Reconciliation" above). Only the contradicted rows are `refused`
  (ERROR, and alone in the exit-1 message); every other row a refused start
  found disagreeing is logged `resolution=untouched` at WARNING — named, not
  corrected, because the phase stopped before correcting anything.

**Costs of absorbing, accepted by the PO:**
- **A lot held across a split records its round trip at unadjusted prices.**
  Entry is before the split and exit after it, so a 2:1 split reads as a ~50 %
  loss on the strategy's lot.
- **The split's extra shares sit in a reconciliation-owned position.** The trade
  recorder never persists those (Story 3.6 D-D), so their gain is never recorded
  as a trade.
  - A strategy that exits only its own lot leaves them at IBKR, visible in
    `reconcile.ok` (`instruments`, `synthetic_positions`) and in
    `live reconcile`. Since Story 4.5 both built-ins exit only their own lot.
  - While they are held, the next start does not start the strategy on that
    instrument (Story 4.5's per-strategy resume check, above) until they are
    removed by hand in TWS.
- **Not corporate-action specific.** A manual same-direction add in TWS is
  absorbed the same way. The record names it either way.
- **The neighbouring hazards were Story 4.5's**, and it has closed them:
  - the three-position state a mid-position restart left (strategy +10,
    `EXTERNAL`, `INTERNAL-DIFF`) — the engine no longer imports the `EXTERNAL`
    order (D-A);
  - `sma_crossover` reading every strategy's positions on its instrument and
    closing synthetic ones too — both built-ins read their own book (D-B);
  - a restart after the broker position **shrank**, which could abort the
    process inside Nautilus's own pass (a reverse split can reach it) — new
    namespaces never cache the order behind it, and one that did is refused
    before the framework runs (D-D).

  See "Resuming Mid-Position" above and `deferred-work.md`.

**Cash: absorbed natively, named at startup.** The session's cash *is* IBKR's
account-summary push, so no local copy can drift while the process runs. A
dividend or interest credited while the session was stopped moves the cash
between runs.
- The pre-run snapshot captures the previous run's last `TotalCashValue` and
  when IBKR last reported it. It reads existing Redis state only: the restored
  `accountSummary:<acct>` general key, and the account's last *reported*
  `AccountState`. There is no new column and no migration.
- The `reconcile` phase then logs one INFO `reconcile.cash_changed` per currency
  that moved, with `before`, `after`, `difference` and `recorded_at`.
- It is informational: it never refuses a start, never blocks the phase, and
  never touches trading permission.
- **What "before" is, exactly.** It is the last summary IBKR *pushed* to the
  previous run, at `recorded_at`, and IBKR pushes only every few minutes.
  - The previous run's own last fills and commissions can therefore show up in
    the difference, as well as a dividend, interest, a fee or another client's
    trade. Compare `recorded_at` with the run's last fill before reading it as a
    corporate action.
  - A start that fails *after* connecting (a `gate:account` refusal, a failed
    broker read) has already let the first push overwrite the stored summary,
    so the next start names nothing.
  - `live reconcile` on the stopped session, before starting it, is the reliable
    view.
- `live reconcile` says the same thing on demand: "session cash as of <time>".
  An account whose time cannot be read is logged
  `reconcile.session_view_account_unreadable` and the time reads as unknown.
  The check is not failed.

**Price basis: an expected structural property of the comparison, not a defect
to chase.** Backtest data is
FirstRate: split- *and* dividend-adjusted, consolidated. Live data is IBKR:
**unadjusted**, SMART-routed. The backtest never sees a corporate action as an
event, because it is pre-baked into adjusted prices. A live session sees:
- a price cliff in its bars on the ex-date (a split halves the price; an SMA
  crossing it may fire);
- the position-size change above;
- the unadjusted P&L of a lot held across it.

So a live session and its backtest diverge by construction around every
corporate action. That divergence is **an expected structural property of the
comparison, not a defect to chase**: expected and attributable. Epic 5 records
it on every sealed session as
`session_conditions.price_basis = "ibkr_unadjusted_smart"`, against a backtest's
`"firstrate_adjusted"` (Story 5.4, architecture AR7). Read a live-vs-backtest
difference near a corporate action against that property first.

## Reconnect: the bar feed (Story 5.9)

**What the adapter does.** On every reconnect, `InteractiveBrokersClient._resubscribe_all` calls
each subscription's stored handle, which re-issues the bar history request. Up to 1.220 that handle
could not be called (upstream #3002) and the session never received another bar while it stayed
connected, reconciled and permitted to trade (live, P23 2026-10-12). 1.221 fixed it, so the
signature workaround is gone. Since 1.231 the request goes out under a new id, and the adapter also
resubscribes when a data farm comes back (`2104`/`2106`) without dropping the socket.

**What it still does not do** is tell anyone when the feed stays dead: a resubscribe that raises is
logged and swallowed, and a refusal from IB is logged as "Unknown subscription error".

**The watch:** `src/core/live_bar_resubscribe.py`.
- It wraps `subscribe_historical_bars` with an instance attribute on the shared IB client and
  delegates every call unchanged. A call carrying the stored handle's own `params` dict is a
  resubscribe, logged as `bars.resubscribed`.
- It is installed from the exec factory's `create`, because data and exec share one client
  (`factories.py`).
- **It must be installed before the first `subscribe_bars`**: one installed later leaves the stored
  partial pointing at the stock method (measured).
- A resubscribe that fails stops the session with exit `1` (`BarFeedLostError`, via
  `watched_reconciler` around the runtime reconciler).
  IB usually refuses a request through its error callback rather than by a raise, so the module
  also wraps `_handle_subscription_error`. An error on a re-issued request counts the same way
  when it is not one that is retried (10189/366/102)
  and it is not a warning (code review P9, 2026-10-13). `bars.resubscribed` therefore means the
  request was re-issued, not that bars arrived.
- It puts the subscription's first start time back after a resubscribe. 1.221 moves the replay
  filter to the *last* disconnection, which would silently skip bars missed in an earlier outage
  whose replay never arrived. It also puts back the last bar seen: 1.231 forgets it on every
  disconnection, which would replay the whole session into the strategy.
- **A feed the data farm dropped** (`10182`). Up to 1.221 the adapter reconnected; 1.231 keeps the
  socket and waits for the farm's "OK". After 10 minutes the watch asks for that one feed again.
  A feed counts as restored when a minute passes without another `10182`; one that comes sooner does
  not restart the 10 minutes, and after our own request it stops the session. 5-second bars, a
  different IBKR request, are watched too.
- **Old requests are cancelled.** On a farm's "OK" the adapter asks for every feed again on the same
  socket and leaves the old requests streaming, against IBKR's limit; the wrapper cancels them.
- **Feeds are restored at a bounded rate.** IBKR takes 50 messages a second per connection, and an
  outage drops every feed together: 26 feeds are 52 messages, a cancel and a request each. The wrapper
  counts both, takes their room together, and sends at most 20 a second
  (`RESUBSCRIBE_MESSAGES_PER_SECOND`). The adapter's own recovery, on a farm's "OK" or a reconnect, waits its turn in its own task. The watch's runs in the
  tick and never waits: it asks for what fits, and the next tick for the rest. The adapter's instant
  retry of `10189`/`366`/`102` is made by the watch instead, in a task that waits. A feed unsubscribed
  meanwhile is skipped. So is every feed once the connection is lost: the reconnect asks for all. After
  a `1100` with the Gateway's socket still up, they wait: a `1102` can come before the adapter's watchdog
  looks, and then there is no reconnect. A retry that raises anywhere is a lost feed, and stops the
  session: it is a task of its own, so nothing else would see it.
- **The bar being built is held back.** The adapter publishes it 61 s after an update, outage or not,
  and loses track of that timer after a second update. On a `10182` or a disconnection the watch stops
  every timer of the feed, so no strategy trades on part of a minute; the replay brings the whole bar.

**Fill reports at startup stay off** (`src/core/live_exec_fill_reports.py`, same factory). 1.221's
`generate_fill_reports` calls `reqExecutions`, and the adapter also feeds every returned execution
to its live fill handler. Up to 1.221 the engine recognised a repeated fill only within the
position's current cycle, so after buy, sell, buy on one day a restart would replay the sell and turn
a held position flat. 1.231 refuses the repeat, so the request may now be safe, but turning it on
changes what every restart imports and needs a paper-Gateway restart to prove. The patch returns
`[]`, as 1.220 did. The engine then infers a fill made while the session was down from the
order's report, where 1.231 gives the filled quantity but a zero average price, so it would book a
made-up price. The same module puts IBKR's own average in the report, and fails the startup pass when
there is none.

**The client id never moves** (`src/core/ib_client_id.py`, live node and historical client). After
four "client id in use" answers in a row (`326`) 1.231 connects under the next id. That one is
reserved for `live reconcile`, and IBKR ties orders to the id that placed them. The patch keeps
retrying the configured id, and the connection probe reports a client on any other as disconnected.
The data factory connects the shared client before the exec factory can patch it, so a client already
moved by then fails the build (`ClientIdInUseError`, reported as broker unreachable).

**A fill named by the permanent order id is kept** (`src/core/live_exec_venue_order_id.py`, on the
node's engine). 1.231 names an order `PERM-<permId>`, or by the session's order number while IBKR has not
assigned a permId, and its engine drops a fill whose id differs from the order's. A market order
accepted under the number is never renamed, so its fill would be lost. The patch books the fill
under the id the order has when the engine gets to it (the acceptance may still be queued when the
fill arrives). A number stands for one permanent id; a fill under a second one is refused. The permanent id is
kept in the saved fill's `info` (`permanent_order_id`), so this holds after a restart too. The first fill
is checked as well: the same module puts the execution's order number in the fill's `info` (`order_number`,
exec factory), with the client id when it is another client's, and a fill whose number is not the order's is refused. The adapter finds orders by
reference first, so a reused reference would otherwise book another broker order's execution. When
IBKR sends `0` for the number, the one the adapter wrote in the reference (`O-1:7`) is used, by the
adapter too. When the number proves nothing (none at all, or an equal one that is not this client's), the fill is refused and
the session stops (`UnplacedFillError`, exit 1), before a reconciliation could give the shares to a
synthetic owner: after every broker read, when serving begins, and on every tick. A permanent
id settled by an earlier fill is proof enough by itself. Every refusal is logged as `order.fill_refused`.

**Nothing is corrected while a fill is in doubt**, by Nautilus either. The engine drops a fill of that
order inferred from a report, and a synthetic `REJECTED`/`CANCELED` (its in-flight sweep gives up after
about as long as a tick takes to come; IBKR's own answer is still taken), and every position correction
raises `UnplacedFillError` (`_reconcile_position_report`). Nautilus's startup pass raises it before its
first order, out of `node:connect`.

An execution is judged when it arrives, before the adapter acts on it. So a refusal made there is known
when a broker read returns; one the engine makes, below, only once it reaches the fill. Two cases can
only be judged there. **An order IBKR has not answered yet** has no id, and the adapter would accept it
under the execution's permanent id, after which the order's own fills are dropped. Its number is the one
this session placed it under (noted in `place_order`), so a genuine fill ahead of `openOrder` is booked;
for an order an earlier run placed there is none, and the session stops. **A spread** takes another
adapter path: each leg is booked with no order to compare it with, and the spread's own fill is made
later, without the number. One from an earlier run has no known number, but an execution under another
permanent id is another order's. The permanent id an execution settles is remembered at once, since the
engine books the fill only later.

**The engine books a fill under the id its order has by then**, in either direction: number or permanent
id. An `openOrder` still queued ahead of the fill can bring a permanent id the fill does not carry. A fill
inferred from a report names no order number; a numeric id it came with has to be the one this session
placed the order under. A fill
the engine does not book is never silent: if its trade is on neither the order nor its position (a second
permanent id under our number, more shares than the order had), it is refused and the session stops.

**A moved exit still names its entry after a restart** (`src/core/live_exec_parent_order_id.py`,
same factory). IBKR wants the entry's session number in `parentId`; 1.231 has only its permanent id
in the cache and sends `0` when it cannot find the number, which drops the link between the exits.
The patch learns the number from the working exits IBKR reports, once the exit's own id matches the
cached one: another order may reuse its reference.

**An unknown contract is "not found" after 10 s** (`src/core/ib_contract_lookup.py`, live node and
historical client). 1.231 waits the client's whole `request_timeout_secs` (60 s) and then raises.
Callers of one contract share the bounded lookup, so one giving up does not cancel the others.

**A holding IBKR cannot describe is skipped in Nautilus's own pass**
(`src/core/live_exec_unresolved_holdings.py`, same factory). `get_instrument` raises for it, which
loses the adapter's whole mass status; since 1.221 that turns into a failed startup reconciliation
and the trader never starts (1.220 only warned). A contract the adapter cannot parse, such as a bond,
fails the same way through an empty load result. The patch returns `None`, the adapter skips the row,
and our own `reconcile` phase still names it, or refuses the start when its symbol is held.

**Live brackets: `parentId` is what makes the exits cancel each other.** 1.220 also set an explicit
OCA group (type 1); IBKR then refused every change to the stop (nautilus #2978), and since 1.221
it sends none. IBKR groups the children of one parent itself, and says the link is enough
(["The OCA group behind it"](https://www.interactivebrokers.com/campus/ibkr-quant-news/bracket-orders-through-the-tws-api-keeping-the-stop-and-the-target-in-step-with-the-position/)).
Its default there is type 3: a partly filled exit *reduces* the other instead of cancelling it.
`tests/component/core/test_live_bracket_submission.py` pins what we send. What IBKR does with it
needs a paper Gateway to check.

**The catch-up burst it exposes.** The resubscribe's history request replays every bar that closed
during the outage. The adapter's only guard drops bars older than the last one it saw, and
`_bar_type_to_last_bar` is never cleared. Each replayed bar is stamped with its **own period end**
as `ts_init`, not its arrival (`market_data.py:1175-1176`). So neither `ts_init` nor the
freshness guard can tell one from a live bar.

`src/core/live_catch_up_gate.py`:
- installed by `install_order_path` on the strategy's own `handle_bar`;
- judges each bar against the wall clock at handling;
- withholds any order raised on a bar handled more than 120 s past its close.
- 1-minute bars only (code review W6): on a longer interval, a bar the adapter's completion
  timer publishes is handled about one interval past its close and is judged catch-up.

The indicators still see the bar (PO ruling 2026-10-12).
