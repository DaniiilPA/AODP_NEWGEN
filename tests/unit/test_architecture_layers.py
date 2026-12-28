import ast
from pathlib import Path

from app.core.exceptions import (
    AppException,
    ConflictError,
    NotFoundError,
    UnauthorizedIngestError,
    ValidationError,
)

APP_ROOT = Path(__file__).resolve().parents[2] / "app"


def _iter_python_files(subdir: str) -> list[Path]:
    target = APP_ROOT / subdir
    if not target.exists():
        return []
    return sorted(target.rglob("*.py"))


def _collect_imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.add(node.module)
                for alias in node.names:
                    modules.add(f"{node.module}.{alias.name}")
    return modules


def _has_prefix(modules: set[str], forbidden: tuple[str, ...]) -> list[str]:
    hits: list[str] = []
    for mod in sorted(modules):
        for prefix in forbidden:
            if mod == prefix or mod.startswith(f"{prefix}."):
                hits.append(mod)
                break
    return hits


def test_core_layer_has_no_framework_or_upper_layer_imports() -> None:
    forbidden = (
        "fastapi",
        "starlette",
        "sqlalchemy",
        "aiogram",
        "nats",
        "httpx",
        "jinja2",
        "app.api",
        "app.services",
        "app.repositories",
        "app.db",
        "app.workers",
        "app.infra",
    )
    for py_file in _iter_python_files("core"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.relative_to(APP_ROOT)} leaks forbidden imports: {hits}"
        if py_file.name != "security.py":
            jwt_hits = _has_prefix(_collect_imported_modules(py_file), ("jwt",))
            assert not jwt_hits, f"{py_file.relative_to(APP_ROOT)} must not import jwt outside app/core/security.py"


def test_schemas_layer_has_no_db_or_transport_imports() -> None:
    forbidden = (
        "fastapi",
        "starlette",
        "sqlalchemy",
        "aiogram",
        "nats",
        "jinja2",
        "jwt",
        "app.api",
        "app.services",
        "app.repositories",
        "app.db",
        "app.workers",
        "app.infra",
    )
    for py_file in _iter_python_files("schemas"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.relative_to(APP_ROOT)} leaks forbidden imports: {hits}"


def test_repositories_layer_has_no_upper_layer_imports() -> None:
    forbidden = (
        "fastapi",
        "starlette",
        "aiogram",
        "nats",
        "jinja2",
        "jwt",
        "app.api",
        "app.services",
        "app.workers",
        "app.infra",
    )
    for py_file in _iter_python_files("repositories"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.relative_to(APP_ROOT)} leaks forbidden imports: {hits}"


def test_services_layer_has_no_transport_or_worker_imports() -> None:
    forbidden = (
        "fastapi",
        "starlette",
        "aiogram",
        "jinja2",
        "app.api",
        "app.workers",
    )
    for py_file in _iter_python_files("services"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.relative_to(APP_ROOT)} leaks forbidden imports: {hits}"


def test_api_and_workers_do_not_execute_direct_sql_queries() -> None:
    forbidden = (
        "sqlalchemy.select",
        "sqlalchemy.insert",
        "sqlalchemy.update",
        "sqlalchemy.delete",
        "sqlalchemy.text",
        "sqlalchemy.desc",
        "sqlalchemy.func",
    )
    for subdir in ("api", "workers"):
        for py_file in _iter_python_files(subdir):
            hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
            assert not hits, f"{py_file.relative_to(APP_ROOT)} executes direct SQL: {hits}"
    for py_file in _iter_python_files("workers"):
        web_hits = _has_prefix(_collect_imported_modules(py_file), ("jinja2", "jwt"))
        assert not web_hits, f"{py_file.relative_to(APP_ROOT)} must not import jinja2/jwt: {web_hits}"


def test_aiogram_only_imported_in_tg_notifier() -> None:
    tg_dir = APP_ROOT / "workers" / "tg"
    for py_file in _iter_python_files("workers"):
        if py_file.name == "tg_notifier.py" or tg_dir in py_file.parents:
            continue
        hits = _has_prefix(_collect_imported_modules(py_file), ("aiogram",))
        assert not hits, (
            f"{py_file.relative_to(APP_ROOT)} must not import aiogram outside app/workers/tg/ and tg_notifier.py"
        )


def test_no_module_level_logging_basic_config_in_app() -> None:
    """Ensure logging.basicConfig() is never called at import time (only inside __main__ or lifespan)."""
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for stmt in tree.body:
            if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
                continue
            func = stmt.value.func
            is_attr = isinstance(func, ast.Attribute) and func.attr == "basicConfig"
            is_name = isinstance(func, ast.Name) and func.id == "basicConfig"
            if is_attr or is_name:
                raise AssertionError(f"Top-level logging.basicConfig() found in {py_file.relative_to(APP_ROOT)}")


def test_schemas_have_no_mutable_list_or_dict_defaults() -> None:
    """Ensure Pydantic models use Field(default_factory=...) instead of mutable defaults."""
    mutable_nodes = (ast.List, ast.Dict, ast.Set)
    for py_file in _iter_python_files("schemas"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if not isinstance(stmt, ast.AnnAssign) or stmt.value is None:
                    continue
                if isinstance(stmt.value, mutable_nodes):
                    raise AssertionError(f"Mutable default in {py_file.name}:{stmt.lineno} ({node.name})")
                if isinstance(stmt.value, ast.Call):
                    func = stmt.value.func
                    is_field = (isinstance(func, ast.Name) and func.id == "Field") or (
                        isinstance(func, ast.Attribute) and func.attr == "Field"
                    )
                    if is_field:
                        if stmt.value.args and isinstance(stmt.value.args[0], mutable_nodes):
                            raise AssertionError(
                                f"Mutable Field(...) default in {py_file.name}:{stmt.lineno} ({node.name})"
                            )
                        for kw in stmt.value.keywords:
                            if kw.arg == "default" and isinstance(kw.value, mutable_nodes):
                                raise AssertionError(
                                    f"Mutable Field(default=...) in {py_file.name}:{stmt.lineno} ({node.name})"
                                )


def test_no_jinja2_autoescape_disabled() -> None:
    """Ensure Jinja2 autoescape is never explicitly disabled anywhere in ``app/``."""
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg == "autoescape" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                    raise AssertionError(
                        f"Jinja2 autoescape=False found in {py_file.relative_to(APP_ROOT)}:{node.lineno}"
                    )


def test_exceptions_inherit_from_app_exception() -> None:
    assert issubclass(ValidationError, AppException)
    assert issubclass(UnauthorizedIngestError, AppException)
    assert issubclass(NotFoundError, AppException)
    assert issubclass(ConflictError, AppException)

    exc = UnauthorizedIngestError("Invalid ingest secret")
    assert exc.status_code == 403
    assert exc.code == "UNAUTHORIZED_INGEST"
    assert exc.message == "Invalid ingest secret"
