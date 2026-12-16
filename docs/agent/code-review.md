# Code review rules

Read this before reviewing a pull request or a diff, whoever runs the review: a Claude Code session
(`/code-review`, the requesting-code-review skill) or the self-hosted Codex reviewer
(codex-pr-review), which finds this file by its `## Code Review Rules` heading. Keep the heading.
It loads on demand, like the rest of `docs/agent/`, so it costs nothing in other sessions.
`CLAUDE.md` still holds the project rules. This file adds what review treats as blocking.

## Code Review Rules

**What this is.** A Python backtester and IBKR paper-trading host on Nautilus Trader: bars go
IBKR/Kraken/CSV → Parquet catalog → `BacktestEngine` → PostgreSQL → web UI, CLI and research MCP
server. `src/core/live_*.py` drives a real paper account, so correctness beats speed.

**High-risk areas and the invariants a change must not break**
- *Paper-only CLI and the connection gate* (`src/cli/commands/live*.py`, `src/core/live_gate.py`,
  `live_account_gate.py`): what keeps the project paper-only is the CLI. No `live*` command has a
  `--real-money` option and none may be added (`live.py`, `live_reconcile.py` and `live_seal.py`
  say so); adding one, or any other path that sets `GateFlags.real_money`, is **critical**. The
  gate itself has two branches:
  - *Paper* (the default): the trading mode is paper, the port is a known paper port, and the
    configured `TWS_ACCOUNT`, when one is set, starts with a `PAPER_ACCOUNT_PREFIXES` prefix. An
    empty `TWS_ACCOUNT` is the default and is permitted (`test_paper_configuration_is_permitted`).
  - *Real-money crossing* (tested in `test_live_gate.py`, unreachable from the CLI): permitted
    only when `GateFlags.real_money` is `True` **and** `NTRADER_REAL_MONEY_ACCOUNT` is set **and**
    it equals `TWS_ACCOUNT` exactly. Either declaration alone, or a mismatch, is a refusal. A
    refactor of this branch is fine if those rules hold.

  After connecting, the gateway's reported accounts are checked again (`evaluate_account_gate`):
  an empty set or a verification error is a refusal, and in paper mode **every** reported account
  must have a paper prefix, so a gateway that also manages a real-money account is refused.
  Anything that loosens a check, defaults to live, or fails open on an unknown port or account is
  **critical**.
- *Order path* (`src/core/live_order_path.py`, `live_*`): no retry, backoff or resubmission;
  `submit_order` never sits in a loop or `except` (`test_order_path_has_no_retry.py`). Watch for
  duplicate orders on reconnect or restart, quantity sign and side, partial fills, stranded orders.
- *Guard lists and pinned constants* (`docs/agent/guard-lists.md`): adding, splitting or renaming
  a `src/core/live_*.py` / `src/cli/commands/live*.py` module must re-check each hand-maintained
  list in the same PR: `NODE_FACING_MODULES` / `EXEMPT_MODULES`, `STOP_PATH_MODULES` and
  `TestImportPurity.MODULES`. Add the module only to the lists whose criterion it meets. Membership
  differs on purpose: `live_order_rejections.py` is in `NODE_FACING_MODULES` and
  `TestImportPurity.MODULES` but not `STOP_PATH_MODULES`, because it calls no order method. Flag a
  module missing from a list it qualifies for, not one left out of a list it doesn't. A new stdlib
  import in a live-path module must join `_STDLIB_AND_FIRST_PARTY`.
- *Emitted-record pins*: each `EMITTED_*_EVENTS` constant covers only the records in its
  documented scope. Order-lifecycle records belong in `EMITTED_ORDER_EVENTS`; trade, reconcile and
  bar-feed records follow the same pattern. A new in-scope record name must join its constant and
  its pin. Diagnostic and boundary records stay outside on purpose, for example
  `order.observer_failed`, `trade.persist_refused` and `reconcile.local_snapshot_failed`. Don't ask
  for those to be added; doing so breaks the dispatch-derived pins. Widening a port
  (`SessionRecordPort`) needs every hand-written test double updated.
- *Session state and seal* (`src/services/session_service.py`, `session_seal_service.py`): status
  changes only through `transition()` and `_LEGAL_TRANSITIONS`; a seal is one transaction.
  `runtime_flags["reconcile_withheld"]` is the only key carried across `-> running`.
- *Money, units, sizing* (`src/core/position_sizing.py`, `fee_models.py`, `*_costs.py`,
  `fx_rates.py`): `Decimal`, not float. Look for contract multipliers,
  FX quote-to-USD conversion, rounding direction (`ROUND_FLOOR` for whole contracts) and
  size precision versus `size_increment`.
