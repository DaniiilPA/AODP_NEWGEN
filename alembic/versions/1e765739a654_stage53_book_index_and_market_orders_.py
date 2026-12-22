"""stage53_book_index_and_market_orders_tuning

Revision ID: 1e765739a654
Revises: cd8b2df43a22
Create Date: 2026-12-22 03:29:11.138387
"""

from collections.abc import Sequence

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '1e765739a654'
down_revision: str | Sequence[str] | None = 'cd8b2df43a22'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("ix_market_orders_book", table_name="market_orders")
    op.create_index(
        "ix_market_orders_book",
        "market_orders",
        ["item_id", "location_id", "auction_type", "unit_price", "quality"],
    )
    op.execute(
        "ALTER TABLE market_orders SET ("
        "fillfactor = 80, "
        "autovacuum_vacuum_scale_factor = 0.05, "
        "autovacuum_analyze_scale_factor = 0.02"
        ")"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE market_orders RESET ("
        "fillfactor, "
        "autovacuum_vacuum_scale_factor, "
        "autovacuum_analyze_scale_factor"
        ")"
    )
    op.drop_index("ix_market_orders_book", table_name="market_orders")
    op.create_index(
        "ix_market_orders_book",
        "market_orders",
        ["item_id", "location_id", "auction_type", "quality", "unit_price"],
    )
