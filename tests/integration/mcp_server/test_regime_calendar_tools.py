"""Regime calendar tools through an in-memory MCP client (tasks.md 1.11).

Bars come from a fixture frame (the catalog read is stubbed). Storage is real Postgres in
a throwaway schema, because the append-only rules live in PL/pgSQL triggers; the schema
is built by ``create_all``, whose hooks install the migration's trigger SQL. Integration
tier (``--forked``), since it needs Postgres; the bar-stamp checks that need no database
are ``tests/component/mcp_server/test_regime_reference_bars.py``.
"""

from contextlib import contextmanager
from datetime import date

import numpy as np
import pandas as pd
import pytest
from mcp import Client
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from src.config import get_settings
from src.core.regimes.scorecard import scorecard
from src.db.base import Base
from src.db.models.regime import (
    RegimeCalendarBuild,
    RegimeCalendarVersion,
    RegimeLabel,
    RegimeReport,
)
from src.db.repositories.regime_repository_sync import SyncRegimeRepository
from src.mcp_server.analysis import regime_calendar
from src.mcp_server.context import ServerContext
from src.mcp_server.server import build_server
from src.mcp_server.settings import McpSettings
from tests.integration.mcp_server.conftest import requires_postgres

pytestmark = [pytest.mark.integration, requires_postgres]

TABLES = [
    t.__table__ for t in (RegimeCalendarVersion, RegimeLabel, RegimeCalendarBuild, RegimeReport)
]
#: Detector version 1 (``sma200`` only), as stored for SPY, QQQ, IWM, ES and NQ.
DETECTOR_V1 = {"sma50": None, "channel100": None, "swing5": None, "volatility": None}
PANEL = ["sma200", "sma50", "channel100", "swing5", "volatility"]


def _postgres_url() -> str | None:
    url = get_settings().database_url
    if not url:
        return None
    try:
        with create_engine(url).connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        return None
    return url


def make_bars(n: int, seed: int = 5) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, n)))
    days = pd.bdate_range("2000-01-03", periods=n).date
    frame = pd.DataFrame(
        {"open": close * 0.999, "high": close * 1.006, "low": close * 0.994, "close": close},
        index=pd.Index(days, name="session_date"),
    )
    return frame.round(4)


@pytest.fixture
def store(request, monkeypatch):
    """A scratch schema holding only the regime tables; yields a session maker."""
    url = _postgres_url()
    if url is None:
        pytest.skip("needs Postgres")
    worker = getattr(request.config, "workerinput", {}).get("workerid", "master")
    schema = f"test_regime_{worker}".replace("-", "_")
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        Base.metadata.create_all(conn, tables=TABLES, checkfirst=False)
    maker = sessionmaker(engine, expire_on_commit=False)

    @contextmanager
    def session():
        s = maker()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    monkeypatch.setattr(regime_calendar, "get_sync_session", session)
    yield session
    engine.dispose()
    with create_engine(url).begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


@pytest.fixture
def bars(monkeypatch):
    """The catalog the tools read; tests replace ``holder["frame"]`` to change it."""
    holder = {"frame": make_bars(700)}
    monkeypatch.setattr(regime_calendar, "load_reference_bars", lambda c, s: holder["frame"])
    return holder


@pytest.fixture
def server(tmp_path):
    return build_server(ServerContext(settings=McpSettings(_env_file=None, jobs_dir=tmp_path)))


async def _call(server, name, args=None):
    async with Client(server) as client:
        result = await client.call_tool(name, args or {})
    assert not result.is_error, result.content
    return result.structured_content


def _snapshot(store, label_set: str, version: int = 1) -> list[tuple]:
    with store() as session:
        repo = SyncRegimeRepository(session)
        found = repo.find_version("SPY", "firstrate-etf", label_set, version)
        read = repo.ground_truth_labels if label_set == "ground_truth" else repo.detector_labels
        return [(r.session_date, r.labels, r.bar_hash, r.inserted_in_build) for r in read(found)]


async def test_first_build_creates_both_versions(server, store, bars):
    data = await _call(server, "build_regime_calendar")
    assert data["ok"] is True
    for label_set in ("ground_truth", "detector"):
        version = data["versions"][label_set]
        assert (version["version"], version["input_revision"], version["build_no"]) == (1, 1, 1)
        assert version["action"] == "created" and version["rows"] == 700
        assert version["data_start"] == "2000-01-03"
    assert "volatility_median" in data["versions"]["ground_truth"]["frozen_stats"]


