"""``fill_model`` on research studies and candidates: a populated database upgrades cleanly.

The work happens in ``_fill_model_upgrade_probe.py``, a subprocess, for the reasons given in
``test_migration_schema.py``. The scratch schema is dropped afterwards; nothing touches
``public``.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.config import get_settings

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PROBE = Path(__file__).parent / "_fill_model_upgrade_probe.py"
_STUDIES, _CANDIDATES = "research_studies", "research_candidates"
_COLUMN = ["character varying", 20, "NO", "'default'::character varying"]


@pytest.fixture(scope="module")
def probed(request) -> dict:
    base = get_settings().database_url
    if not base:
        pytest.skip("DATABASE_URL is not configured")
    worker = getattr(request.config, "workerinput", {}).get("workerid", "master")
    schema = f"migfill_{worker}".replace("-", "_")
    joiner = "&" if "?" in base else "?"
    completed = subprocess.run(
        [sys.executable, str(_PROBE)],
        cwd=_REPO_ROOT,
        env={
            **os.environ,
            "MIGTEST_SCHEMA": schema,
            "MIGTEST_BASE_URL": base,
            "DATABASE_URL": f"{base}{joiner}options=-csearch_path={schema}",
        },
        capture_output=True,
        text=True,
    )
    line = next((ln for ln in completed.stdout.splitlines() if ln.startswith("JSON:")), None)
    if completed.returncode != 0 or line is None:
        pytest.fail(
            f"upgrade probe failed (exit {completed.returncode})\n"
            f"--- stdout ---\n{completed.stdout}\n--- stderr ---\n{completed.stderr}"
        )
    return json.loads(line[len("JSON:") :])


def test_existing_rows_become_default(probed):
    for table in (_STUDIES, _CANDIDATES):
        assert probed["before"][table]["column"] is None
        assert probed["upgraded"][table]["column"] == _COLUMN
        assert probed["upgraded"][table]["rows"] == ["default"]


def test_new_rows_keep_what_the_orm_wrote(probed):
    for table in (_STUDIES, _CANDIDATES):
        assert probed["written"][table]["rows"] == ["default", "gap_aware"]


def test_both_tables_refuse_an_unknown_model(probed):
    assert probed["refused"] == [_STUDIES, _CANDIDATES]
    names = {t: [name for name, _ in probed["upgraded"][t]["checks"]] for t in probed["upgraded"]}
    assert names == {
        _STUDIES: ["chk_study_fill_model"],
        _CANDIDATES: ["chk_candidate_fill_model"],
    }


def test_a_downgrade_that_would_lose_a_model_is_refused(probed):
    assert probed["downgrade_refused"] == [_STUDIES, _CANDIDATES]
    for table in (_STUDIES, _CANDIDATES):
        assert probed["kept"][table]["column"] == _COLUMN
        assert probed["kept"][table]["rows"] == ["default", "gap_aware"]


def test_the_downgrade_guard_reads_the_tables_the_drop_would_change(probed):
    assert probed["guarded_behind_another_schema"] is True


def test_the_downgrade_locks_both_tables_before_it_checks_them():
    """Otherwise a study opened between the check and the drop would lose its model."""
    sql = _offline_sql("downgrade", "c5f8d2a6b1e7:e4a1b7c3d9f2")
    lock = sql.index(f"LOCK TABLE {_STUDIES}, {_CANDIDATES} IN ACCESS EXCLUSIVE MODE")
    assert sql.index("BEGIN;") < lock < sql.index("RAISE EXCEPTION") < sql.index("DROP COLUMN")


def test_downgrade_drops_the_columns_and_keeps_the_rows(probed):
    for table in (_STUDIES, _CANDIDATES):
        after = probed["downgraded"][table]
        assert after["column"] is None and after["checks"] == []
        assert len(after["rows"]) == 2


def test_it_can_be_applied_again_and_over_existing_columns(probed):
    for step in ("again", "over_existing"):
        for table in (_STUDIES, _CANDIDATES):
            assert probed[step][table]["column"] == _COLUMN
            assert probed[step][table]["checks"] == probed["upgraded"][table]["checks"]


@pytest.mark.parametrize(
    ("direction", "revisions", "expected"),
    [
        ("upgrade", "e4a1b7c3d9f2:c5f8d2a6b1e7", "ADD COLUMN IF NOT EXISTS fill_model"),
        ("downgrade", "c5f8d2a6b1e7:e4a1b7c3d9f2", "DROP COLUMN IF EXISTS fill_model"),
    ],
)
def test_offline_sql_can_be_generated(direction, revisions, expected):
    sql = _offline_sql(direction, revisions)
    for table in (_STUDIES, _CANDIDATES):
        assert f"ALTER TABLE {table} {expected}" in sql


def _offline_sql(direction: str, revisions: str) -> str:
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", direction, revisions, "--sql"],
        cwd=_REPO_ROOT,
        env={**os.environ, "DATABASE_URL": "postgresql://offline:offline@127.0.0.1:1/offline"},
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout
