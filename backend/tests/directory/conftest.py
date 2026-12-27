from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from oc8.capas import contributions
from oc8.capas.contributions import PluginContributions
from oc8.capas.discovery import find_plugin
from oc8.capas.loader import load_plugin
from oc8.config import get_settings
from oc8.oauth import tokens
from tests.conftest import AppSessionFactory
from tests.directory.rows import Firm, firm
from tests.directory.there import CAPA, Fetching, There, fetching_firm


@pytest.fixture
async def acme(app_session: AppSessionFactory) -> Firm:
    return await firm(app_session)


@pytest.fixture
def shipped_capas(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(Path(__file__).resolve().parents[3] / "capas"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def there(shipped_capas: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[There]:
    """The company's directory, in place of the one of the capa."""
    made = There()
    found = find_plugin(CAPA)
    # Before the look at what there is: a capa is loaded once.
    assert found is not None and load_plugin(found)
    before = dict(contributions._catalogue)
    contrib = PluginContributions(CAPA)
    contrib.add_directory_source("microsoft", made, credential_type="ms365_app")
    contributions.record(contrib)

    async def token(*_: Any, **__: Any) -> str:
        if made.no_token is not None:
            raise made.no_token
        return "access"

    monkeypatch.setattr(tokens, "get_access_token", token)
    yield made
    contributions._catalogue.clear()
    contributions._catalogue.update(before)


@pytest.fixture
async def fetching(acme: Firm, there: There) -> Fetching:
    return await fetching_firm(acme, there)
