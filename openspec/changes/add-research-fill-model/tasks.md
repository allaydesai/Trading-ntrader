# Tasks

## 1. Order lists on a gap-aware venue
- [x] 1.1 Integration (`tests/integration/core/test_next_open_brackets.py`): a bracket and a
      linked entry + stop, long and short: entry at N+1's open; children working from N+1; stop
      and target can fill on N+1; an open beyond the stop exits at that open; no next bar opens
      nothing. Checked to fail on the default fill model.
- [x] 1.2 `src/core/next_open.py` docstring and `docs/agent/nautilus.md`.

## 2. Request and reads
- [x] 2.1 Unit (failing first, `tests/unit/mcp_server/test_fill_model.py`): config and candidate
      hashes pinned to `main`; `gap_aware` reaches the request, the summary and both hashes;
      unknown values refused; a stored spec without the field; run and compare views.
- [x] 2.2 `FillModelKind`, `FILL_MODELS`, `DEFAULT_FILL_MODEL` in `src/models/backtest_request.py`;
      `BacktestSpec.fill_model`; `runs.py`.
- [x] 2.3 Component (`tests/component/core/test_fill_model.py`): every value can be built.

## 3. Schema
- [x] 3.1 Integration (failing first, `tests/integration/db/test_fill_model_migration.py`): a
      populated database upgrades, downgrades and upgrades again; a lossy downgrade is
      refused; unknown values refused; existing columns skipped; offline SQL renders.
- [x] 3.2 Migration `c5f8d2a6b1e7`, ORM columns, head pin.

## 4. Studies, candidates, reproduction
- [x] 4.1 Integration (failing first, `tests/integration/mcp_server/test_fill_model_study.py`):
      every role's job carries the study's model, before and after the freeze; a conflicting model
      is `study_mismatch`; G2 finds the candidate's cell in a gap-aware sweep.
- [x] 4.2 Integration: a worker run of a study job fills a `NEXT_OPEN` entry at the next open
      under `gap_aware` and at the signal close under `default`; it freezes and reproduces with the
      same config hash and metrics.
- [x] 4.3 Component (`tests/component/mcp_server/test_fill_model_tools.py`): the three tools
      advertise it; unknown values queue nothing.
- [x] 4.4 `studies/` (spec, lifecycle, submit, sweeps, candidates, robustness, references, views)
      and the tools.

- [x] 4.5 Integration (failing first, `tests/integration/core/test_buy_and_hold_integration.py`):
      a gap-aware buy-and-hold ends flat on the last bar with the default model's return, also
      for FX and for a one-bar window (`RUN_END_TAG`).

## 5. Docs
- [x] 5.1 `docs/agent/nautilus.md`, `docs/agent/persistence.md`, `README.md`, `CLAUDE.md` (head).
