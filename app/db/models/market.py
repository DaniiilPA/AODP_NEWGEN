"""Market data ORM models: live orderbook, histories, and gold prices."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, SmallInteger, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class MarketOrder(Base):
    """Latest observed market order snapshot.

    ``item_id`` intentionally has NO foreign key constraint to ``items`` so newly
    added patch items never crash live market ingestion.
    """

    __tablename__ = "market_orders"
    __table_args__ = (
        CheckConstraint("quality BETWEEN 1 AND 5", name="ck_market_orders_quality"),
        CheckConstraint("auction_type IN ('request', 'offer')", name="ck_market_orders_auction_type"),
        CheckConstraint("unit_price > 0", name="ck_market_orders_unit_price"),
        CheckConstraint("amount > 0", name="ck_market_orders_amount"),
        CheckConstraint("source IN ('aodp_nats', 'my_client')", name="ck_market_orders_source"),
        Index("ix_market_orders_book", "item_id", "location_id", "auction_type", "unit_price", "quality"),
        Index("ix_market_orders_updated_at", "updated_at"),
        Index("ix_market_orders_expires_at", "expires_at"),
    )

    order_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    item_id: Mapped[str] = mapped_column(String(128), nullable=False)
    location_id: Mapped[str] = mapped_column(String(64), nullable=False)
    quality: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    auction_type: Mapped[str] = mapped_column(String(16), nullable=False)
    unit_price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class MarketHistory(Base):
    """Aggregated market trade history bucket."""

    __tablename__ = "market_histories"
    __table_args__ = (
        CheckConstraint("quality BETWEEN 1 AND 5", name="ck_market_histories_quality"),
        CheckConstraint("timescale >= 0", name="ck_market_histories_timescale"),
        CheckConstraint("item_count >= 0", name="ck_market_histories_item_count"),
        CheckConstraint("avg_price >= 0", name="ck_market_histories_avg_price"),
        CheckConstraint("source IN ('aodp_nats', 'my_client')", name="ck_market_histories_source"),
        Index("ix_market_histories_ttl", "timescale", "bucket_timestamp"),
    )

    item_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    location_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    quality: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    timescale: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default="0")
    bucket_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False)
    avg_price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class GoldPrice(Base):
    """Observed gold-to-silver exchange rate."""

    __tablename__ = "gold_prices"
    __table_args__ = (CheckConstraint("price > 0", name="ck_gold_prices_price"),)

    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    price: Mapped[int] = mapped_column(Integer, nullable=False)
