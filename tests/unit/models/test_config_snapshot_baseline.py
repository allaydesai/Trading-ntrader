"""The baseline's settings ride in the config snapshot for the record, omitted when off."""

import pytest

from src.models.config_snapshot import StrategyConfigSnapshot

pytestmark = pytest.mark.unit

BASE = dict(strategy_path="src.x:Y", config_path="config/x.yaml", config={"a": 1})


def test_baseline_settings_are_kept():
    settings = {"iterations": 200, "seed": 7, "holdout_start": "2020-01-01"}
    dumped = StrategyConfigSnapshot(**BASE, baseline=settings).model_dump()
    assert dumped["baseline"] == settings


def test_no_baseline_leaves_the_row_unchanged():
    assert "baseline" not in StrategyConfigSnapshot(**BASE).model_dump()
