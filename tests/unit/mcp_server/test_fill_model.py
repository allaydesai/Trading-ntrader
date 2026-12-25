"""``fill_model`` across the research MCP: one per study, part of every run's identity.

``gap_aware`` changes what a run computes, so it is part of the config and candidate hashes;
``default`` is left out of them, so every hash computed before the field reached the MCP still
names the same run. Snapshots, specs and candidates without the field mean ``default``.
No database: rows are plain objects and the FX catalog lookup is stubbed.
"""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import get_args
from uuid import uuid4

import pytest

from src.db.models.research import ResearchCandidate, ResearchStudy
from src.mcp_server.errors import ToolFailure
from src.mcp_server.request import BacktestSpec, resolve
from src.mcp_server.runs import compare_view, run_view
from src.mcp_server.studies import candidates, references, sweeps
from src.mcp_server.studies.spec import StudySpec, build_study_spec
from src.mcp_server.studies.views import candidate_view
from src.mcp_server.tools import build_spec
from src.models.backtest_request import FILL_MODELS, BacktestRequest
from src.services.provenance import RunProvenance, compute_candidate_hash
from tests.unit.mcp_server.test_runs import _run as stored_run

pytestmark = pytest.mark.unit

WINDOW = dict(start=date(2000, 1, 1), end=date(2015, 12, 31))
SMA = dict(strategy="sma", symbol="QQQ", catalog="firstrate-etf", **WINDOW)
PARAMS = {"fast_period": 5, "slow_period": 30}
SPECS = {
    "etf_daily": dict(**SMA, params=PARAMS),
    "etf_benchmark": dict(
        strategy="buy_and_hold",
        symbol="SPY",
        start=date(2010, 1, 1),
        end=date(2015, 12, 31),
        catalog="firstrate-etf",
    ),
    "etf_stress": dict(**SMA, params=PARAMS, cost_multiplier=2.0),
    "coin_daily": dict(
        strategy="sma",
        symbol="BTC",
        start=date(2023, 1, 1),
        end=date(2024, 12, 31),
        catalog="firstrate-crypto",
    ),
}
#: (config hash, candidate hash) computed on origin/main before the MCP took ``fill_model``.
PRE_CHANGE_HASHES = {
    "etf_daily": (
        "9ff36e3cc419c90db921c06f1b0c7d8468bf0a7b911029b850999fc7b1c014cd",
        "32119533f5bfad7a79853b990dd54b79cc6f4b3e25959f9898317db335954695",
    ),
    "etf_benchmark": (
        "6a9b67d1132f8a550017c99cb326b8a14857c83f40839a9048715875ea0119eb",
        "109b07ca6b7530607f896a17e76a40df8a92739c7025ca92cce2ee97793f1c56",
    ),
    "etf_stress": (
        "4bc9e48850c2714ad8cbfac1a9b7eb983a4eba9b44b57f060bdcb923d53d38a2",
        "9765e9c43b30ba070c08f6ed2151727225eb47a83b9a09b36e52db82cf5274fb",
    ),
    "coin_daily": (
        "b0158357f51571617aa5d9fa657285591b3a2dee6f2b0caa1a77893aba974df1",
        "2792152fee72d9b7f408d813adb96e21f379d485ec5503e60d39470a4b216586",
    ),
}


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    monkeypatch.setattr("src.mcp_server.request.resolve_fx_symbol", lambda *args: None)
    monkeypatch.setattr(
        candidates, "git_provenance", lambda: RunProvenance(git_commit="a" * 40, git_dirty=False)
    )


def _resolve(**fields):
    return resolve(BacktestSpec(**fields), default_catalog="")


class TestIdentity:
    @pytest.mark.parametrize("explicit", [{}, {"fill_model": "default"}])
    @pytest.mark.parametrize("name", sorted(SPECS))
    def test_default_runs_keep_their_pre_change_hashes(self, name, explicit):
        resolved = _resolve(**SPECS[name], **explicit)
        hashes = (resolved.config_hash, compute_candidate_hash(resolved.request))
        assert hashes == PRE_CHANGE_HASHES[name]
        assert "fill_model" not in resolved.summary()

    @pytest.mark.parametrize("name", sorted(SPECS))
    def test_gap_aware_reaches_the_request_and_changes_both_hashes(self, name):
        """Crypto included: a gap-aware run is not refused for any asset class."""
        resolved = _resolve(**SPECS[name], fill_model="gap_aware")
        assert resolved.request.fill_model == "gap_aware"
        assert resolved.summary()["fill_model"] == "gap_aware"
        config_hash, candidate_hash = PRE_CHANGE_HASHES[name]
        assert resolved.config_hash != config_hash
        assert compute_candidate_hash(resolved.request) != candidate_hash

    def test_a_stored_spec_without_the_field_is_a_default_run(self):
        stored = BacktestSpec(**SPECS["etf_daily"]).model_dump(mode="json")
        del stored["fill_model"]
        assert BacktestSpec(**stored).fill_model == "default"

    @pytest.mark.parametrize("bad", ["next_open", "GAP_AWARE", "", None])
    def test_an_unknown_model_is_refused_naming_the_field(self, bad):
        with pytest.raises(ToolFailure) as exc:
            build_spec(**SPECS["etf_daily"], fill_model=bad)
        assert exc.value.code == "invalid_request"
        assert "fill_model" in exc.value.message and "gap_aware" in exc.value.message


