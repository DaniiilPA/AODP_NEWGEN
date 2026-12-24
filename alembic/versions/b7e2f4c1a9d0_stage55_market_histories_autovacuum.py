"""stage55_market_histories_autovacuum

Revision ID: b7e2f4c1a9d0
Revises: 1e765739a654
Create Date: 2026-12-24 03:15:00.000000
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7e2f4c1a9d0"
down_revision: str | Sequence[str] | None = "1e765739a654"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE market_histories SET (autovacuum_vacuum_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE market_histories RESET (autovacuum_vacuum_scale_factor, autovacuum_analyze_scale_factor)")