async def test_same_definition_again_is_a_no_op(server, store, bars):
    await _call(server, "build_regime_calendar")
    before = (_snapshot(store, "ground_truth"), _snapshot(store, "detector"))
    data = await _call(server, "build_regime_calendar")
    assert {v["action"] for v in data["versions"].values()} == {"up_to_date"}
    assert {v["build_no"] for v in data["versions"].values()} == {1}
    assert (_snapshot(store, "ground_truth"), _snapshot(store, "detector")) == before


async def test_new_bars_append_rows_and_fill_ground_truth(server, store, bars):
    full = make_bars(760)
    bars["frame"] = full.iloc[:700]
    await _call(server, "build_regime_calendar")
    detector_before = _snapshot(store, "detector")
    truth_before = _snapshot(store, "ground_truth")
    bars["frame"] = full
    data = await _call(server, "build_regime_calendar")
    for label_set in ("ground_truth", "detector"):
        version = data["versions"][label_set]
        assert (version["action"], version["rows_added"], version["build_no"]) == (
            "appended",
            60,
            2,
        )
    assert data["versions"]["ground_truth"]["values_filled"] > 0
    assert _snapshot(store, "detector")[:700] == detector_before
    truth_after = _snapshot(store, "ground_truth")[:700]
    for (day, old, hash_, built), (day2, new, hash2, built2) in zip(truth_before, truth_after):
        assert (day, hash_, built) == (day2, hash2, built2)
        assert all(new[k] == v for k, v in old.items() if v is not None)


async def test_changed_past_bar_is_refused_then_relabelled_as_revision_two(server, store, bars):
    await _call(server, "build_regime_calendar")
    changed = bars["frame"].copy()
    changed.iloc[100, changed.columns.get_loc("close")] += 1.0
    bars["frame"] = changed
    data = await _call(server, "build_regime_calendar")
    assert data["ok"] is False
    assert data["error"]["code"] == "reference_bars_changed"
    assert data["error"]["details"]["date"] == changed.index[100].isoformat()
    assert "new_revision" in data["error"]["fix"]
    before = _snapshot(store, "detector")
    data = await _call(
        server,
        "build_regime_calendar",
        {"new_revision": True, "revision_reason": "reference_bars_changed"},
    )
    assert data["ok"] is True
    for version in data["versions"].values():
        assert (version["version"], version["input_revision"]) == (2, 2)
        assert version["revision_reason"] == "reference_bars_changed"
    assert _snapshot(store, "detector", 1) == before


async def test_mid_year_extension_changes_no_stored_hash(server, store, bars):
    full = make_bars(720)
    bars["frame"] = full.iloc[:705]
    await _call(server, "build_regime_calendar")
    hashes = [(d, h) for d, _, h, _ in _snapshot(store, "detector")]
    bars["frame"] = full
    data = await _call(server, "build_regime_calendar")
    assert data["versions"]["detector"]["rows_added"] == 15
    assert [(d, h) for d, _, h, _ in _snapshot(store, "detector")][:705] == hashes


@pytest.mark.parametrize("kind", ["missing_from_catalog", "new_session_in_stored_range"])
async def test_historical_session_missing_or_inserted_is_refused(server, store, bars, kind):
    await _call(server, "build_regime_calendar")
    frame = bars["frame"]
    if kind == "missing_from_catalog":
        bars["frame"], day = frame.drop(frame.index[300]), frame.index[300]
    else:
        day = date(2000, 1, 8)  # a Saturday inside the stored range
        extra = frame.iloc[[3]].copy()
        extra.index = pd.Index([day], name="session_date")
        bars["frame"] = pd.concat([frame, extra]).sort_index()
    data = await _call(server, "build_regime_calendar")
    assert data["error"]["code"] == "reference_bars_changed"
    details = data["error"]["details"]
    assert (details["date"], details["kind"]) == (day.isoformat(), kind)


