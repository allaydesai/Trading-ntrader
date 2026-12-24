"""add trade_metadata to trades

Revision ID: e4a1b7c3d9f2
Revises: 5b2e8d1c7a94
Create Date: 2026-12-24 00:00:00

Per-trade strategy metadata (openspec change ``add-trade-metadata``): one nullable JSONB
column. Existing rows, and every live or paper trade, read back as SQL NULL; there is no
backfill and no index. Adding a nullable column with no default is a catalog-only change in
PostgreSQL, so it does not rewrite the table and is safe on a large ``trades`` table.

The upgrade skips the column when it is already there (a database whose schema was built from
the ORM models with ``create_all``), and the downgrade drops it only when it exists, so either
direction can be re-run. The migration must be applied before this revision is deployed
anywhere trades are written: both ``insert_trade_if_absent`` implementations enumerate the
model's columns.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4a1b7c3d9f2"
down_revision: Union[str, Sequence[str], None] = "5b2e8d1c7a94"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("trades")
    return any(column["name"] == "trade_metadata" for column in columns)


def upgrade() -> None:
    """Upgrade schema."""
    if not _has_column():
        op.add_column(
            "trades",
            sa.Column("trade_metadata", postgresql.JSONB(none_as_null=True), nullable=True),
        )


def downgrade() -> None:
    """Downgrade schema: drops only the column; the trades themselves are untouched."""
    if _has_column():
        op.drop_column("trades", "trade_metadata")
