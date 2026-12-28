"""ORM models for math engine recipes (Stage 7.1) and pricing/craft-run tables (Stage 7.2+)."""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, SmallInteger, String, func
from sqlalchemy.dialects.postgresql import JSONB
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
