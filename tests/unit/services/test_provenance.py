"""Unit tests for run provenance: git state and config hash (MCP spec S2.3)."""

import subprocess
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from src.models.backtest_request import BacktestRequest
from src.models.run_provenance import RunProvenance
from src.services.provenance import (
    compute_candidate_hash,
    compute_config_hash,
    git_provenance,
    run_provenance,
)

pytestmark = pytest.mark.unit


def _request(**overrides) -> BacktestRequest:
    fields = {
        "strategy_type": "sma_crossover",
        "strategy_path": "src.core.strategies.sma_crossover:SMACrossover",
        "config_path": "src.core.strategies.sma_crossover:SMAConfig",
        "strategy_config": {"fast_period": 10, "slow_period": 20},
        "symbol": "QQQ",
        "instrument_id": "QQQ.NAMED_CATALOG",
        "start_date": datetime(2000, 1, 1, tzinfo=timezone.utc),
        "end_date": datetime(2015, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc),
        "bar_type": "1-DAY-LAST",
        "starting_balance": Decimal("1000000"),
        "catalog_name": "firstrate-etf",
    }
    fields.update(overrides)
    return BacktestRequest(**fields)


class TestComputeConfigHash:
    def test_is_a_sha256_hex_digest(self):
        digest = compute_config_hash(_request())
        assert len(digest) == 64
        int(digest, 16)

    def test_is_deterministic(self):
        assert compute_config_hash(_request()) == compute_config_hash(_request())

    def test_ignores_param_insertion_order(self):
        a = _request(strategy_config={"fast_period": 10, "slow_period": 20})
        b = _request(strategy_config={"slow_period": 20, "fast_period": 10})
        assert compute_config_hash(a) == compute_config_hash(b)

    def test_ignores_decimal_trailing_zeros(self):
        a = _request(starting_balance=Decimal("1000000"))
        b = _request(starting_balance=Decimal("1000000.00"))
        assert compute_config_hash(a) == compute_config_hash(b)

    def test_ignores_persist_flag_and_config_file_path(self):
        a = _request(persist=True, config_file_path=None)
        b = _request(persist=False, config_file_path="/tmp/x.yaml")
        assert compute_config_hash(a) == compute_config_hash(b)

    @pytest.mark.parametrize(
        "override",
        [
            {"strategy_config": {"fast_period": 11, "slow_period": 20}},
            {"symbol": "SPY", "instrument_id": "SPY.NAMED_CATALOG"},
            {"bar_type": "1-HOUR-LAST"},
            {"start_date": datetime(2001, 1, 1, tzinfo=timezone.utc)},
            {"end_date": datetime(2014, 12, 31, tzinfo=timezone.utc)},
            {"starting_balance": Decimal("500000")},
            {"catalog_name": "firstrate-stocks"},
            {"strategy_path": "src.core.strategies.sma_momentum:SMAMomentum"},
            {"fill_seed": 7},
        ],
    )
    def test_changes_when_a_run_defining_field_changes(self, override):
        assert compute_config_hash(_request(**override)) != compute_config_hash(_request())

    def test_handles_decimal_params(self):
        req = _request(strategy_config={"position_size_pct": Decimal("10.0")})
        same = _request(strategy_config={"position_size_pct": Decimal("10")})
        assert compute_config_hash(req) == compute_config_hash(same)


class TestGitProvenance:
    def test_reads_this_repository(self):
        repo = Path(__file__).resolve().parents[3]
        info = git_provenance(repo)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
        ).stdout.strip()
        assert info.git_commit == head
        assert isinstance(info.git_dirty, bool)

    def test_outside_a_repository_returns_nones(self, tmp_path):
        info = git_provenance(tmp_path)
        assert info.git_commit is None
        assert info.git_dirty is None
        assert info.strategies_commit is None

    def test_detects_a_dirty_tree(self, tmp_path):
        def git(*args):
            subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

        git("init", "-q")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x")
        assert git_provenance(tmp_path).git_dirty is False
        (tmp_path / "new.txt").write_text("x")
        assert git_provenance(tmp_path).git_dirty is True


def test_run_provenance_combines_git_and_hash(tmp_path):
    prov = run_provenance(_request(), repo_root=tmp_path)
    assert isinstance(prov, RunProvenance)
    assert prov.config_hash == compute_config_hash(_request())
    assert prov.git_commit is None


