"""Catalog ORM models populated from ``ao-bin-dumps``."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, SmallInteger, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Item(Base):
    """Canonical Albion Online item metadata from ``items.json``."""

    __tablename__ = "items"

    unique_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    # Numeric Index from items.json; resolves HTTP markethistories.ingest AlbionId -> unique_name.
    albion_index: Mapped[int | None] = mapped_column(Integer, unique=True, index=True, nullable=True)
    name_en: Mapped[str | None] = mapped_column(Text, nullable=True)
    name_ru: Mapped[str | None] = mapped_column(Text, nullable=True)
    tier: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    enchant: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class Location(Base):
    """World/market location directory from ``world.txt``.

    ``location_id`` is strictly a string preserving leading zeros (e.g., ``"0007"``)
    and supporting longer IDs such as ``"CrystalRealm-CrystalLeague-NonLethal"``.
    ``name`` is intentionally non-unique because ``world.txt`` contains duplicate names.
    """

    __tablename__ = "locations"

    location_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    is_black_market: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
