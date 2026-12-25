# Tasks

- [x] 1. `RUN_END`: component and engine tests (failing first), then the type and status guard.
- [x] 2. Limits marketable at the open: engine tests (failing first) for brackets, resting limits,
      thin bars, targets activated intrabar, off-tick opens and the default model; then the fix.
- [x] 3. Limits cancelled, modified or sent after the open: engine tests (failing first), then the
      fix.
- [x] 4. Docs: `docs/agent/nautilus.md`, `README.md`, module docstrings.
- [x] 5. Limits released by a timer between bars, and tagged IOC/FOK targets gapped through: engine
      tests (failing first), then the fix.
- [x] 6. Cancels and modifies sent after the open, targets of late stop entries, GTD limits expired
      before the open and limits re-priced while queued: engine tests (failing first), then the fix.
