"""Fixtures of the release and decision tests."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest

from oc8.config import get_settings


@pytest.fixture
def shipped_capas(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """The repository's own capas, whatever the environment points at."""
    monkeypatch.setenv("OC8_CAPAS_PATH", str(Path(__file__).resolve().parents[3] / "capas"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
