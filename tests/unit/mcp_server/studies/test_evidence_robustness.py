"""Robustness evidence read from a study's stored analyses."""

from types import SimpleNamespace

import pytest

from src.mcp_server.studies.evidence_robustness import monte_carlo_facts, walk_forward_facts

pytestmark = pytest.mark.unit


class _Repo:
    def __init__(self, analyses):
        self._analyses = analyses

    def analyses(self, study, kind=None):
        return [a for a in self._analyses if kind is None or a.kind == kind]


def test_walk_forward_facts_carry_the_cells_that_did_not_finish():
    analysis = SimpleNamespace(
        kind="walk_forward",
        status="completed",
        candidate_pk=1,
        analysis_id="w1",
        result={
            "efficiency": 0.9,
            "windows": [{}, {}],
            "windows_used": 2,
            "negative_windows": 0,
            "excluded_windows": [],
            "runs": {"j1": "r1", "j2": "r2"},
            "missing_cells": ["j3", "j4", "j5"],
        },
    )
    facts = walk_forward_facts(_Repo([analysis]), None, SimpleNamespace(id=1))
    assert facts is not None and facts.missing_cells == 3


def test_monte_carlo_facts_carry_the_oos_drawdown_on_the_closed_trade_basis():
    analysis = SimpleNamespace(
        kind="monte_carlo",
        status="completed",
        analysis_id="m1",
        request={"run_id": "r1"},
        result={"simulations": {"bootstrap": {"max_drawdown": {"p5": -0.053}}}},
    )
    candidate = SimpleNamespace(source_run_id="r1")
    facts = monte_carlo_facts(_Repo([analysis]), None, candidate, lambda: -0.04)
    assert facts is not None and facts.drawdown_p5 == -0.053
    assert facts.oos_closed_trade_drawdown == -0.04
    assert facts.drawdown_basis == "closed_trade"  # unlabelled analyses predate the field
    assert monte_carlo_facts(_Repo([analysis]), None, candidate).oos_closed_trade_drawdown is None


def test_the_oos_drawdown_is_not_read_without_a_monte_carlo():
    def read():
        raise AssertionError("read the OOS trades with no Monte Carlo to judge them against")

    assert monte_carlo_facts(_Repo([]), None, SimpleNamespace(source_run_id="r1"), read) is None
