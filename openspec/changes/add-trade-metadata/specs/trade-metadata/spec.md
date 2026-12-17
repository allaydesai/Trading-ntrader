# Spec Delta

## Purpose

Lets a strategy attach per-trade metadata (for example setup type, confluence flags or scores)
to each backtest trade, stored with the trade and read back exactly, so filter questions can be
answered by grouping one stored trade set (log-first analysis) instead of running more counted
backtests.

## ADDED Requirements

### Requirement: Trades store optional metadata
The `trades` table SHALL have a nullable JSON column `trade_metadata`. A backtest trade whose
opening order has an annotation from a strategy implementing the annotation port SHALL store
that annotation. A trade from a strategy that provides none, a trade written before the column
existed, and a trade written by a live or paper session SHALL have `trade_metadata` NULL.

#### Scenario: Annotated trade
- **WHEN** a strategy opens a position with opening order id `O-1` and records an annotation
  for `O-1`
- **THEN** the persisted trade for that position has `trade_metadata` equal to the normalised
  annotation

#### Scenario: Strategy without annotations
- **WHEN** a strategy that does not implement the annotation port runs a backtest
- **THEN** every persisted trade has `trade_metadata` NULL and the run otherwise persists as
  before

#### Scenario: Migration is additive
- **WHEN** the migration is applied to a database with existing runs
- **THEN** existing trades read back with `trade_metadata` NULL, and downgrading drops only
  the column

### Requirement: Every backtest saving path stores metadata
Both backtest paths that save trades, the backtest orchestrator and the minimal runner used to
reproduce a run, SHALL pass the strategies' annotations to trade persistence.

#### Scenario: Reproduced run keeps metadata
- **WHEN** a run of an annotating strategy is reproduced with the CLI `reproduce` command
- **THEN** the reproduced run's trades carry `trade_metadata` as the original run's do

### Requirement: Metadata is normalised and Decimal-safe
Annotations SHALL be JSON objects with string keys. `Decimal` values SHALL be stored as their
canonical decimal string, never converted through a float. NaN and infinite values, as float or
`Decimal`, SHALL be refused when the annotation is recorded, with the key path named.
Unsupported value types and annotations larger than 16 KiB of compact JSON SHALL be refused.

#### Scenario: Decimal stored exactly
- **WHEN** a strategy records `{"score": Decimal("1.10")}`
- **THEN** the stored and returned value is the string `"1.1"`, with no float rounding

#### Scenario: Non-finite value refused
- **WHEN** a strategy records an annotation containing a NaN value under `flags.momentum`
- **THEN** recording raises an error naming `flags.momentum` and nothing invalid is persisted

#### Scenario: Oversized annotation refused
- **WHEN** an annotation's compact JSON exceeds 16 KiB
- **THEN** recording raises an error and the annotation is not stored

### Requirement: Metadata is readable through the research server
The MCP `get_trades` tool SHALL include `trade_metadata` in each trade row, null when absent,
and the vault run trades CSV export SHALL include a `trade_metadata` column holding compact,
key-sorted JSON text. Paper-session trade reads and the REST trades API SHALL NOT change. No
MCP tool SHALL be added or removed by this change.

#### Scenario: get_trades on an annotated run
- **WHEN** `get_trades` is called for a run whose strategy annotated its trades
- **THEN** each row carries `trade_metadata` as a JSON object equal to the stored annotation

#### Scenario: get_trades on an older run
- **WHEN** `get_trades` is called for a run persisted before this change
- **THEN** each row carries `trade_metadata: null` and every other field is unchanged

#### Scenario: CSV cell is JSON
- **WHEN** a run with annotated trades is exported to the vault
- **THEN** each `trade_metadata` cell of `<slug>.trades.csv` parses with a JSON parser

#### Scenario: Paper and REST reads unchanged
- **WHEN** `get_session` returns a paper session's recent trades, or `/api/trades` returns a
  run's trades
- **THEN** the rows have exactly the same keys as before this change

### Requirement: Reading stored metadata is not a trial
Reading or grouping a stored run's trade metadata SHALL NOT create a study trial or consume a
study's trial budget. Only a new backtest run SHALL count as a trial.

#### Scenario: Group-by on stored trades
- **WHEN** a researcher groups a run's trades by a metadata key using `get_trades`
- **THEN** the study's trial count is unchanged
