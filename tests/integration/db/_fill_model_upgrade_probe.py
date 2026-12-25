"""Out-of-process probe: upgrade a populated database through the ``fill_model`` revision.

Run as a subprocess by ``test_fill_model_migration.py``, never imported (see
``_migration_probe.py`` for why connections live in a fresh process). It builds a scratch schema
at the previous head, inserts a study and a candidate, upgrades, writes through the ORM, checks
the constraint, checks that a downgrade losing a model is refused, downgrades and upgrades
again, then upgrades over columns that already exist.
Prints one ``JSON:{...}`` line.

Environment: MIGTEST_SCHEMA, MIGTEST_BASE_URL (admin URL), DATABASE_URL (with search_path).
"""

import json
import os
import sys
from datetime import date
from uuid import uuid4

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from alembic import command

PREVIOUS_HEAD = "e4a1b7c3d9f2"
THIS_REVISION = "c5f8d2a6b1e7"  # pinned, so a later migration does not move these steps
TABLES = ("research_studies", "research_candidates")

_STUDY = (
    "INSERT INTO research_studies (study_id, slug, title, hypothesis, strategy_type, symbols, "
    "timeframe, catalog, starting_balance, param_space, is_start, is_end, oos_start, oos_end, "
    "pass_criteria, trial_budget, current_version, status, contaminated, tags) VALUES "
    "(gen_random_uuid(), 'old', 't', 'h', 'sma_crossover', '[\"AAPL\"]', '1-DAY', 'c', 100000, "
    "'{}', '2018-01-01', '2019-12-31', '2020-01-01', '2020-12-31', '[]', 5, 1, 'frozen', false, "
    "'[]') RETURNING id"
)
_CANDIDATE = (
    "INSERT INTO research_candidates (candidate_id, study_pk, version, source_run_id, "
    "strategy_type, symbol, timeframe, catalog, params, starting_balance, fill_seed, "
    "candidate_hash) VALUES (gen_random_uuid(), :study, 1, gen_random_uuid(), 'sma_crossover', "
    "'AAPL', '1-DAY', 'c', '{}', 100000, 42, 'hash')"
)


def _exec(url: str, statement: str) -> None:
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text(statement))
    finally:
        engine.dispose()


def _describe(engine) -> dict:
    found = {}
    with engine.connect() as conn:
        for table in TABLES:
            column = conn.execute(
                text(
                    "SELECT data_type, character_maximum_length, is_nullable, column_default "
                    "FROM information_schema.columns WHERE table_schema = current_schema() "
                    "AND table_name = :t AND column_name = 'fill_model'"
                ),
                {"t": table},
            ).first()
            checks = conn.execute(
                text(
                    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = to_regclass(:t) AND conname LIKE '%fill_model'"
                ),
                {"t": table},
            ).all()
            what = "fill_model" if column else "NULL"
            order = "ORDER BY id"
            rows = conn.execute(text(f"SELECT {what} FROM {table} {order}")).scalars().all()
            found[table] = {
                "column": None if column is None else list(column),
                "checks": [list(row) for row in checks],
                "rows": list(rows),
            }
    return found


def _write_through_the_orm(engine) -> None:
    from src.db.models.research import ResearchCandidate, ResearchStudy

    common = dict(strategy_type="sma_crossover", timeframe="1-DAY", catalog="c")
    with Session(engine) as session:
        study = ResearchStudy(
            slug="new",
            title="t",
            hypothesis="h",
            symbols=["AAPL"],
            starting_balance=100_000,
            param_space={},
            is_start=date(2018, 1, 1),
            is_end=date(2019, 12, 31),
            oos_start=date(2020, 1, 1),
            oos_end=date(2020, 12, 31),
            pass_criteria=[],
            trial_budget=5,
            fill_model="gap_aware",
            **common,
        )
        session.add(study)
        session.flush()
        session.add(
            ResearchCandidate(
                study_pk=study.id,
                version=1,
                source_run_id=uuid4(),
                symbol="AAPL",
                params={},
                starting_balance=100_000,
                fill_seed=42,
                candidate_hash="h",
                fill_model="gap_aware",
                **common,
            )
        )
        session.commit()


def _refused(engine) -> list[str]:
    """The tables that refuse an unknown model."""
    refused = []
    for table in TABLES:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"UPDATE {table} SET fill_model = 'next_open'"))
        except IntegrityError:
            refused.append(table)
    return refused


def _downgrade_refused(config: Config, engine) -> list[str]:
    """The tables whose one ``gap_aware`` row, alone, makes the downgrade fail."""
    refused = []
    for table in TABLES:
        other = next(t for t in TABLES if t != table)
        with engine.begin() as conn:
            conn.execute(text(f"UPDATE {other} SET fill_model = 'default'"))
        try:
            command.downgrade(config, PREVIOUS_HEAD)
        except DBAPIError as e:
            if f"{table} has rows whose fill_model is not default" in str(e):
                refused.append(table)
        with engine.begin() as conn:
            conn.execute(text(f"UPDATE {other} SET fill_model = 'gap_aware' WHERE id = 2"))
    return refused


def _guard_sees_past_another_schema(schema: str, engine) -> bool:
    """The guard finds the tables where the ``DROP COLUMN`` would: anywhere on the search path."""
    front = f"{schema}_front"
    guard = ScriptDirectory("alembic").get_revision(THIS_REVISION).module.REFUSE_IF_USED
    with engine.connect() as conn, conn.begin() as transaction:
        conn.execute(text(f"CREATE SCHEMA {front}"))
        conn.execute(text(f"SET LOCAL search_path = {front}, {schema}"))
        try:
            conn.execute(text(guard))
        except DBAPIError as e:
            return "fill_model is not default" in str(e)
        finally:
            transaction.rollback()  # drops the extra schema too
    return False


def main() -> int:
    schema, base_url = os.environ["MIGTEST_SCHEMA"], os.environ["MIGTEST_BASE_URL"]
    config = Config("alembic.ini")
    _exec(base_url, f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    _exec(base_url, f"CREATE SCHEMA {schema}")
    out: dict = {}
    try:
        command.upgrade(config, PREVIOUS_HEAD)
        engine = create_engine(os.environ["DATABASE_URL"])
        try:
            with engine.begin() as conn:
                study = conn.execute(text(_STUDY)).scalar_one()
                conn.execute(text(_CANDIDATE), {"study": study})
            out["before"] = _describe(engine)
            command.upgrade(config, THIS_REVISION)
            out["upgraded"] = _describe(engine)
            _write_through_the_orm(engine)
            out["written"] = _describe(engine)
            out["refused"] = _refused(engine)
            out["downgrade_refused"] = _downgrade_refused(config, engine)
            out["guarded_behind_another_schema"] = _guard_sees_past_another_schema(schema, engine)
            out["kept"] = _describe(engine)
            for table in TABLES:
                with engine.begin() as conn:
                    conn.execute(text(f"UPDATE {table} SET fill_model = 'default'"))
            command.downgrade(config, PREVIOUS_HEAD)
            out["downgraded"] = _describe(engine)
            command.upgrade(config, THIS_REVISION)
            out["again"] = _describe(engine)
            # A schema that already has the columns (built from the models) must still upgrade.
            command.stamp(config, PREVIOUS_HEAD)
            command.upgrade(config, THIS_REVISION)
            out["over_existing"] = _describe(engine)
        finally:
            engine.dispose()
        print("JSON:" + json.dumps(out))
        return 0
    finally:
        _exec(base_url, f"DROP SCHEMA IF EXISTS {schema} CASCADE")


if __name__ == "__main__":
    sys.exit(main())
