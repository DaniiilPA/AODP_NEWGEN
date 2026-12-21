"""add_timescale_to_market_histories

Revision ID: a7e2b91c4d30
Revises: 45c677a7e843
Create Date: 2026-12-21 23:45:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7e2b91c4d30"
down_revision: str | Sequence[str] | None = "45c677a7e843"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "market_histories",
        sa.Column("timescale", sa.SmallInteger(), server_default="0", nullable=False),
    )
    op.create_check_constraint("ck_market_histories_timescale", "market_histories", "timescale >= 0")
    op.drop_constraint("market_histories_pkey", "market_histories", type_="primary")
    op.create_primary_key(
        "market_histories_pkey",
        "market_histories",
        ["item_id", "location_id", "quality", "timescale", "bucket_timestamp"],
    )


def downgrade() -> None:
    op.drop_constraint("market_histories_pkey", "market_histories", type_="primary")
    op.drop_constraint("ck_market_histories_timescale", "market_histories", type_="check")
    op.drop_column("market_histories", "timescale")
    op.create_primary_key(
        "market_histories_pkey",
        "market_histories",
        ["item_id", "location_id", "quality", "bucket_timestamp"],
    )
