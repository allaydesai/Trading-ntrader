"""MCP ``get_run`` carries the run's random-entry baseline (additive key; no new tool)."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from src.mcp_server import runs
from src.mcp_server.runs import compare_view, run_view
from src.mcp_server.server import REGISTERED_TOOLS
from tests.unit.mcp_server.test_runs import _run

pytestmark = pytest.mark.unit

PARTS = [{"part": "full", "status": "ok", "variants": {"random_long": {"p_values": {}}}}]


def test_run_view_includes_the_baseline_parts():
    assert run_view(_run(), baseline=PARTS)["baseline"] == PARTS


def test_a_run_without_rows_has_a_null_baseline():
    assert run_view(_run())["baseline"] is None


def test_get_run_reads_the_stored_parts(monkeypatch):
    run = _run()

    @contextmanager
    def session():
        yield SimpleNamespace()

    monkeypatch.setattr(runs, "get_sync_session", session)
    monkeypatch.setattr(
        runs, "SyncBacktestRepository", lambda s: SimpleNamespace(find_by_run_id=lambda u: run)
    )
    seen = {}

    def find_parts(run_id):
        seen["run_id"] = run_id
        return PARTS

    monkeypatch.setattr(
        runs, "SyncBaselineRepository", lambda s: SimpleNamespace(find_parts=find_parts)
    )
    view = runs.get_run(str(run.run_id))
    assert view["baseline"] == PARTS
    assert seen["run_id"] == run.run_id


def test_compare_rows_are_unchanged():
    a, b = _run(), _run()
    rows = compare_view([a, b], requested=[str(a.run_id), str(b.run_id)])["rows"]
    assert all("baseline" not in row for row in rows)


def test_no_tool_was_added():
    assert "get_run" in REGISTERED_TOOLS
    assert not any("baseline" in name for name in REGISTERED_TOOLS)
