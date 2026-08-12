"""Architecture boundary tests — approved dependency direction (stdlib only).

MUST NOT import any pacebase package. Uses ast to scan source files.
Red phase: src/pacebase/ directories do not exist yet.

Rules:
  - domain/   and ports/   → no FastMCP, httpx, aiosqlite, sqlite3, SQLAlchemy,
                              pacebase.adapters
  - analytics/             → no pacebase.adapters, pacebase.application, FastMCP,
                              httpx, aiosqlite, sqlite3
"""

import ast
import pathlib

SRC = pathlib.Path(__file__).resolve().parent.parent.parent / "src" / "pacebase"

FORBIDDEN_DOMAIN_PORTS = {
    "fastmcp",
    "httpx",
    "aiosqlite",
    "sqlite3",
    "sqlalchemy",
    "pacebase.adapters",
}

FORBIDDEN_ANALYTICS = {
    "pacebase.adapters",
    "pacebase.application",
    "fastmcp",
    "httpx",
    "aiosqlite",
    "sqlite3",
    "sqlalchemy",
}


def _python_files(directory: pathlib.Path) -> list[pathlib.Path]:
    """Recursively collect .py files under directory, excluding __pycache__."""
    if not directory.is_dir():
        return []
    files: list[pathlib.Path] = []
    for item in sorted(directory.rglob("*.py")):
        if "__pycache__" not in item.parts:
            files.append(item)
    return files


def _imported_modules(file_path: pathlib.Path) -> set[str]:
    """Return all top-level import names from a Python source file."""
    tree = ast.parse(file_path.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        # import X, import X.Y → X
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        # from X import Y → X
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            parts = node.module.split(".")
            names.add(parts[0])
            # Also collect the full module for dotted checks
            names.add(node.module)
    return names


# ---------------------------------------------------------------------------
# Directory existence — red phase: these fail because src/pacebase/ is absent
# ---------------------------------------------------------------------------


def test_src_pacebase_domain_directory_exists() -> None:
    """src/pacebase/domain/ must be a directory."""
    domain = SRC / "domain"
    assert domain.is_dir(), f"{domain} does not exist or is not a directory"


def test_src_pacebase_ports_directory_exists() -> None:
    """src/pacebase/ports/ must be a directory."""
    ports = SRC / "ports"
    assert ports.is_dir(), f"{ports} does not exist or is not a directory"


def test_src_pacebase_analytics_directory_exists() -> None:
    """src/pacebase/analytics/ must be a directory."""
    analytics = SRC / "analytics"
    assert analytics.is_dir(), f"{analytics} does not exist or is not a directory"


# ---------------------------------------------------------------------------
# Forbidden import checks
# ---------------------------------------------------------------------------


def test_domain_imports_no_forbidden_modules() -> None:
    """domain/ Python files must not import FastMCP, httpx, sqlite, adapters."""
    domain = SRC / "domain"
    for py_file in _python_files(domain):
        for name in _imported_modules(py_file):
            assert name not in FORBIDDEN_DOMAIN_PORTS, (
                f"{py_file.name} imports forbidden module '{name}'"
            )


def test_ports_imports_no_forbidden_modules() -> None:
    """ports/ Python files must not import FastMCP, httpx, sqlite, adapters."""
    ports = SRC / "ports"
    for py_file in _python_files(ports):
        for name in _imported_modules(py_file):
            assert name not in FORBIDDEN_DOMAIN_PORTS, (
                f"{py_file.name} imports forbidden module '{name}'"
            )


def test_analytics_imports_no_forbidden_modules() -> None:
    """analytics/ must not import adapters, application, FastMCP, httpx, sqlite."""
    analytics = SRC / "analytics"
    for py_file in _python_files(analytics):
        for name in _imported_modules(py_file):
            assert name not in FORBIDDEN_ANALYTICS, (
                f"{py_file.name} imports forbidden module '{name}'"
            )
