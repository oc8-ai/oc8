"""One oc8 version everywhere (review I5): the installed package's version,
as `/health`, the outbound User-Agent and `platform_info` report it."""

from __future__ import annotations

import importlib.metadata

import pytest
from httpx import ASGITransport, AsyncClient

import oc8
from oc8.agent.control_tools import _oc8_version
from oc8.net.outbound import USER_AGENT


def test_the_package_version_is_the_installed_one() -> None:
    assert oc8.__version__ == importlib.metadata.version("oc8")


def test_an_uninstalled_tree_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError("oc8")

    monkeypatch.setattr(importlib.metadata, "version", missing)
    assert oc8._package_version() == "0+unknown"


@pytest.mark.asyncio
async def test_health_user_agent_and_platform_info_agree() -> None:
    from oc8.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        health = (await client.get("/health")).json()
    assert health["version"] == oc8.__version__
    assert USER_AGENT == f"oc8/{oc8.__version__}"
    assert _oc8_version() == oc8.__version__
