"""Shared fixtures and pytest hooks for unit tests."""

from __future__ import annotations

import pytest

from pacebase.adapters.intervals.client import IntervalsClient as _IntervalsClient

BASE_URL = "https://intervals.icu/api/v1"
TEST_KEY = "test-api-key-12345"


@pytest.fixture
def client() -> _IntervalsClient:
    """Return an IntervalsClient targeting the fixture base URL."""
    return _IntervalsClient(api_key=TEST_KEY, base_url=BASE_URL, timeout=30.0)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item: pytest.Item) -> None:  # type: ignore[no-untyped-def]
    """Inject the ``client`` fixture into tests that reference ``client``."""
    test_func = getattr(item, "function", None)
    if test_func is None:
        return
    func_globals = getattr(test_func, "__globals__", {})
    needs_injection = []
    for name, value in func_globals.items():
        if name.startswith("_"):
            continue
        cls = type(value)
        if cls.__name__ == "FixtureFunctionDefinition":
            needs_injection.append(name)
    if not needs_injection:
        return
    request = item.funcargs.get("request") if hasattr(item, "funcargs") else None
    if request is None:
        return
    for name in needs_injection:
        try:
            resolved = request.getfixturevalue(name)
            func_globals[name] = resolved
        except pytest.FixtureLookupError:
            pass
