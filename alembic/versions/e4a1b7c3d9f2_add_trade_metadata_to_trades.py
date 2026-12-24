"""add trade_metadata to trades

Revision ID: e4a1b7c3d9f2
Revises: 5b2e8d1c7a94
Create Date: 2026-12-24 00:00:00

Per-trade strategy metadata (openspec change ``add-trade-metadata``): one nullable JSONB
column. Existing rows, and every live or paper trade, read back as SQL NULL; there is no
backfill and no index. Adding a nullable column with no default is a catalog-only change in
PostgreSQL, so it does not rewrite the table and is safe on a large ``trades`` table.

The upgrade skips the column when it is already there (a database whose schema was built from
the ORM models with ``create_all``) and the downgrade drops it only when it exists, so either
direction can be re-run; both are plain conditional DDL, so ``alembic ... --sql`` still works.

The migration must be applied before this revision is deployed anywhere trades are written:
both ``insert_trade_if_absent`` implementations enumerate the model's columns.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4a1b7c3d9f2"
down_revision: Union[str, Sequence[str], None] = "5b2e8d1c7a94"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # IF NOT EXISTS: skips a column that is already there (a schema built from the models) and,
    # being plain DDL, still renders under ``alembic upgrade --sql`` (offline mode).
    op.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS trade_metadata JSONB")


def downgrade() -> None:
    """Downgrade schema: drops only the column; the trades themselves are untouched."""
    op.execute("ALTER TABLE trades DROP COLUMN IF EXISTS trade_metadata")