async def test_changed_definition_is_a_new_version(server, store, bars):
    await _call(server, "build_regime_calendar")
    before = _snapshot(store, "detector")
    overrides = {"detector": {"sma200": {"window": 150}}}
    data = await _call(server, "build_regime_calendar", {"definition_overrides": overrides})
    detector = data["versions"]["detector"]
    assert (detector["version"], detector["action"]) == (2, "created")
    assert detector["definition"]["sma200"] == {"window": 150}
    assert data["versions"]["ground_truth"]["action"] == "up_to_date"
    assert _snapshot(store, "detector", 1) == before


async def test_lower_ranging_threshold_is_ground_truth_version_two(server, store, bars):
    """SPY v1 was built at ER < 0.3; the default is now 0.2, so a plain build is v2."""
    v1_args = {"definition_overrides": {"ground_truth": {"ranging_threshold": 0.3}}}
    await _call(server, "build_regime_calendar", v1_args)
    v1_before, detector_before = _snapshot(store, "ground_truth"), _snapshot(store, "detector")
    data = await _call(server, "build_regime_calendar")
    truth = data["versions"]["ground_truth"]
    assert (truth["version"], truth["input_revision"], truth["action"]) == (2, 1, "created")
    assert truth["definition"]["ranging_threshold"] == 0.2
    assert data["versions"]["detector"]["action"] == "up_to_date"
    v1 = await _call(server, "get_regime_labels", {"label_set": "ground_truth", "version": 1})
    assert truth["frozen_stats"] == v1["calendar"]["frozen_stats"]
    again = await _call(server, "build_regime_calendar")
    assert {v["action"] for v in again["versions"].values()} == {"up_to_date"}
    redo_v1 = await _call(server, "build_regime_calendar", v1_args)
    assert redo_v1["versions"]["ground_truth"]["action"] == "up_to_date"
    assert _snapshot(store, "ground_truth", 1) == v1_before
    assert _snapshot(store, "detector") == detector_before
    v2 = _snapshot(store, "ground_truth", 2)
    assert [(d, {**lab, "ranging": None}, h) for d, lab, h, _ in v2] == [
        (d, {**lab, "ranging": None}, h) for d, lab, h, _ in v1_before
    ]
    assert sum(bool(r[1]["ranging"]) for r in v2) < sum(bool(r[1]["ranging"]) for r in v1_before)
    default = await _call(server, "get_regime_labels", {"label_set": "ground_truth", "limit": 1})
    assert default["calendar"]["version"] == 2


async def test_get_regime_labels_returns_dated_labels(server, store, bars):
    await _call(server, "build_regime_calendar")
    data = await _call(
        server, "get_regime_labels", {"start": "2001-03-01", "end": "2001-03-09", "limit": 3}
    )
    assert data["hindsight"] is False and "stamp" not in data
    assert [row["date"] for row in data["labels"]] == ["2001-03-01", "2001-03-02", "2001-03-05"]
    assert data["next_start"] == "2001-03-06"
    assert data["labels"][0]["sma200"] in ("up", "down")
    assert data["calendar"]["version"] == 1


async def test_ground_truth_output_is_stamped(server, store, bars):
    await _call(server, "build_regime_calendar")
    data = await _call(server, "get_regime_labels", {"label_set": "ground_truth", "limit": 5})
    assert data["hindsight"] is True
    assert data["stamp"] == "hindsight, not tradeable"
    assert set(data["labels"][0]) == {
        "date", "leg_minor", "leg_intermediate", "leg_major", "ranging", "volatility",
    }  # fmt: skip


async def test_read_as_of_an_earlier_build(server, store, bars):
    full = make_bars(760)
    bars["frame"] = full.iloc[:700]
    await _call(server, "build_regime_calendar")
    bars["frame"] = full
    await _call(server, "build_regime_calendar")
    args = {"label_set": "ground_truth", "as_of_build": 1, "start": "2002-08-01", "limit": 5000}
    then = await _call(server, "get_regime_labels", args)
    now = await _call(server, "get_regime_labels", {**args, "as_of_build": None})
    assert then["calendar"]["data_end"] == full.index[699].isoformat()
    assert now["calendar"]["data_end"] == full.index[-1].isoformat()
    assert len(then["labels"]) < len(now["labels"])


