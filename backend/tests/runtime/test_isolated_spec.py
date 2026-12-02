"""The sandbox spec the isolated runtime asks for: restricted egress, and
resource limits that come from settings (defaults keep the old values)."""

from __future__ import annotations

import pytest

from oc8.config import Settings, get_settings
from tests.conftest import AppSessionFactory
from tests.runtime.test_isolated_skills_seed import _run

pytestmark = pytest.mark.asyncio


async def test_isolated_asks_for_restricted_egress(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, _ = await _run(app_session, monkeypatch, [])
    assert driver.spec.egress == "restricted"


async def test_isolated_limits_default_to_the_old_values(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, _ = await _run(app_session, monkeypatch, [])
    assert (driver.spec.mem_limit, driver.spec.cpu_limit, driver.spec.pids_limit) == (
        "512m",
        1.0,
        256,
    )


async def test_isolated_limits_come_from_settings(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tuned: Settings = get_settings().model_copy(
        update={
            "agent_runtime_mem_limit": "2g",
            "agent_runtime_cpu_limit": 2.0,
            "agent_runtime_pids_limit": 512,
        }
    )
    monkeypatch.setattr("oc8.runtime.isolated.get_settings", lambda: tuned)
    driver, _ = await _run(app_session, monkeypatch, [])
    assert driver.spec.mem_limit == "2g"
    assert driver.spec.cpu_limit == 2.0
    assert driver.spec.pids_limit == 512