class TestComputeCandidateHash:
    """A frozen candidate's identity: everything in the config hash except the window."""

    def test_same_candidate_on_another_window_has_the_same_hash(self):
        oos = _request(
            start_date=datetime(2016, 1, 1, tzinfo=timezone.utc),
            end_date=datetime(2025, 12, 31, tzinfo=timezone.utc),
        )
        assert compute_candidate_hash(oos) == compute_candidate_hash(_request())
        assert compute_config_hash(oos) != compute_config_hash(_request())

    @pytest.mark.parametrize(
        "change",
        [
            {"strategy_config": {"fast_period": 11, "slow_period": 20}},
            {"symbol": "SPY", "instrument_id": "SPY.NAMED_CATALOG"},
            {"bar_type": "1-HOUR-LAST"},
            {"fill_seed": 7},
            {"starting_balance": Decimal("50000")},
            {"catalog_name": "firstrate-stocks"},
        ],
    )
    def test_anything_that_changes_the_strategy_changes_the_hash(self, change):
        assert compute_candidate_hash(_request(**change)) != compute_candidate_hash(_request())

    def test_differs_from_the_config_hash(self):
        assert compute_candidate_hash(_request()) != compute_config_hash(_request())


class TestCostMultiplier:
    """Phase 4 cost stress: the multiplier is part of a run's identity only when it is not 1."""

    def test_the_default_multiplier_leaves_every_existing_hash_unchanged(self):
        assert compute_config_hash(_request(cost_multiplier=1.0)) == compute_config_hash(_request())
        assert compute_candidate_hash(_request(cost_multiplier=1)) == compute_candidate_hash(
            _request()
        )

    def test_a_stressed_run_is_a_different_run(self):
        assert compute_config_hash(_request(cost_multiplier=2.0)) != compute_config_hash(_request())
        assert compute_config_hash(_request(cost_multiplier=2.0)) == compute_config_hash(
            _request(cost_multiplier=2)
        )


class TestFillModel:
    """A non-default fill model is part of a run's identity; the default changes nothing."""

    # Digests of this fixture under the implementation before `fill_model` existed (main at
    # 38f7985): a default run must keep naming the same run, implicitly or explicitly.
    CONFIG_HASH = "41d57eef4bb517db2233e0aa35d5d3383cb497ba49ab94afeec7ef1fecd90b27"
    CANDIDATE_HASH = "5eb60cc6772b7e380786124f3269b03abe24095656f695a39efcd1e68bf19746"

    @pytest.mark.parametrize("overrides", [{}, {"fill_model": "default"}])
    def test_the_default_model_leaves_every_existing_hash_unchanged(self, overrides):
        assert compute_config_hash(_request(**overrides)) == self.CONFIG_HASH
        assert compute_candidate_hash(_request(**overrides)) == self.CANDIDATE_HASH

    def test_a_gap_aware_run_is_a_different_run(self):
        assert compute_config_hash(_request(fill_model="gap_aware")) != compute_config_hash(
            _request()
        )


class TestFxSpreadPips:
    """An FX spread override (``--spread-pips``, M5) is identity only when set."""

    def test_unset_leaves_every_existing_hash_unchanged(self):
        assert compute_config_hash(_request(fx_spread_pips=None)) == TestFillModel.CONFIG_HASH
        assert compute_candidate_hash(_request()) == TestFillModel.CANDIDATE_HASH

    def test_an_override_is_a_different_run(self):
        wide = compute_config_hash(_request(fx_spread_pips=Decimal("1.5")))
        assert wide != TestFillModel.CONFIG_HASH
        assert wide != compute_config_hash(_request(fx_spread_pips=Decimal("2")))


class TestBaselineSettingsAreNotPartOfTheRun:
    """Random-entry baseline settings size the comparison, not the run (design D10)."""

    def test_defaults(self):
        request = _request()
        assert request.baseline_iterations == 1000
        assert request.baseline_seed == 0
        assert request.holdout_start is None

    def test_baseline_settings_change_neither_hash(self):
        plain = _request()
        sized = _request(
            baseline_iterations=200,
            baseline_seed=7,
            holdout_start=datetime(2010, 1, 1, tzinfo=timezone.utc).date(),
        )
        off = _request(baseline_iterations=0)
        assert compute_config_hash(plain) == compute_config_hash(sized) == compute_config_hash(off)
        assert compute_candidate_hash(plain) == compute_candidate_hash(sized)

    def test_negative_iterations_are_refused(self):
        with pytest.raises(ValueError):
            _request(baseline_iterations=-1)
