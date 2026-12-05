from __future__ import annotations

import tomllib
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.conftest import AppSessionFactory
from tests.runtime.test_registry import _install_stub_runtime

from oc8 import models as m
from oc8.agent.control_tools import BUILDER_TOOL_NAMES, CONTROL_TOOL_NAMES, COPILOT_TOOL_NAMES
from oc8.agent.harness.stages.b_risk_tier import classify_tier
from oc8.agent.rehearsal import (
    SAFE_CONTROL_TOOLS,
    SIMULATED_CONTROL_TOOLS,
    decide,
    human_wait,
    is_rehearsal,
    mark,
)
from oc8.constants import ACME_TENANT_ID
from oc8.runtime.registry import (
    BUILTIN_IN_PROCESS_RUNTIME_REF,
    BUILTIN_ISOLATED_RUNTIME_REF,
    runtime_supports_rehearsal,
)


def test_every_control_tool_is_classified() -> None:
    classified = SAFE_CONTROL_TOOLS | SIMULATED_CONTROL_TOOLS
    assert classified >= set(CONTROL_TOOL_NAMES) | COPILOT_TOOL_NAMES | BUILDER_TOOL_NAMES
    # Exact: a name added to a set but not to the control tools is a stale entry.
    assert classified == set(CONTROL_TOOL_NAMES)
    assert not (SAFE_CONTROL_TOOLS & SIMULATED_CONTROL_TOOLS)


def test_reads_run_and_everything_else_is_simulated() -> None:
    assert decide("crm.read_a", tier="read", is_control=False) is None
    assert decide("crm.write_a", tier="modify", is_control=False).would_ask is None
    assert decide("crm.send_a", tier="outward", is_control=False) is not None
    assert decide("memory_write", tier="read", is_control=True) is not None
    assert decide("not_a_known_tool", tier="read", is_control=True) is not None
    assert decide("search_knowledge", tier="read", is_control=True) is None
    sim = decide("crm.read_a", tier="read", is_control=False, needs_approval=True)
    assert sim is not None and sim.would_ask == "approval"
    assert decide("search_knowledge", tier="read", is_control=True, needs_approval=True)
    assert decide("ask_user", tier="read", is_control=True).would_ask == "user"
    assert decide("web_search", tier="read", is_control=True).would_ask == "web_access"
    assert decide("fetch_url", tier="read", is_control=True).would_ask == "web_access"


# tests/agent/<this> -> tests -> backend -> repo root, where capas/ lives.
_CAPAS = Path(__file__).resolve().parents[3] / "capas"

#: The office-file-by-reference tools (#252): fetching a file into the run is
#: a read; putting one back (a `file` argument) changes the far system.
_OFFICE_FILE_TOOLS = {
    "microsoft365": {
        "files_download": True,
        "files_upload": False,
        "files_update_content": False,
        "powerpoint_replace_file": False,
    },
    "google_workspace": {
        "drive_download": True,
        "drive_upload": False,
        "drive_update_content": False,
    },
}


def capa_scopes(capa: str) -> dict[str, list[str]]:
    pack = tomllib.loads((_CAPAS / capa / "tool_pack.toml").read_text())
    return dict(pack["connections"][0]["scopes"])


@pytest.mark.parametrize("capa", sorted(_OFFICE_FILE_TOOLS))
def test_office_file_tools_are_classified_for_rehearsals(capa: str) -> None:
    """Read from the REAL manifests: only the download tools execute in a
    rehearsal; every tool that puts a file back is simulated."""
    scopes = capa_scopes(capa)
    for tool, runs in _OFFICE_FILE_TOOLS[capa].items():
        tier = classify_tier(tool, scopes=scopes, config=None, annotations=None, core=False)
        sim = decide(tool, tier=tier, is_control=False)
        assert (sim is None) is runs, (tool, tier)


def test_helpers() -> None:
    named = {"rehearsal": {"suite_run_id": "x"}}
    assert is_rehearsal(SimpleNamespace(source="rehearsal", context=named))
    assert not is_rehearsal(SimpleNamespace(source="rehearsal", context={"rehearsal": {}}))
    # The context alone never makes a rehearsal: a trigger's payload lands there.
    assert not is_rehearsal(SimpleNamespace(source="manual", context=named))
    assert not is_rehearsal(None)
    sim = human_wait("account")
    assert mark({"a": 1}, sim) == {"a": 1, "simulated": True, "wouldAsk": "account"}
    assert "wouldAsk" not in mark({}, decide("crm.w", tier="write", is_control=False))


async def test_only_builtin_runtimes_support_rehearsal(app_session: AppSessionFactory) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        plugin_id = await _install_stub_runtime(db, tenant, capabilities=["skills"])
        for ref, expected in (
            (None, True),
            (BUILTIN_IN_PROCESS_RUNTIME_REF, True),
            (BUILTIN_ISOLATED_RUNTIME_REF, True),
            (str(plugin_id), False),
        ):
            agent = m.Agent(tenant_id=tenant, department_id=uuid.uuid4(), name="A", runtime_ref=ref)
            db.add(agent)
            await db.flush()
            assert await runtime_supports_rehearsal(db, agent) is expected


async def test_a_runtime_that_is_not_installed_does_not_support_rehearsal(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        agent = m.Agent(
            tenant_id=tenant, department_id=uuid.uuid4(), name="A", runtime_ref=str(uuid.uuid4())
        )
        db.add(agent)
        await db.flush()
        assert await runtime_supports_rehearsal(db, agent) is False


async def test_a_plugin_runtime_declaring_rehearsal_is_still_refused(
    app_session: AppSessionFactory,
) -> None:
    # The spec allows only the two built-ins: a plugin's manifest saying
    # "rehearsal" is a self-declaration nobody has verified.
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        plugin_id = await _install_stub_runtime(db, tenant, capabilities=["rehearsal"])
        agent = m.Agent(
            tenant_id=tenant, department_id=uuid.uuid4(), name="A", runtime_ref=str(plugin_id)
        )
        db.add(agent)
        await db.flush()
        assert await runtime_supports_rehearsal(db, agent) is False


async def test_a_pinned_runtime_ref_overrides_the_live_row(app_session: AppSessionFactory) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        plugin_id = await _install_stub_runtime(db, tenant, capabilities=["skills"])
        agent = m.Agent(tenant_id=tenant, department_id=uuid.uuid4(), name="A", runtime_ref=None)
        db.add(agent)
        await db.flush()
        assert await runtime_supports_rehearsal(db, agent) is True
        assert await runtime_supports_rehearsal(db, agent, runtime_ref=str(plugin_id)) is False
        agent.runtime_ref = str(plugin_id)
        assert (
            await runtime_supports_rehearsal(db, agent, runtime_ref=BUILTIN_ISOLATED_RUNTIME_REF)
            is True
        )
