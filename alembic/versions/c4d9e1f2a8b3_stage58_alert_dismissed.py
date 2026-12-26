"""stage58_alert_dismissed

Revision ID: c4d9e1f2a8b3
Revises: b7e2f4c1a9d0
Create Date: 2026-12-26 17:50:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4d9e1f2a8b3"
down_revision: str | Sequence[str] | None = "b7e2f4c1a9d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tracked_orders",
        sa.Column("alert_dismissed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("tracked_orders", "alert_dismissed")
