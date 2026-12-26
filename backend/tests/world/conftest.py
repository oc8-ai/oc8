"""Fixtures of the tests that fetch from a connected system."""

from __future__ import annotations

from pathlib import Path

import pytest

from oc8.config import get_settings
from tests.conftest import AppSessionFactory
from tests.data_rights.conftest import shipped_capas  # noqa: F401
from tests.world.chart import Chart, ship
from tests.world.source import Bridge, Company, company


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> Bridge:
    return Bridge().install(monkeypatch)


@pytest.fixture
async def acme(app_session: AppSessionFactory, shipped_capas: None) -> Company:  # noqa: F811
    return await company(app_session)


@pytest.fixture(scope="session")
def more_capas(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Two shipped systems beside the real one: "desk" and "shop"."""
    root = tmp_path_factory.mktemp("capas")
    for system in ("desk", "shop"):
        ship(root, system)
    return root


@pytest.fixture
async def chart(
    acme: Company, bridge: Bridge, more_capas: Path, monkeypatch: pytest.MonkeyPatch
) -> Chart:
    paths = [*get_settings().capas_path_list, str(more_capas)]
    monkeypatch.setenv("OC8_CAPAS_PATH", ",".join(paths))
    get_settings.cache_clear()
    drawn = Chart(acme, bridge)
    await drawn.on()
    return drawn