class TestVocabulary:
    """Requests, specs and the database accept the same values (see also the component test that
    builds each one)."""

    def test_the_stored_values_are_the_ones_a_request_takes(self):
        annotations = [
            BacktestRequest.model_fields["fill_model"].annotation,
            BacktestSpec.model_fields["fill_model"].annotation,
            StudySpec.model_fields["fill_model"].annotation,
        ]
        assert [set(get_args(a)) for a in annotations] == [set(FILL_MODELS)] * 3

    @pytest.mark.parametrize("model", [ResearchStudy, ResearchCandidate])
    def test_the_column_is_required_with_a_server_default(self, model):
        column = model.__table__.c.fill_model
        assert column.nullable is False
        assert str(column.server_default.arg) == "default"
        checks = [str(c.sqltext) for c in model.__table__.constraints if hasattr(c, "sqltext")]
        assert "fill_model IN ('default', 'gap_aware')" in checks


STUDY_FIELDS = dict(
    slug="s",
    title="t",
    hypothesis="h",
    strategy="sma_crossover",
    symbols=["AAPL"],
    in_sample_start=date(2015, 1, 1),
    in_sample_end=date(2020, 12, 31),
    out_of_sample_start=date(2021, 1, 1),
    out_of_sample_end=date(2023, 12, 31),
)


class TestStudySpec:
    def test_it_is_default_unless_given(self):
        assert build_study_spec(**STUDY_FIELDS).fill_model == "default"
        assert build_study_spec(**STUDY_FIELDS, fill_model="gap_aware").fill_model == "gap_aware"

    def test_an_unknown_model_is_refused(self):
        with pytest.raises(ToolFailure) as exc:
            build_study_spec(**STUDY_FIELDS, fill_model="next_open")
        assert exc.value.code == "invalid_study" and "fill_model" in exc.value.message


def _study(fill_model: str = "default"):
    return SimpleNamespace(
        id=1,
        slug="s",
        current_version=1,
        strategy_type="sma_crossover",
        catalog="firstrate-etf",
        symbols=["AAPL"],
        timeframe="1-DAY",
        starting_balance=1_000_000,
        fill_model=fill_model,
        is_start=date(2015, 1, 1),
        is_end=date(2020, 12, 31),
        oos_start=date(2021, 1, 1),
        oos_end=date(2023, 12, 31),
    )


def _trial_run(**snapshot):
    return SimpleNamespace(
        run_id=uuid4(),
        strategy_type="sma_crossover",
        instrument_symbol="AAPL",
        config_snapshot={"config": PARAMS, "fill_seed": 42, "bar_type": "1-DAY-LAST", **snapshot},
        data_source="catalog:firstrate-etf",
        initial_capital=1_000_000,
        git_commit=None,
        execution_status="success",
        config_hash="h" * 64,
        start_date=datetime(2015, 1, 1, tzinfo=timezone.utc),
        end_date=datetime(2020, 12, 31, tzinfo=timezone.utc),
    )


class TestCandidate:
    def test_it_is_frozen_with_the_runs_model_before_it_is_hashed(self):
        """Set on the new object, never left to the column default applied at flush."""
        study = _study("gap_aware")
        frozen, _ = candidates._new_candidate(study, _trial_run(fill_model="gap_aware"))
        plain, _ = candidates._new_candidate(_study(), _trial_run())
        assert frozen.fill_model == "gap_aware"
        assert frozen.candidate_hash != plain.candidate_hash
        spec = candidates._candidate_spec(frozen, study.oos_start, study.oos_end)
        assert spec.fill_model == "gap_aware"
        again = compute_candidate_hash(resolve(spec, default_catalog="").request)
        assert again == frozen.candidate_hash
        assert candidate_view(frozen)["fill_model"] == "gap_aware"

    @pytest.mark.parametrize("snapshot", [{}, {"fill_model": None}])
    def test_a_legacy_snapshot_freezes_as_default(self, snapshot):
        candidate, _ = candidates._new_candidate(_study(), _trial_run(**snapshot))
        assert candidate.fill_model == "default"

    def test_a_legacy_candidate_without_the_field_runs_as_default(self):
        candidate, _ = candidates._new_candidate(_study(), _trial_run())
        candidate.fill_model = None
        spec = candidates._candidate_spec(candidate, date(2021, 1, 1), date(2023, 12, 31))
        assert spec.fill_model == "default"
        request = resolve(spec, default_catalog="").request
        assert compute_candidate_hash(request) == candidate.candidate_hash

    @pytest.mark.parametrize("model", ["default", "gap_aware"])
    def test_a_sweep_cell_before_a_freeze_takes_the_studys(self, model):
        assert sweeps._spec(_study(model), None, PARAMS).fill_model == model


class TestReproduction:
    @pytest.mark.parametrize(
        ("snapshot", "expected"),
        [({}, "default"), ({"fill_model": "gap_aware"}, "gap_aware")],
    )
    def test_it_is_rebuilt_from_the_snapshot(self, snapshot, expected):
        assert references._reproducible_spec(_trial_run(**snapshot)).fill_model == expected


def _stored(fill_model: str | None = None, run_type: str = "backtest"):
    run = stored_run()
    if fill_model is not None:
        run.config_snapshot = {**run.config_snapshot, "fill_model": fill_model}
    run.run_type = run_type
    return run


class TestRunView:
    def test_a_run_reports_its_model(self):
        assert run_view(_stored())["fill_model"] == "default"
        assert run_view(_stored("gap_aware"))["fill_model"] == "gap_aware"

    def test_a_paper_run_was_filled_by_a_broker_not_a_model(self):
        assert run_view(_stored(run_type="paper"))["fill_model"] is None

    def test_comparing_different_models_warns(self):
        def warnings(*models):
            runs = [_stored(model) for model in models]
            view = compare_view(runs, requested=[str(r.run_id) for r in runs])
            return [w for w in view["warnings"] if "fill model" in w]

        assert warnings(None, None) == [] and warnings("gap_aware", "gap_aware") == []
        assert len(warnings(None, "gap_aware")) == 1
