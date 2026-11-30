"""get_regime_scorecard through an in-memory MCP client, on test doubles (tasks.md 3.5).

The repositories are replaced by fakes, so no database is needed: the tool must return the
stored card with the versions it read, and refuse with a fix when no card exists.
"""

from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest
from mcp import Client

from src.core.regimes.definition import build_definition, definition_hash
from src.mcp_server.analysis import regime_calendar
from src.mcp_server.context import ServerContext
from src.mcp_server.server import build_server
from src.mcp_server.settings import McpSettings

pytestmark = pytest.mark.component

REPORT = UUID("00000000-0000-0000-0000-00000000c0de")
VERSIONS = {
    "ground_truth": SimpleNamespace(id=11, version=2, build_no=3, label_set="ground_truth"),
    "detector": SimpleNamespace(id=12, version=2, build_no=1, label_set="detector"),
}
CARD = {
    "hindsight": True,
    "stamp": "hindsight, not tradeable",
    "kind": "scorecard",
    "calendar": [
        {"version_id": 11, "version": 2, "build_no": 3, "label_set": "ground_truth"},
        {"version_id": 12, "version": 2, "build_no": 1, "label_set": "detector"},
    ],
    "lag_days": 1,
    "trend": {"sma200": {"flips_per_year": 4.1, "scales": {}}},
    "volatility": {"days": 10, "agreement": 0.7},
}


class FakeRepo:
    def __init__(self, session):
        self.asked: list = []

    def latest_revision(self, reference, catalog, label_set, hash_, **_):
        assert hash_ == definition_hash(build_definition(label_set))  # the default definition
        return VERSIONS[label_set] if (reference, catalog) == ("SPY", "firstrate-etf") else None

    def find_version(self, reference, catalog, label_set, number):
        return SimpleNamespace(id=100 + number, version=number, build_no=1, label_set=label_set)


def _reports(card):
    class FakeReports:
        asked: list = []

        def __init__(self, session):
            pass

        def latest_scorecard(self, ids, scorecard_version):
            assert scorecard_version == regime_calendar.SCORECARD_VERSION  # current cards only
            FakeReports.asked.append(ids)
            if card is None or ids != [11, 12]:
                return None
            created = datetime(2026, 11, 29, tzinfo=timezone.utc)
            graded = [{"version_id": 11, "build_no": 3}, {"version_id": 12, "build_no": 1}]
            return SimpleNamespace(
                report_id=REPORT, created_at=created, result=card, calendar_version_ids=graded
            )

    return FakeReports


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(regime_calendar, "get_sync_session", lambda: nullcontext(object()))
    monkeypatch.setattr(regime_calendar, "SyncRegimeRepository", FakeRepo)
    return build_server(ServerContext(settings=McpSettings(_env_file=None, jobs_dir=tmp_path)))


async def _call(server, args=None):
    async with Client(server) as client:
        result = await client.call_tool("get_regime_scorecard", args or {})
    assert not result.is_error, result.content
    return result.structured_content


async def test_returns_the_stored_card_with_the_versions_it_used(server, monkeypatch):
    reports = _reports(CARD)
    monkeypatch.setattr(regime_calendar, "SyncRegimeReportRepository", reports)
    data = await _call(server)
    assert data["ok"] is True
    assert data["report_id"] == str(REPORT)
    assert data["calendar"] == CARD["calendar"]
    assert data["hindsight"] is True and data["stamp"] == "hindsight, not tradeable"
    assert data["trend"] == CARD["trend"] and data["volatility"] == CARD["volatility"]
    assert reports.asked == [[11, 12]]  # the default versions of both label sets
    assert data["stale"] is False  # graded at both versions' current builds


async def test_refuses_with_a_fix_when_no_card_exists(server, monkeypatch):
    monkeypatch.setattr(regime_calendar, "SyncRegimeReportRepository", _reports(None))
    data = await _call(server)
    assert data["ok"] is False
    assert data["error"]["code"] == "no_scorecard"
    assert "build_regime_calendar" in data["error"]["fix"]


async def test_a_pinned_version_is_looked_up_by_number(server, monkeypatch):
    reports = _reports(CARD)
    monkeypatch.setattr(regime_calendar, "SyncRegimeReportRepository", reports)
    data = await _call(server, {"detector_version": 1})
    assert data["error"]["code"] == "no_scorecard"
    assert reports.asked == [[11, 101]]


async def test_no_calendar_is_refused_before_any_report_read(server, monkeypatch):
    reports = _reports(CARD)
    monkeypatch.setattr(regime_calendar, "SyncRegimeReportRepository", reports)
    data = await _call(server, {"benchmark_symbol": "TLT"})
    assert data["error"]["code"] == "no_calendar" and data["error"]["fix"]
    assert reports.asked == []
