"""ORM models for team tracked orders, repeat outbids, alerts, ignores, and heartbeats."""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TrackedOrder(Base):
    """Shared team order monitored by ``order-watcher`` for any competitor undercut."""

    __tablename__ = "tracked_orders"
    __table_args__ = (
        CheckConstraint("quality BETWEEN 1 AND 5", name="ck_tracked_orders_quality"),
        CheckConstraint("auction_type IN ('request', 'offer')", name="ck_tracked_orders_auction_type"),
        CheckConstraint("my_price > 0", name="ck_tracked_orders_my_price"),
        CheckConstraint("my_amount IS NULL OR my_amount > 0", name="ck_tracked_orders_my_amount"),
        CheckConstraint("origin IN ('manual', 'auto_sync')", name="ck_tracked_orders_origin"),
        CheckConstraint(
            "status IN ('active', 'outbid', 'ignored', 'paused', 'done')",
            name="ck_tracked_orders_status",
        ),
        CheckConstraint("outbid_count >= 0", name="ck_tracked_orders_outbid_count"),
        Index("ix_tracked_orders_lookup", "item_id", "location_id", "auction_type", "status"),
        Index(
            "ix_tracked_orders_sync_scope",
            "origin",
            "character_name",
            "location_id",
            "auction_type",
            "status",
        ),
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
    character_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    origin: Mapped[str] = mapped_column(String(16), nullable=False, server_default="manual")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    outbid_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_notified_price: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    alert_dismissed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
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


class TrackedOrderCompetitor(Base):
    """Unique competing orders observed since a tracked order's last reprice."""

    __tablename__ = "tracked_order_competitors"

    tracked_order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tracked_orders.id", ondelete="CASCADE"),
        primary_key=True,
    )
    competitor_order_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    unit_price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class TrackedOrderAlert(Base):
    """Active Telegram alert card message ID per tracked order and chat."""

    __tablename__ = "tracked_order_alerts"

    tracked_order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tracked_orders.id", ondelete="CASCADE"),
        primary_key=True,
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class IgnoredItem(Base):
    """Team-wide item blacklist (``location_id == ''`` ignores across all cities)."""

    __tablename__ = "ignored_items"

    item_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    location_id: Mapped[str] = mapped_column(String(64), primary_key=True, server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class ClientHeartbeat(Base):
    """Last HTTP ingest activity per configured ``INGEST_SECRETS`` client label."""

    __tablename__ = "client_heartbeats"

    client_label: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_endpoint: Mapped[str] = mapped_column(String(64), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    total_requests: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="1")


class TgChatSettings(Base):
    """Per-chat Telegram notification preferences (personal ``/pause`` & ``/resume``)."""

    __tablename__ = "tg_chat_settings"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
