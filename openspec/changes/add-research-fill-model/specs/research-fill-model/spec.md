## ADDED Requirements

### Requirement: The research MCP takes a run's fill model
`submit_backtest` and `validate_config` SHALL accept an optional `fill_model` of `default` or
`gap_aware`. Outside a study, an omitted one SHALL mean `default`. Any other value SHALL be refused
as `invalid_request` naming the field, and nothing SHALL be queued. No asset class SHALL be refused
because of the model.

#### Scenario: a gap-aware run
- **WHEN** `submit_backtest` is called with `fill_model` `gap_aware`
- **THEN** the job's stored spec and its `resolved` summary carry `gap_aware`, and the worker fills
  an order tagged `NEXT_OPEN` at the next bar's open

#### Scenario: an unknown model
- **WHEN** `submit_backtest` is called with `fill_model` `next_open`, with or without a study
- **THEN** the error is `invalid_request` and no job is queued

### Requirement: Default runs keep their identity
The fill model SHALL be part of a run's config hash and a candidate's hash only when it is not
`default`. A run snapshot, stored job spec or candidate without a fill model SHALL be treated as
`default`.

#### Scenario: hashes from before the field
- **WHEN** a request that names no fill model, or `default`, is resolved
- **THEN** its config hash and candidate hash equal those computed before the field existed

### Requirement: A study has one fill model
`create_study` SHALL accept `fill_model`, fixed for the study. Every run made for the study
(in-sample, sweep, out-of-sample, walk-forward, breadth, cost stress and benchmark) SHALL use it.
Naming a different model on a study run SHALL be refused as `study_mismatch`; naming the study's own
SHALL be accepted.

#### Scenario: inherited by every role
- **WHEN** a study is opened with `gap_aware` and its runs are submitted without a fill model
- **THEN** every job's spec carries `gap_aware`

#### Scenario: a conflicting model
- **WHEN** `submit_backtest(study=...)` names `default` in a `gap_aware` study
- **THEN** the error is `study_mismatch` and no job is queued

### Requirement: A frozen candidate keeps its fill model
`freeze_candidate` SHALL record the source run's fill model on the candidate and include it in the
candidate hash when it is not `default`. Runs built from the candidate SHALL use the recorded model.

#### Scenario: the candidate's own sweep cell
- **WHEN** a gap-aware study has a sweep containing the candidate's parameters
- **THEN** the G2 neighbourhood check finds the candidate's cell in that sweep

### Requirement: Reproductions use the stored fill model
`reproduce_run` SHALL rebuild a run with the fill model in its stored snapshot.

#### Scenario: reproducing a gap-aware run
- **WHEN** `reproduce_run` is called for a run stored with `gap_aware`
- **THEN** the reproduction resolves to the stored config hash

### Requirement: Reads report the fill model
`get_run` and `compare_runs` rows SHALL report `fill_model`, null for a paper session, and
`compare_runs` SHALL warn when the backtests compared used different models. Study and candidate
views SHALL report it.

#### Scenario: comparing across models
- **WHEN** a `default` run and a `gap_aware` run are compared
- **THEN** the warnings say the fill models differ
