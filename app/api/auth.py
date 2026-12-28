"""Authentication endpoints (``/api/v1/auth/*``) using HttpOnly cookies + double-submit CSRF."""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import (
    ACCESS_COOKIE_NAME,
    CSRF_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    get_auth_service,
    get_current_user,
    verify_csrf,
)
from app.core.config import IpNetwork, settings
from app.db.models.auth import User
from app.db.session import get_db_session
from app.schemas.auth import LoginRequest, UserResponse
from app.services.auth_service import AuthService, IssuedSession

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _is_secure_cookie(request: Request) -> bool:
    runtime_env = getattr(request.app.state, "env", settings.ENV)
    return bool(runtime_env == "prod")


def _parse_normalized_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse an IP literal and unwrap IPv4-mapped IPv6 addresses (``::ffff:x.x.x.x``)."""
    addr = ipaddress.ip_address(host)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_trusted_proxy(host: str, trusted_networks: Sequence[IpNetwork]) -> bool:
    """Return ``True`` only when ``host`` matches an explicit IP/CIDR in ``TRUSTED_PROXY_IPS``."""
    try:
        addr = _parse_normalized_ip(host)
    except ValueError:
        return False
    return any(addr in net for net in trusted_networks)


def _client_ip(request: Request) -> str:
    raw_peer = request.client.host if (request.client is not None and request.client.host) else ""
    if raw_peer:
        try:
            peer = str(_parse_normalized_ip(raw_peer))
        except ValueError:
            peer = raw_peer
    else:
        peer = ""
    trusted_networks = settings.resolved_trusted_proxy_networks()
    if peer and _is_trusted_proxy(peer, trusted_networks):
        candidates: list[str] = []
        for header_val in request.headers.getlist("x-forwarded-for"):
            for part in header_val.split(","):
                cleaned = part.strip()
                if cleaned:
                    candidates.append(cleaned)
        # Walk right-to-left skipping explicitly trusted proxy hops and validate every hop as an IP.
        for candidate in reversed(candidates):
            try:
                parsed = _parse_normalized_ip(candidate)
            except ValueError:
                return peer
            if not any(parsed in net for net in trusted_networks):
                return str(parsed)
    return peer or "unknown"


def _set_auth_cookies(response: Response, issued: IssuedSession, *, secure: bool) -> None:
    access_max_age = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    refresh_max_age = settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400

    response.set_cookie(
        key=ACCESS_COOKIE_NAME,
        value=issued.access_token,
        max_age=access_max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=issued.refresh_token,
        max_age=refresh_max_age,
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/api/v1/auth",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=issued.csrf_token,
        max_age=refresh_max_age,
        httponly=False,
        secure=secure,
        samesite="lax",
        path="/",
    )


def _clear_auth_cookies(response: Response, *, secure: bool) -> None:
    response.delete_cookie(key=ACCESS_COOKIE_NAME, path="/", secure=secure, httponly=True, samesite="lax")
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME, path="/api/v1/auth", secure=secure, httponly=True, samesite="strict"
    )
    response.delete_cookie(key=CSRF_COOKIE_NAME, path="/", secure=secure, httponly=False, samesite="lax")


@router.post("/login", response_model=UserResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
    service: AuthService = Depends(get_auth_service),
) -> UserResponse:
    """Authenticate username/password and set HttpOnly access/refresh + CSRF cookies."""
    issued = await service.login(
        username=payload.username,
        password=payload.password,
        client_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    _set_auth_cookies(response, issued, secure=_is_secure_cookie(request))
    return UserResponse.model_validate(issued.user)


@router.post("/refresh", response_model=UserResponse)
async def refresh(
    request: Request,
    response: Response,
    _csrf: None = Depends(verify_csrf),
    session: AsyncSession = Depends(get_db_session),
    service: AuthService = Depends(get_auth_service),
) -> UserResponse | JSONResponse:
    """Rotate refresh token cookie, revoking the whole family if reuse is detected."""
    raw_refresh = request.cookies.get(REFRESH_COOKIE_NAME)
    outcome = await service.refresh(
        raw_refresh,
        user_agent=request.headers.get("user-agent"),
    )
    if outcome.requires_commit:
        await session.commit()

    secure = _is_secure_cookie(request)
    if outcome.session is None:
        err_resp = JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"code": "UNAUTHORIZED", "message": outcome.error_message or "Refresh failed."},
            headers={"Cache-Control": "no-store"},
        )
        _clear_auth_cookies(err_resp, secure=secure)
        return err_resp

    response.headers["Cache-Control"] = "no-store"
    _set_auth_cookies(response, outcome.session, secure=secure)
    return UserResponse.model_validate(outcome.session.user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    _csrf: None = Depends(verify_csrf),
    session: AsyncSession = Depends(get_db_session),
    service: AuthService = Depends(get_auth_service),
) -> Response:
    """Revoke current session family and clear all auth cookies."""
    raw_refresh = request.cookies.get(REFRESH_COOKIE_NAME)
    await service.logout(raw_refresh)
    await session.commit()
    resp = Response(status_code=status.HTTP_204_NO_CONTENT, headers={"Cache-Control": "no-store"})
    _clear_auth_cookies(resp, secure=_is_secure_cookie(request))
    return resp


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all(
    request: Request,
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(verify_csrf),
    session: AsyncSession = Depends(get_db_session),
    service: AuthService = Depends(get_auth_service),
) -> Response:
    """Revoke all active sessions for the current user across all browsers/devices."""
    await service.logout_all(current_user.id)
    await session.commit()
    resp = Response(status_code=status.HTTP_204_NO_CONTENT, headers={"Cache-Control": "no-store"})
    _clear_auth_cookies(resp, secure=_is_secure_cookie(request))
    return resp


@router.get("/me", response_model=UserResponse)
async def me(response: Response, current_user: User = Depends(get_current_user)) -> UserResponse:
    """Return profile of the currently authenticated user."""
    response.headers["Cache-Control"] = "no-store"
    return UserResponse.model_validate(current_user)
