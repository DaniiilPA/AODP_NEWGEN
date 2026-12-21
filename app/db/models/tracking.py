"""User tracked order ORM model for outbid detection."""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, SmallInteger, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TrackedOrder(Base):
    """Own order monitored by ``order-watcher`` for any competitor undercut."""

    __tablename__ = "tracked_orders"
    __table_args__ = (
        CheckConstraint("quality BETWEEN 1 AND 5", name="ck_tracked_orders_quality"),
        CheckConstraint("auction_type IN ('request', 'offer')", name="ck_tracked_orders_auction_type"),
        CheckConstraint("my_price > 0", name="ck_tracked_orders_my_price"),
        CheckConstraint("my_amount IS NULL OR my_amount > 0", name="ck_tracked_orders_my_amount"),
        CheckConstraint("origin IN ('manual', 'auto_sync')", name="ck_tracked_orders_origin"),
        CheckConstraint("status IN ('active', 'outbid', 'paused', 'done')", name="ck_tracked_orders_status"),
        Index("ix_tracked_orders_lookup", "item_id", "location_id", "auction_type", "status"),
        Index(
            "uq_tracked_orders_my_order_id",
            "my_order_id",
            unique=True,
            postgresql_where=text("my_order_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    item_id: Mapped[str] = mapped_column(String(128), nullable=False)
    location_id: Mapped[str] = mapped_column(String(64), nullable=False)
    quality: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    auction_type: Mapped[str] = mapped_column(String(16), nullable=False)
    my_price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    my_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    my_order_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    origin: Mapped[str] = mapped_column(String(16), nullable=False, server_default="manual")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    last_notified_price: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    muted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
