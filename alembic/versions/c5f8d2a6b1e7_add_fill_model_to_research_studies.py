"""add fill_model to research studies and candidates

Revision ID: c5f8d2a6b1e7
Revises: e4a1b7c3d9f2
Create Date: 2026-12-25 00:00:00

One fill model per research study (openspec change ``add-research-fill-model``), inherited by
every run made for it and recorded on each frozen candidate: ``default`` or ``gap_aware``.
Every existing study and candidate ran on ``default``, which the server default gives them, so
no row is rewritten: adding a column with a constant default is a catalog-only change in
PostgreSQL 11 and later.

Each column carries its CHECK in the same statement, so ``IF NOT EXISTS`` skips both on a schema
built from the ORM models, ``DROP COLUMN`` removes both, and either direction can be re-run and
still renders under ``alembic ... --sql``.

Downgrading forgets which studies and candidates were ``gap_aware`` (upgrading again makes them
``default``). Such a candidate's stored hash then no longer matches its record, so its
out-of-sample and cost-stress runs are refused as ``candidate_drift``.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5f8d2a6b1e7"
down_revision: Union[str, Sequence[str], None] = "e4a1b7c3d9f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (table, constraint name): the names and the check match src/db/models/research.py.
_COLUMNS = (
    ("research_studies", "chk_study_fill_model"),
    ("research_candidates", "chk_candidate_fill_model"),
)


def upgrade() -> None:
    """Upgrade schema."""
    for table, constraint in _COLUMNS:
        op.execute(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS fill_model VARCHAR(20) "
            f"DEFAULT 'default' NOT NULL CONSTRAINT {constraint} "
            "CHECK (fill_model IN ('default', 'gap_aware'))"
        )


def downgrade() -> None:
    """Downgrade schema: drops only the columns; studies and candidates are untouched."""
    for table, _ in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS fill_model")
