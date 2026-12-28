from collections.abc import Iterable
from pathlib import Path
from typing import Any

from fastapi.routing import APIRoute

from app.api.dependencies import get_current_user, verify_csrf
from app.main import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]


def _collect_dependency_callables(dependant: Any) -> set[Any]:
    found: set[Any] = set()
    stack: list[Any] = list(getattr(dependant, "dependencies", ()))
    while stack:
        dep = stack.pop()
        call = getattr(dep, "call", None)
        if call is not None:
            found.add(call)
        sub: Iterable[Any] = getattr(dep, "dependencies", ())
        stack.extend(sub)
    return found


def test_openapi_exposes_expected_stage3_routes() -> None:
    app = create_app()
    schema = app.openapi()
    paths = schema["paths"]

    assert "/health" in paths
    assert "/health/ready" in paths
    assert "/api/v1/market/orderbook" in paths
    assert "/api/v1/market/history" in paths
    assert "/api/v1/market/stats" in paths
    assert "/{secret_prefix}/marketorders.ingest" in paths
    assert "/{secret_prefix}/markethistories.ingest" in paths
    assert "/{secret_prefix}/goldprices.ingest" in paths
    assert "/{secret_prefix}/myorders.ingest" in paths

    history_params = {p["name"] for p in paths["/api/v1/market/history"]["get"]["parameters"]}
    assert {"item_id", "location_id", "quality", "timescale", "since", "limit"}.issubset(history_params)

    orderbook_params = {p["name"] for p in paths["/api/v1/market/orderbook"]["get"]["parameters"]}
    assert {"item_id", "location_id", "quality", "limit"}.issubset(orderbook_params)


def test_prod_env_disables_swagger_and_openapi() -> None:
    app = create_app(env="prod")
    assert app.docs_url is None
    assert app.redoc_url is None
    assert app.openapi_url is None


def _iter_api_routes(app: Any) -> list[Any]:
    found: list[Any] = []
    for route in app.routes:
        if isinstance(route, APIRoute):
            found.append(route)
        elif hasattr(route, "effective_route_contexts"):
            found.extend(route.effective_route_contexts())
    return found


def test_auth_and_math_routes_enforce_auth_and_csrf_dependencies() -> None:
    app = create_app()
    mutating_methods = {"POST", "PUT", "PATCH", "DELETE"}
    checked_math = 0
    checked_mutating = 0

    for route in _iter_api_routes(app):
        deps = _collect_dependency_callables(route.dependant)
        if route.path.startswith("/api/v1/math/"):
            checked_math += 1
            assert get_current_user in deps, f"Missing get_current_user on {route.methods} {route.path}"
            if route.methods & mutating_methods:
                checked_mutating += 1
                assert verify_csrf in deps, f"Missing verify_csrf on {route.methods} {route.path}"
        elif route.path.startswith("/api/v1/auth/") and route.path != "/api/v1/auth/login":
            if route.methods & mutating_methods:
                checked_mutating += 1
                assert verify_csrf in deps, f"Missing verify_csrf on {route.methods} {route.path}"

    assert checked_math >= 8
    assert checked_mutating >= 7


def test_dashboard_js_static_xss_and_caddyfile_body_size_isolation() -> None:
    js = (REPO_ROOT / "app" / "web" / "static" / "dashboard.js").read_text(encoding="utf-8")
    for sink in (".innerHTML", ".outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in js, f"Forbidden unsafe JS sink '{sink}' found in dashboard.js"

    caddy = (REPO_ROOT / "Caddyfile").read_text(encoding="utf-8")
    assert "@ingest {" in caddy
    assert "@auth {" in caddy
    assert "@web {" in caddy
    assert "max_size 5MiB" in caddy
    assert "max_size 16KiB" in caddy
    assert "max_size 256KiB" in caddy
