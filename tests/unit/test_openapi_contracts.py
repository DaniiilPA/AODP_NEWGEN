from app.main import create_app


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
