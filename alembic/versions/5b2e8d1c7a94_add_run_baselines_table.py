"""add run baselines table

Revision ID: 5b2e8d1c7a94
Revises: c81e5a4d9f27
Create Date: 2026-12-13 00:00:00

Random-entry baseline (openspec change ``add-random-entry-baseline``, design D11):
``run_baselines``, one row per part (``full``, or ``in_sample`` / ``out_of_sample``) of a
run's baseline, deleted with its run. Old runs simply have no rows; there is no backfill.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5b2e8d1c7a94"
down_revision: Union[str, Sequence[str], None] = "c81e5a4d9f27"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "run_baselines",
        sa.Column("id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column(
            "backtest_run_id",
            sa.BigInteger(),
            sa.ForeignKey("backtest_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("part", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("iterations", sa.Integer(), nullable=False),
        sa.Column("seed", sa.BigInteger(), nullable=False),
        sa.Column("holdout_start", sa.Date(), nullable=True),
        sa.Column("result", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("backtest_run_id", "part", name="uq_run_baselines_run_part"),
        sa.CheckConstraint(
            "part IN ('full', 'in_sample', 'out_of_sample')", name="ck_run_baselines_part"
        ),
        sa.CheckConstraint(
            "status IN ('ok', 'no_trades', 'not_supported', 'error')",
            name="ck_run_baselines_status",
        ),
        sa.CheckConstraint("iterations >= 1", name="ck_run_baselines_iterations"),
    )


def downgrade() -> None:
    """Downgrade schema: the baselines go with the table (they can be recomputed by a rerun)."""
    op.drop_table("run_baselines")
