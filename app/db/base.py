"""SQLAlchemy 2.0 declarative base for all ORM models."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base declarative class shared by all Albion Market Platform ORM models."""