- *Venue registers* (`venue_overrides.csv`, `venue_exclusions.csv`, read by
  `src/services/metadata/venue_overrides.py`, `venue_exclusions.py` and `backtestable.py`):
  they decide each instrument's venue and which instruments can be backtested, so a wrong row
  changes backtest results. Review every changed row. An exclusion needs both a written reason and
  evidence (header `ticker,reason,evidence`); an override must name the right venue for its
  ticker.
- *Results and persistence* (`src/core/results_extractor.py`, `mark_to_market.py`,
  `src/services/backtest_persistence.py`): metrics must never store NaN or Infinity. An open
  position persists with a null exit. DB features update the async and sync repositories
  (`src/db/repositories/*` and `*_sync.py`) unless `docs/agent/persistence.md` lists an exception.
- *Migrations* (`alembic/versions/`): exactly one head, pinned by revision in
  `tests/unit/core/test_results_extractor.py` (`get_heads()`), so a new migration updates that pin;
  no data loss. Regime tables are append-only by trigger, and the migration's trigger SQL must
  equal the models' (`tests/unit/db/test_regime_migration.py`).
- *Time and look-ahead*: timestamps are stored in UTC; sessions, FX weeks and futures specs use
  `America/New_York`. Flag naive datetimes, bar open vs close mix-ups, and any decision that uses
  a bar or value before it is known. Ground-truth regime labels (`src/core/regimes/ground_truth.py`)
  may be read only by the files named in `test_regime_ground_truth_boundary.py`.
- *Nautilus lifecycle and secrets*: one `BacktestEngine` per run; logging only via
  `set_nautilus_log_guard()`; core never imports `src.core.strategies.custom.*` (a submodule).
  IBKR/Kraken/FMP settings come from env vars (`src/config.py`), never literals or logs.
- *Frozen views*: `src/api/**`, `templates/**`, `src/services/backtest_query.py` and
  `src/cli/commands/compare.py` are pinned by `FROZEN_VIEWS`. Flag any change there, and any
  manifest regeneration that does not cite a PO decision.

**Blocking vs nitpick.** Blocking: anything that can trade a live account, send a wrong-size,
wrong-side or duplicate order, lose or corrupt a persisted run, trade or session, break the
single Alembic head, add look-ahead to a backtest, or weaken a guard list or pin so that a test
can no longer fail. A behaviour change with no test is also blocking. Not blocking: style,
naming, wording, and anything ruff, mypy or `tests/unit/governance/test_size_caps.py` already
enforces. Note a size-cap overage only when it lacks a baseline entry with a reason.

**Ignore** (generated, vendored, history or data): `uv.lock`, `package-lock.json`,
`coverage.json`, `static/css/app.css` (Tailwind output), `static/vendor/**`, `ntrader.ipynb`,
`data/**` (sample CSVs and a small sample Parquet catalog), `tests/fixtures/**` input data,
`test_data_import.csv`, `_bmad-output/**` except `_bmad-output/project-context.md`,
`docs/archive/**`, `openspec/changes/archive/**`, `tests_archive/**`, `diagrams/`,
`docs/diagrams/`, and `src/core/strategies/custom/**` (submodule, reviewed in its own repo).

**Do not ignore** these, although they sit in the paths above:
- `_bmad-output/project-context.md`: it is still the coding-rules digest (`CLAUDE.md`).
- The golden files in `tests/fixtures/*_dashboard_golden/`: they are what the dashboard tests
  assert. A golden change must match an intended output change in the same PR; a golden edited
  with no matching code change, or to make a failing test pass, is blocking.

Size limits: the 5 MB limit applies to the diff, not the file. `data/AAPL_1min.csv` is about
94 MB of plain line-oriented text, so a one-row correction is a small diff that stays under the
limit; adding, deleting or replacing it wholesale, or an edit whose diff really is over 5 MB,
exceeds it. A
bulk move of `_bmad-output/` or `docs/archive/` (about 150 files each) can exceed 300 files.

**Tests.** Every behaviour change needs a test that fails without it (TDD,
`docs/governance/development-principles.md`), in the right tier: unit = pure logic, no Nautilus;
component = test doubles; integration = real engine under `--forked`; e2e = full workflow. Flag
tests that cannot fail. A constant that lists what code *emits* or *dispatches* (the
`EMITTED_*_EVENTS` family) must be pinned against the code, not only against a hand-written list,
because a hand-written pin never catches a name that was never added (`docs/agent/guard-lists.md`).
Guard-policy sets are different: `FORBIDDEN_ORDER_METHODS`, `LIFECYCLE_HOOKS` and
`ORDER_CREATING_METHODS` are pinned as exact literal sets on purpose, because their other users
only intersect with them. Changing one of those sets together with its literal pin is correct;
dropping or loosening the pin is blocking.