@pytest.mark.parametrize(
    ("tool", "args", "code"),
    [
        ("get_regime_labels", {}, "no_calendar"),
        ("get_regime_labels", {"label_set": "hindsight"}, "invalid_label_set"),
        ("build_regime_calendar", {"definition_overrides": {"x": {}}}, "invalid_definition"),
        (
            "build_regime_calendar",
            {"definition_overrides": {"detector": {"sma20": {}}}},
            "invalid_definition",
        ),  # fmt: skip
        ("build_regime_calendar", {"new_revision": True}, "invalid_revision"),
        ("build_regime_calendar", {"revision_reason": "median_recut"}, "invalid_revision"),
        (
            "build_regime_calendar",
            {"new_revision": True, "revision_reason": "median_recut"},
            "no_version_to_revise",
        ),  # fmt: skip
    ],
)
async def test_refusals_carry_a_fix(server, store, bars, tool, args, code):
    data = await _call(server, tool, args)
    assert data["ok"] is False
    assert data["error"]["code"] == code
    assert data["error"]["fix"]


async def test_versions_record_the_building_commit(server, store, bars):
    data = await _call(server, "build_regime_calendar")
    commit = data["versions"]["detector"]["git_commit"]
    assert commit and len(commit) == 40
    read = await _call(server, "get_regime_labels", {"limit": 1})
    assert read["calendar"]["git_commit"] == commit
    assert read["calendar"]["build_git_commit"] == commit


async def test_default_read_ignores_an_override_version(server, store, bars):
    await _call(server, "build_regime_calendar")
    overrides = {"detector": {"sma200": {"window": 150}}}
    await _call(server, "build_regime_calendar", {"definition_overrides": overrides})
    default = await _call(server, "get_regime_labels", {"limit": 1})
    pinned = await _call(server, "get_regime_labels", {"limit": 1, "version": 2})
    assert default["calendar"]["version"] == 1
    assert pinned["calendar"]["definition"]["sma200"] == {"window": 150}


@pytest.mark.parametrize(("args", "code"), [({"version": 0}, "no_calendar"),
                                            ({"as_of_build": 0}, "unknown_build")])  # fmt: skip
async def test_zero_is_not_unset(server, store, bars, args, code):
    await _call(server, "build_regime_calendar")
    data = await _call(server, "get_regime_labels", args)
    assert data["error"]["code"] == code


async def test_median_recut_revises_ground_truth_only(server, store, bars):
    await _call(server, "build_regime_calendar")
    data = await _call(
        server, "build_regime_calendar", {"new_revision": True, "revision_reason": "median_recut"}
    )
    truth, detector = data["versions"]["ground_truth"], data["versions"]["detector"]
    assert (truth["version"], truth["input_revision"], truth["action"]) == (2, 2, "created")
    assert (detector["version"], detector["action"]) == (1, "up_to_date")


async def test_too_short_a_history_is_refused_with_a_fix(server, store, bars):
    bars["frame"] = make_bars(15)
    data = await _call(server, "build_regime_calendar")
    assert data["error"]["code"] == "too_few_sessions"
    assert "15" in data["error"]["message"] and data["error"]["fix"]


def _scorecards(store) -> list[RegimeReport]:
    with store() as session:
        stmt = select(RegimeReport).where(RegimeReport.kind == "scorecard")
        return list(session.scalars(stmt.order_by(RegimeReport.id)))


async def test_default_detector_is_the_version_2_panel(server, store, bars):
    data = await _call(server, "build_regime_calendar")
    detector = data["versions"]["detector"]
    assert sorted(k for k in detector["definition"] if k in PANEL) == sorted(PANEL)
    rows = _snapshot(store, "detector")
    assert all(sorted(labels) == sorted(PANEL) for _, labels, _, _ in rows)
    assert all(v is None for _, labels, _, _ in rows[:272] for v in labels.values())
    assert all(v is not None for v in rows[272][1].values())


