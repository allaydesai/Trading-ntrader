"""``trades.trade_metadata``: the migration upgrades a populated database cleanly.

The work happens in ``_trade_metadata_upgrade_probe.py``, a subprocess, for the reasons given in
``test_migration_schema.py``. The scratch schema is dropped afterwards; nothing touches ``public``.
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
_PROBE = Path(__file__).parent / "_trade_metadata_upgrade_probe.py"


def _scratch_url(base: str, schema: str) -> str:
    joiner = "&" if "?" in base else "?"
    return f"{base}{joiner}options=-csearch_path={schema}"


@pytest.fixture(scope="module")
def probed(request) -> dict:
    base = get_settings().database_url
    if not base:
        pytest.skip("DATABASE_URL is not configured")
    worker = getattr(request.config, "workerinput", {}).get("workerid", "master")
    schema = f"migmeta_{worker}".replace("-", "_")
    completed = subprocess.run(
        [sys.executable, str(_PROBE)],
        cwd=_REPO_ROOT,
        env={
            **os.environ,
            "MIGTEST_SCHEMA": schema,
            "MIGTEST_BASE_URL": base,
            "DATABASE_URL": _scratch_url(base, schema),
        },
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        pytest.fail(
            f"upgrade probe failed (exit {completed.returncode})\n"
            f"--- stdout ---\n{completed.stdout}\n--- stderr ---\n{completed.stderr}"
        )
    line = next((ln for ln in completed.stdout.splitlines() if ln.startswith("JSON:")), None)
    if line is None:
        pytest.fail(f"upgrade probe produced no JSON line\nstdout:\n{completed.stdout}")
    return json.loads(line[len("JSON:") :])


def test_the_column_does_not_exist_before_the_upgrade(probed):
    assert probed["before"]["column"] is None
    assert [row[0] for row in probed["before"]["rows"]] == ["old-1", "old-2"]


def test_upgrade_adds_a_nullable_jsonb_column_without_a_default(probed):
    assert probed["upgraded"]["column"] == ["jsonb", "YES", None]


def test_existing_rows_read_back_as_sql_null_not_json_null(probed):
    # (trade_id, trade_metadata IS NULL, jsonb_typeof): SQL NULL has no JSON type either.
    assert probed["upgraded"]["rows"] == [["old-1", True, None], ["old-2", True, None]]


def test_new_rows_store_null_empty_object_and_object(probed):
    rows = {row[0]: row[1:] for row in probed["after_inserts"]["rows"]}
    assert rows["new-none"] == [True, None]  # a Python None is SQL NULL, not JSON null
    assert rows["new-empty"] == [False, "object"]
    assert rows["new-obj"] == [False, "object"]
    assert rows["new-paper"] == [True, None]  # insert_trade_if_absent on the migrated schema
    assert rows["old-1"] == [True, None]


def test_downgrade_drops_only_the_column(probed):
    assert probed["downgraded"]["column"] is None
    assert len(probed["downgraded"]["rows"]) == 6  # every trade survives, no data lost


def test_upgrade_over_an_existing_column_succeeds_and_keeps_it(probed):
    assert probed["over_existing"]["column"] == ["jsonb", "YES", None]
    assert len(probed["over_existing"]["rows"]) == 6


def _offline_sql(revisions: str) -> str:
    """The SQL ``alembic upgrade|downgrade <range> --sql`` renders, with no database connection."""
    direction = "downgrade" if revisions.startswith("e4a1b7c3d9f2:") else "upgrade"
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", direction, revisions, "--sql"],
        cwd=_REPO_ROOT,
        env={**os.environ, "DATABASE_URL": "postgresql://offline:offline@127.0.0.1:1/offline"},
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def test_offline_upgrade_sql_can_still_be_generated():
    sql = _offline_sql("5b2e8d1c7a94:e4a1b7c3d9f2")
    assert "ALTER TABLE trades ADD COLUMN IF NOT EXISTS trade_metadata JSONB" in sql


def test_offline_downgrade_sql_can_still_be_generated():
    sql = _offline_sql("e4a1b7c3d9f2:5b2e8d1c7a94")
    assert "ALTER TABLE trades DROP COLUMN IF EXISTS trade_metadata" in sql
