"""Verify the retired monitored route and schema are absent from the live API."""

import ast
from pathlib import Path

from app.schemas import monitoring as monitoring_schemas

ROOT = Path(__file__).resolve().parents[2]
ENDPOINTS = ROOT / "app" / "api" / "v1" / "endpoints"


def _tree(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def _routes(path):
    """(метод, путь) из декораторов `@router.<verb>("...")`."""
    routes = set()
    for node in ast.walk(_tree(path)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
                continue
            method = decorator.func.attr
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            if decorator.args and isinstance(decorator.args[0], ast.Constant):
                routes.add((method, decorator.args[0].value))
    return routes


class TestMonitoringHasNoMonitoredRoute:
    def test_no_collect_monitored_route(self):
        routes = _routes(ENDPOINTS / "monitoring.py")
        assert ("post", "/collect/monitored") not in routes
        assert not any("monitored" in path for _method, path in routes), sorted(routes)

    def test_schema_is_gone(self):
        assert not hasattr(monitoring_schemas, "CollectMonitoredRequest")

    def test_source_collection_endpoints_remain(self):
        """Штатный сбор с источника не удаляется вместе с monitored-маршрутом."""
        routes = _routes(ENDPOINTS / "monitoring.py")
        assert ("post", "/collect/source") in routes

    def test_endpoint_module_does_not_mention_monitored(self):
        source = (ENDPOINTS / "monitoring.py").read_text(encoding="utf-8")
        assert "monitored" not in source
