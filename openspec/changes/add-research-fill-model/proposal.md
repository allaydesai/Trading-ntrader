# Proposal: one fill model per research study

## Why

`backtest run` takes `backtest.fill_model: gap_aware` from a config: orders tagged `NEXT_OPEN`
fill at the next bar's open, and a stop gapped through fills at the open. The research MCP does
not. `BacktestSpec` has no such field, so every MCP run uses the `default` model, a next-open
entry fills at its own signal bar's close (look-ahead), and a study's evidence for such a
strategy is wrong. `reproduce_run` cannot rebuild a stored gap-aware run either: it drops the
model, so the config hash no longer matches and the run is refused.

Setting the model per run is not enough. A frozen candidate that does not record it would be
tested out-of-sample on different fills from the ones it was explored with.

## What changes

- **Study:** `create_study` takes `fill_model` (`default` | `gap_aware`, default `default`),
  fixed when the study is opened. Every run made for the study inherits it: in-sample, sweep,
  out-of-sample, walk-forward, breadth, cost stress and benchmarks.
- **Submit:** `submit_backtest` and `validate_config` take `fill_model`. Omitted, it is `default`
  outside a study and the study's inside one; a different one inside a study is refused as
  `study_mismatch`. An unknown value is `invalid_request` and nothing is queued.
- **Candidate:** `freeze_candidate` records the source run's model on the candidate before the
  candidate hash is computed, and every run built from the candidate uses it.
- **Reproduction:** `reproduce_run` rebuilds the model from the stored snapshot.
- **Reads:** `resolved` reports `fill_model` when it is not the default. `get_run` and
  `compare_runs` rows always report it (null for a paper session, whose fills came from a
  broker), and comparing runs with different models warns. Study and candidate views report it.
- **Schema:** `research_studies.fill_model` and `research_candidates.fill_model`
  (`VARCHAR(20) NOT NULL DEFAULT 'default'`, checked).
- **Order lists (tests and docs only):** engine tests pin that a bracket, or a linked entry and
  stop, whose entry is tagged `NEXT_OPEN` is protected on the entry bar itself.

## Out of scope

- Reading a strategy config's own `backtest.fill_model` in the MCP. The MCP does not read a
  config's `backtest` section today; the model is what the caller or the study says.
- Changing a study's model after it is opened (open a new study), or two models in one study.
- `fee_tier`, `spread_bps`: still refused in a study.
- CLI `backtest reproduce`, which has its own runner and does not carry the model.
- Live and paper sessions: no `src/core/live_*` or `src/cli/commands/live*` module is touched.

## Impact

- **Interfaces crossed:**
  - **MCP tool contract:** one optional input on `create_study`, `submit_backtest` and
    `validate_config`; additive keys in run, study and candidate views. No tool is added.
  - **DB schema:** migration `c5f8d2a6b1e7` on top of `e4a1b7c3d9f2`. It must be applied before
    this code reads studies.
- **Identity:** `default` stays out of the config and candidate hashes, so every stored hash
  still names the same run and candidate (pinned against hashes computed on `main` before the
  change). Snapshots, stored job specs and candidates without the field mean `default`.
- **Guard lists / pinned constants:** the Alembic head pin
  (`tests/unit/core/test_results_extractor.py`) and the head named in `CLAUDE.md` and
  `docs/agent/persistence.md` move to `c5f8d2a6b1e7`. `FROZEN_VIEWS`, `SIZE_BASELINE` and
  `REGISTERED_TOOLS` are unchanged. The accepted values are one constant (`FILL_MODELS`),
  checked against the code that builds each model.
