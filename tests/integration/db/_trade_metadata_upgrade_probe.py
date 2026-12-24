"""Out-of-process probe: upgrade a populated database through the ``trade_metadata`` revision.

Run as a subprocess by ``test_trade_metadata_migration.py``, never imported (see
``_migration_probe.py`` for why connections live in a fresh process). It builds a scratch
schema at the previous head, inserts a backtest run and trades, upgrades, checks the old rows,
inserts rows through the ORM and the idempotent paper-trade insert, downgrades, and finally
upgrades over a column that already exists. Prints one ``JSON:{...}`` line.

Environment: MIGTEST_SCHEMA, MIGTEST_BASE_URL (admin URL), DATABASE_URL (with search_path).
"""

import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from alembic import command

PREVIOUS_HEAD = "5b2e8d1c7a94"
THIS_REVISION = "e4a1b7c3d9f2"  # pinned, so a later migration does not move these steps

_RUN = (
    "INSERT INTO backtest_runs (run_id, strategy_name, strategy_type, instrument_symbol, "
    "start_date, end_date, initial_capital, data_source, execution_status, "
    "execution_duration_seconds, config_snapshot) VALUES (gen_random_uuid(), 'S', 'sma_crossover',"
    " 'AAPL', now(), now() + interval '1 day', 100000, 'catalog', 'success', 1, '{}'::jsonb)"
    " RETURNING id"
)
_OLD_TRADE = (
    "INSERT INTO trades (backtest_run_id, instrument_id, trade_id, venue_order_id, order_side, "
    "quantity, entry_price, entry_timestamp) VALUES (:run, 'AAPL', :tid, :oid, 'BUY', 1, 10, now())"
)


def _exec(url: str, statement: str) -> None:
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text(statement))
    finally:
        engine.dispose()


def _describe(engine) -> dict:
    with engine.connect() as conn:
        column = conn.execute(
            text(
                "SELECT udt_name, is_nullable, column_default FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'trades' "
                "AND column_name = 'trade_metadata'"
            )
        ).first()
        rows = conn.execute(
            text(
                "SELECT trade_id, trade_metadata IS NULL AS is_sql_null, "
                "jsonb_typeof(trade_metadata) AS json_type FROM trades ORDER BY trade_id"
            )
            if column
            else text("SELECT trade_id FROM trades ORDER BY trade_id")
        ).all()
    return {
        "column": None if column is None else list(column),
        "rows": [list(row) for row in rows],
    }


def _insert_new_rows(engine, run_id: int) -> None:
    from src.db.models.trade import Trade
    from src.db.repositories.trading_session_repository_sync import SyncTradingSessionRepository

    now = datetime(2024, 1, 2, tzinfo=timezone.utc)

    def trade(trade_id: str, metadata) -> Trade:
        return Trade(
            backtest_run_id=run_id,
            instrument_id="AAPL",
            trade_id=trade_id,
            venue_order_id=trade_id,
            order_side="BUY",
            quantity=Decimal("1"),
            entry_price=Decimal("10"),
            entry_timestamp=now,
            trade_metadata=metadata,
        )

    with Session(engine) as session:
        session.add_all(
            [trade("new-none", None), trade("new-empty", {}), trade("new-obj", {"a": 1})]
        )
        # The idempotent paper insert enumerates the model's columns: it must run unchanged.
        SyncTradingSessionRepository(session).insert_trade_if_absent(trade("new-paper", None))
        session.commit()


def main() -> int:
    schema, base_url = os.environ["MIGTEST_SCHEMA"], os.environ["MIGTEST_BASE_URL"]
    scoped_url = os.environ["DATABASE_URL"]
    config = Config("alembic.ini")
    _exec(base_url, f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    _exec(base_url, f"CREATE SCHEMA {schema}")
    try:
        command.upgrade(config, PREVIOUS_HEAD)
        engine = create_engine(scoped_url)
        try:
            with engine.begin() as conn:
                run_id = conn.execute(text(_RUN)).scalar_one()
                for tid in ("old-1", "old-2"):
                    conn.execute(text(_OLD_TRADE), {"run": run_id, "tid": tid, "oid": tid})
            before = _describe(engine)

            command.upgrade(config, THIS_REVISION)
            upgraded = _describe(engine)
            _insert_new_rows(engine, run_id)
            after_inserts = _describe(engine)

            command.downgrade(config, PREVIOUS_HEAD)
            downgraded = _describe(engine)

            # A schema that already has the column (built from the models) must still upgrade.
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE trades ADD COLUMN trade_metadata JSONB"))
            command.upgrade(config, THIS_REVISION)
            over_existing = _describe(engine)
            command.downgrade(config, PREVIOUS_HEAD)
        finally:
            engine.dispose()
        print(
            "JSON:"
            + json.dumps(
                {
                    "before": before,
                    "upgraded": upgraded,
                    "after_inserts": after_inserts,
                    "downgraded": downgraded,
                    "over_existing": over_existing,
                }
            )
        )
        return 0
    finally:
        _exec(base_url, f"DROP SCHEMA IF EXISTS {schema} CASCADE")


if __name__ == "__main__":
    sys.exit(main())