async def test_detector_version_1_stays_reproducible_beside_version_2(server, store, bars):
    """A stored sma200-only v1 keeps verifying and extending with one-key rows."""
    full = make_bars(760)
    bars["frame"] = full.iloc[:700]
    v1_args = {"definition_overrides": {"detector": DETECTOR_V1}}
    first = await _call(server, "build_regime_calendar", v1_args)
    assert first["versions"]["detector"]["definition"] == {
        "label_set": "detector", "sma200": {"window": 200}, "warmup_sessions": 272,
    }  # fmt: skip
    v1_before = _snapshot(store, "detector", 1)
    v2 = await _call(server, "build_regime_calendar")
    assert (v2["versions"]["detector"]["version"], v2["versions"]["detector"]["action"]) == (
        2, "created",
    )  # fmt: skip
    assert v2["versions"]["ground_truth"]["action"] == "up_to_date"
    # The v2 panel's sma200 is the v1 rule: the same labels on every day.
    assert [lab["sma200"] for _, lab, _, _ in _snapshot(store, "detector", 2)] == [
        lab["sma200"] for _, lab, _, _ in v1_before
    ]
    bars["frame"] = full
    again = await _call(server, "build_regime_calendar", v1_args)
    assert again["versions"]["detector"]["action"] == "appended"
    after = _snapshot(store, "detector", 1)
    assert after[:700] == v1_before
    assert all(list(lab) == ["sma200"] for _, lab, _, _ in after)


async def test_build_stores_a_scorecard_when_a_version_changes(server, store, bars):
    data = await _call(server, "build_regime_calendar")
    cards = _scorecards(store)
    assert len(cards) == 1
    card = cards[0]
    assert data["scorecard"]["report_id"] == str(card.report_id)
    ids = {v["label_set"]: v for v in (data["versions"]["ground_truth"],
                                       data["versions"]["detector"])}  # fmt: skip
    assert card.hindsight is True and card.label_set is None and card.run_ids == []
    assert len(card.calendar_version_ids) == 2
    assert all(entry["build_no"] == 1 for entry in card.calendar_version_ids)
    result = card.result
    assert result["kind"] == "scorecard" and result["hindsight"] is True
    assert result["stamp"] == "hindsight, not tradeable"
    assert result["lag_days"] == 1
    assert {c["label_set"]: c["version"] for c in result["calendar"]} == {
        ls: v["version"] for ls, v in ids.items()
    }
    assert sorted(result["trend"]) == sorted(PANEL[:4])
    for graded in result["trend"].values():
        assert sorted(graded["scales"]) == ["intermediate", "major", "minor"]
    assert set(result["volatility"]) == {"days", "agreement"}
    # The stored card is the core scorecard of the stored rows.
    truth, detector = _snapshot(store, "ground_truth"), _snapshot(store, "detector")
    expected = scorecard(
        [r[0] for r in truth], [r[1] for r in truth], [r[0] for r in detector],
        [r[1] for r in detector], lag=1,
    )  # fmt: skip
    assert result["trend"]["swing5"]["scales"]["minor"] == pytest.approx(
        expected["trend"]["swing5"]["scales"]["minor"]
    )
    assert result["volatility"] == pytest.approx(expected["volatility"])


async def test_no_new_scorecard_when_nothing_changed(server, store, bars):
    await _call(server, "build_regime_calendar")
    data = await _call(server, "build_regime_calendar")
    assert data["scorecard"] is None
    assert len(_scorecards(store)) == 1


async def test_extended_build_stores_a_scorecard_at_the_new_builds(server, store, bars):
    full = make_bars(760)
    bars["frame"] = full.iloc[:700]
    await _call(server, "build_regime_calendar")
    bars["frame"] = full
    await _call(server, "build_regime_calendar")
    cards = _scorecards(store)
    assert len(cards) == 2
    assert {e["build_no"] for e in cards[-1].calendar_version_ids} == {2}
    assert cards[-1].result["sessions"] > cards[0].result["sessions"]


async def test_version_1_detector_scorecard_grades_sma200_only(server, store, bars):
    await _call(
        server, "build_regime_calendar", {"definition_overrides": {"detector": DETECTOR_V1}}
    )
    result = _scorecards(store)[0].result
    assert list(result["trend"]) == ["sma200"] and result["volatility"] is None


async def test_get_regime_scorecard_reads_the_latest_card(server, store, bars):
    full = make_bars(760)
    bars["frame"] = full.iloc[:700]
    await _call(server, "build_regime_calendar")
    bars["frame"] = full
    await _call(server, "build_regime_calendar")
    data = await _call(server, "get_regime_scorecard")
    assert data["ok"] is True and data["hindsight"] is True
    assert data["report_id"] == str(_scorecards(store)[-1].report_id)
    assert {c["build_no"] for c in data["calendar"]} == {2}
    pinned = await _call(server, "get_regime_scorecard", {"detector_version": 1})
    assert pinned["report_id"] == data["report_id"]


