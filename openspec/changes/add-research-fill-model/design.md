# Design

## D1. The model belongs to the study, not the run

The gates compare a study's runs with each other: a cell with its neighbours, out-of-sample with
in-sample, a candidate with its benchmark. Those comparisons mean something only if every run
filled its orders the same way. So the model is a property of the study, like its timeframe and
catalog, and a run may repeat it but not change it.

Alternative considered: a per-run field recorded on each trial. Rejected: it allows a study whose
evidence mixes fills, and every gate check would need to filter for it.

Benchmarks inherit it too. Buy-and-hold's entry is an untagged market order, which fills at the
same price under both models. Its exit is sent as the run stops, when a gap-aware venue has no
later bar to release it on, so both orders are tagged `RUN_END`: on the run's last bar the venue
fills such an order at that bar's close and time, as the default model does (the entry needs it
when the run has a single bar). The clock is not advanced to release it, because a stamp past
17:00 New York belongs to the next FX trade date. The tag is opt-in: any other order still in
flight when a run ends stays unfilled, as before.

## D2. `default` stays out of the hashes

`compute_config_hash` and `compute_candidate_hash` already leave the model out when it is
`default` and include it otherwise. Nothing changes there: existing hashes stay valid, and the G2
neighbourhood check, which finds the candidate's own sweep cell by config hash, works in a
gap-aware study because the sweep and the candidate carry the same model.

## D3. The candidate's model is set before its hash

SQLAlchemy applies a column default when the row is flushed, after `_new_candidate` has computed
the candidate hash from the same object. The model is therefore read from the source run's
snapshot and set explicitly. A snapshot without one is a `default` run: the orchestrator records
the model only when it is not the default.

## D4. Unknown and conflicting values are different errors

Inside a study an unknown value is `invalid_request` and a known but different one is
`study_mismatch`; the value is checked before the study is loaded. Tools take a string, not an
enum, so a bad value comes back as the usual `{ok: false, error}` with a fix instead of a
protocol-level error.

## D5. Migration

Each column is added with its CHECK in one `ADD COLUMN IF NOT EXISTS` statement, so a schema built
from the models is skipped as a whole, `DROP COLUMN` removes the check with the column, and
`--sql` still renders. A constant default makes it a catalog-only change.

A downgrade is refused while any study or candidate is not `default`. Dropping the column would
forget the model, upgrading again would call those rows `default`, and only some runs of a
candidate compare its hash first, so later evidence could be filled differently without notice. Both
tables are locked before the check, so a study cannot be opened between it and the drop.

## D6. No asset class is refused

Gap-aware FX and crypto runs exist through configs today. The margin gate already refuses
`NEXT_OPEN` *entries* on spot FX and crypto at run time; exits and stops are fine, so the MCP does
not refuse the model itself.
