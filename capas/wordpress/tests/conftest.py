"""A fake WordPress REST API for the bridge's tool tests.

Imports nothing from this capa on purpose: each test module imports the
bridge itself (with the sys.modules eviction dance) and hands its OWN
`client` module object to `fake_wordpress`, so the patch lands on exactly the
module its tools call through.
"""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType
from typing import Any

import pytest


class FakeWordPress:
    def __init__(self, client_module: ModuleType) -> None:
        self._page = client_module.Page
        self.answers: dict[tuple[str, str], Any] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def on(self, method: str, path: str, answer: Any) -> None:
        """Answer `method path` with `answer`: a value, a `Page`, or a callable
        taking the recorded call's keyword arguments."""
        self.answers[(method.upper(), path)] = answer

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        key = (method.upper(), path)
        self.calls.append((key[0], path, kwargs))
        if key not in self.answers:
            raise AssertionError(f"unexpected WordPress call {method} {path}")
        answer = self.answers[key]
        if callable(answer):
            answer = answer(kwargs)
        if isinstance(answer, self._page):
            return answer
        return self._page(data=answer, total=None, total_pages=None)

    def call(self, method: str, path: str) -> dict[str, Any]:
        return next(k for m, p, k in self.calls if (m, p) == (method.upper(), path))


@pytest.fixture
def fake_wordpress(monkeypatch: pytest.MonkeyPatch) -> Callable[[ModuleType], FakeWordPress]:
    def install(client_module: ModuleType) -> FakeWordPress:
        fake = FakeWordPress(client_module)
        monkeypatch.setattr(client_module, "request", fake.request)
        return fake

    return install
