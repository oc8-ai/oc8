"""Fixtures of the tests that fetch from a connected system."""

from __future__ import annotations

import pytest

from tests.conftest import AppSessionFactory
from tests.data_rights.conftest import shipped_capas  # noqa: F401
from tests.world.source import Bridge, Company, company


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> Bridge:
    return Bridge().install(monkeypatch)


@pytest.fixture
async def acme(app_session: AppSessionFactory, shipped_capas: None) -> Company:  # noqa: F811
    return await company(app_session)
