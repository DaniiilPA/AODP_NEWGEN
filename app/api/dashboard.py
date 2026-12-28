"""Lightweight server-rendered HTML router for ``/login`` and ``/dashboard/*``.

Uses Jinja2 with ``autoescape=True`` and strict CSP headers (zero inline scripts).
All data mutations and calculations are loaded by ``/static/dashboard.js`` via
the pure JSON API ``/api/v1/math/*`` and ``/api/v1/auth/*``.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader

from app.api.dependencies import get_optional_current_user
from app.db.models.auth import User

WEB_ROOT = Path(__file__).resolve().parents[1] / "web"
TEMPLATES_DIR = WEB_ROOT / "templates"
STATIC_DIR = WEB_ROOT / "static"

_jinja_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=True,
)
templates = Jinja2Templates(env=_jinja_env)

router = APIRouter(include_in_schema=False)

_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; base-uri 'self'; frame-ancestors 'none'"
    ),
}


_ALLOWED_NEXT_PATHS: frozenset[str] = frozenset(
    {
        "/dashboard",
        "/dashboard/capes",
        "/dashboard/cooking",
        "/dashboard/enchant",
        "/dashboard/overrides",
    }
)


def _safe_next_path(raw_next: str | None) -> str:
    if not raw_next:
        return "/dashboard/capes"
    cleaned = raw_next.strip()
    if cleaned in _ALLOWED_NEXT_PATHS:
        return cleaned
    return "/dashboard/capes"


def _render(request: Request, template_name: str, context: dict[str, object]) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=context,
        headers=_SECURITY_HEADERS,
    )


def _redirect_login(target_path: str) -> RedirectResponse:
    return RedirectResponse(
        url=f"/login?next={quote(target_path, safe='/')}",
        status_code=status.HTTP_303_SEE_OTHER,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/")
async def root_redirect() -> RedirectResponse:
    """Redirect bare domain root ``/`` to Primary #1 Black Market Capes view."""
    return RedirectResponse(url="/dashboard/capes", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    next_path: str | None = Query(default=None, alias="next"),
    current_user: User | None = Depends(get_optional_current_user),
) -> Response:
    """Render team login page (or redirect straight to dashboard if already signed in)."""
    safe_next = _safe_next_path(next_path)
    if current_user is not None:
        return RedirectResponse(
            url=safe_next,
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Cache-Control": "no-store"},
        )
    return _render(request, "login.html", {"next_path": safe_next})


@router.get("/dashboard")
async def dashboard_root() -> RedirectResponse:
    """Redirect ``/dashboard`` root to Primary #1 Black Market Capes view."""
    return RedirectResponse(url="/dashboard/capes", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/dashboard/capes", response_class=HTMLResponse)
async def dashboard_capes(
    request: Request,
    current_user: User | None = Depends(get_optional_current_user),
) -> Response:
    """Render Primary #1 Black Market Capes + Live Craft Run dashboard."""
    if current_user is None:
        return _redirect_login("/dashboard/capes")
    return _render(
        request,
        "capes.html",
        {"user": current_user, "active_tab": "capes", "page_title": "Плащи BM и Ходка"},
    )


@router.get("/dashboard/cooking", response_class=HTMLResponse)
async def dashboard_cooking(
    request: Request,
    current_user: User | None = Depends(get_optional_current_user),
) -> Response:
    """Render Primary #2 Fish Sauces & Cooking dashboard."""
    if current_user is None:
        return _redirect_login("/dashboard/cooking")
    return _render(
        request,
        "cooking.html",
        {"user": current_user, "active_tab": "cooking", "page_title": "Еда и Соусы"},
    )


@router.get("/dashboard/enchant", response_class=HTMLResponse)
async def dashboard_enchant(
    request: Request,
    current_user: User | None = Depends(get_optional_current_user),
) -> Response:
    """Render Secondary Enchanting calculator dashboard."""
    if current_user is None:
        return _redirect_login("/dashboard/enchant")
    return _render(
        request,
        "enchant.html",
        {"user": current_user, "active_tab": "enchant", "page_title": "Зачарование"},
    )


@router.get("/dashboard/overrides", response_class=HTMLResponse)
async def dashboard_overrides(
    request: Request,
    current_user: User | None = Depends(get_optional_current_user),
) -> Response:
    """Render team manual price overrides management page."""
    if current_user is None:
        return _redirect_login("/dashboard/overrides")
    return _render(
        request,
        "overrides.html",
        {"user": current_user, "active_tab": "overrides", "page_title": "Ручные цены"},
    )
