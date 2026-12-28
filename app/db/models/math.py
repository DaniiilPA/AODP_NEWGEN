"""ORM models for math engine recipes (Stage 7.1) and pricing/craft-run tables (Stage 7.2)."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class CraftingRecipe(Base):
    """Official Albion crafting recipe streamed from ``ao-bin-dumps/items.xml``."""

    __tablename__ = "crafting_recipes"
    __table_args__ = (
        CheckConstraint("tier BETWEEN 1 AND 8", name="ck_crafting_recipes_tier"),
        CheckConstraint("enchant BETWEEN 0 AND 4", name="ck_crafting_recipes_enchant"),
        CheckConstraint("amount_crafted > 0", name="ck_crafting_recipes_amount"),
        CheckConstraint("crafting_focus >= 0", name="ck_crafting_recipes_focus"),
        CheckConstraint("item_value >= 0", name="ck_crafting_recipes_item_value"),
        Index("ix_crafting_recipes_cat_tier", "category", "tier", "enchant"),
    )

    item_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    tier: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    enchant: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    amount_crafted: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    crafting_focus: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    item_value: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    ingredients_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class PriceOverride(Base):
    """Manual team price override for any component or item (``location_id=""`` = global)."""

    __tablename__ = "price_overrides"
    __table_args__ = (CheckConstraint("unit_price > 0", name="ck_price_overrides_unit_price"),)

    item_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    location_id: Mapped[str] = mapped_column(String(64), primary_key=True, server_default="")
    unit_price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class CraftRunItem(Base):
    """Shared live craft-run ('Ходка') item planned by the two-player team."""

    __tablename__ = "craft_run_items"
    __table_args__ = (
        CheckConstraint("tier BETWEEN 4 AND 8", name="ck_craft_run_items_tier"),
        CheckConstraint("enchant BETWEEN 0 AND 4", name="ck_craft_run_items_enchant"),
        CheckConstraint("quantity > 0", name="ck_craft_run_items_quantity"),
        CheckConstraint("quality_bucket IN ('q1_q2', 'q3_q4')", name="ck_craft_run_items_quality_bucket"),
        CheckConstraint("expected_unit_cost >= 0", name="ck_craft_run_items_unit_cost"),
        CheckConstraint("expected_unit_sell >= 0", name="ck_craft_run_items_unit_sell"),
        Index("ix_craft_run_items_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    item_id: Mapped[str] = mapped_column(String(128), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    tier: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    enchant: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    faction: Mapped[str] = mapped_column(String(32), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    quality_bucket: Mapped[str] = mapped_column(String(16), nullable=False, server_default="q1_q2")
    craft_method: Mapped[str] = mapped_column(String(32), nullable=False, server_default="craft_from_base")
    components_json: Mapped[dict[str, int]] = mapped_column(JSONB, nullable=False)
    expected_unit_cost: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expected_unit_sell: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expected_total_profit: Mapped[int] = mapped_column(BigInteger, nullable=False)
    is_bought: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    is_crafted: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AodpPriceSnapshot(Base):
    """Isolated cache of AODP REST fallback quotes (NEVER mixed into ``market_orders``)."""

    __tablename__ = "aodp_price_snapshots"
    __table_args__ = (
        CheckConstraint("quality BETWEEN 1 AND 5", name="ck_aodp_snapshots_quality"),
        CheckConstraint("sell_price_min IS NULL OR sell_price_min >= 0", name="ck_aodp_snapshots_sell"),
        CheckConstraint("buy_price_max IS NULL OR buy_price_max >= 0", name="ck_aodp_snapshots_buy"),
        Index("ix_aodp_snapshots_fetched_at", "fetched_at"),
    )

    item_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    location_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    quality: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default="1")
    sell_price_min: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sell_price_min_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    buy_price_max: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    buy_price_max_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
