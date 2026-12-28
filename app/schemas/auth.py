"""Strict Pydantic v2 DTOs for Stage 7.3 Web UI Auth (``/api/v1/auth/*``)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

UserRole = Literal["admin", "member"]
UsernameStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=64)]


class LoginRequest(BaseModel):
    """Credentials payload for ``POST /api/v1/auth/login``."""

    username: UsernameStr
    password: str = Field(..., min_length=1, max_length=128)


class UserResponse(BaseModel):
    """Public profile of an authenticated team user (never includes password hashes)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str
    display_name: str
    role: UserRole
    is_active: bool
    created_at: datetime