async def test_get_regime_scorecard_refuses_a_pair_no_build_graded(server, store, bars):
    await _call(server, "build_regime_calendar")  # ground truth v1 x detector v1
    detector_150 = {"detector": {"sma200": {"window": 150}}}
    await _call(server, "build_regime_calendar", {"definition_overrides": detector_150})
    truth_03 = {"ground_truth": {"ranging_threshold": 0.3}}
    await _call(server, "build_regime_calendar", {"definition_overrides": truth_03})
    assert len(_scorecards(store)) == 3  # (1, 1), (1, 2), (2, 1)
    args = {"ground_truth_version": 2, "detector_version": 2}
    data = await _call(server, "get_regime_scorecard", args)
    assert data["ok"] is False and data["error"]["code"] == "no_scorecard"
    assert "build_regime_calendar" in data["error"]["fix"]


async def test_a_card_graded_at_an_older_scorecard_version_is_regraded(
    server, store, bars, monkeypatch
):
    """A card stored under older grading rules is never served; the next build of that
    version pair grades it again at the current rules, though no calendar version changed."""
    await _call(server, "build_regime_calendar")
    (old,) = _scorecards(store)
    assert old.params["scorecard_version"] == regime_calendar.SCORECARD_VERSION
    monkeypatch.setattr(regime_calendar, "SCORECARD_VERSION", old.params["scorecard_version"] + 1)
    refused = await _call(server, "get_regime_scorecard")
    assert refused["error"]["code"] == "no_scorecard"  # the older-rules card is not served
    data = await _call(server, "build_regime_calendar")
    assert {v["action"] for v in data["versions"].values()} == {"up_to_date"}
    assert data["scorecard"] is not None
    served = await _call(server, "get_regime_scorecard")
    assert served["report_id"] == data["scorecard"]["report_id"] != str(old.report_id)
    assert served["scorecard_version"] == old.params["scorecard_version"] + 1
    assert (await _call(server, "build_regime_calendar"))["scorecard"] is None


async def test_a_card_graded_before_a_version_advanced_is_flagged_stale(server, store, bars):
    full = make_bars(760)
    bars["frame"] = full.iloc[:700]
    await _call(server, "build_regime_calendar")
    fresh = await _call(server, "get_regime_scorecard")
    assert fresh["stale"] is False and "stale_note" not in fresh
    # A build with a detector override advances the default ground truth only, so the
    # default pair's newest card was graded at ground-truth build 1.
    bars["frame"] = full
    await _call(
        server, "build_regime_calendar", {"definition_overrides": {"detector": DETECTOR_V1}}
    )
    stale = await _call(server, "get_regime_scorecard")
    assert stale["report_id"] == fresh["report_id"] and stale["stale"] is True
    assert "build_regime_calendar" in stale["stale_note"]
    await _call(server, "build_regime_calendar")
    assert (await _call(server, "get_regime_scorecard"))["stale"] is False


async def test_a_stale_card_is_regraded_by_the_next_build_of_its_pair(server, store, bars):
    """Override builds can advance both default versions; the next default build changes
    no version but must still grade the current builds, as the stale note promises."""
    full = make_bars(760)
    bars["frame"] = full.iloc[:700]
    await _call(server, "build_regime_calendar")
    bars["frame"] = full
    v1 = {"definition_overrides": {"detector": DETECTOR_V1}}  # advances default ground truth
    await _call(server, "build_regime_calendar", v1)
    truth_03 = {"definition_overrides": {"ground_truth": {"ranging_threshold": 0.3}}}
    await _call(server, "build_regime_calendar", truth_03)  # advances default detector
    assert (await _call(server, "get_regime_scorecard"))["stale"] is True
    data = await _call(server, "build_regime_calendar")
    assert {v["action"] for v in data["versions"].values()} == {"up_to_date"}
    assert data["scorecard"] is not None
    assert (await _call(server, "get_regime_scorecard"))["stale"] is False
    assert (await _call(server, "build_regime_calendar"))["scorecard"] is None
