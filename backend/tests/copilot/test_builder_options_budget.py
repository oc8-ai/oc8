"""builder_options never spills (harness C1): a large tenant's lists are cut
and counted, every id a plain proposal needs stays, and `query` and
`section` reach what was cut."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.harness.stages.c_spill import SPILL_THRESHOLD_CHARS
from oc8.connections.usable import DepartmentSystem
from oc8.copilot import builder_tools
from oc8.copilot.builder_tools import STAMP_MARGIN, execute_builder_tool
from oc8.modelrouter import ToolCall
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import BuilderOffice, builder_office

#: The most a builder tool result may be: the harness stamps it, and spills
#: anything over the threshold to a file the model then pages through.
LIMIT = SPILL_THRESHOLD_CHARS - STAMP_MARGIN

DEPARTMENTS = 60
MODELS = 25
SKILLS = 120
SYSTEMS = 20
TOOLS_PER_KIND = 45


async def _large_tenant(db: Any, tenant: uuid.UUID) -> BuilderOffice:
    office = await builder_office(db, tenant)
    db.add_all(
        m.Department(tenant_id=tenant, name=f"Team {i:02d} Vertrieb und Service", frame={})
        for i in range(DEPARTMENTS)
    )
    db.add_all(
        m.ModelConfig(
            tenant_id=tenant,
            provider="ollama",
            model=f"model-{i:02d}",
            display_name=f"Modell {i:02d} mit einem recht langen Anzeigenamen",
            locality="local",
            chat_enabled=True,
        )
        for i in range(MODELS)
    )
    await db.flush()
    for i in range(SKILLS):
        skill = m.Skill(
            tenant_id=tenant,
            name=f"Skill {i:03d}: Vorgänge prüfen und sauber dokumentieren",
            origin="local",
            trust_level="first_party",
        )
        db.add(skill)
        await db.flush()
        version = m.SkillVersion(
            tenant_id=tenant,
            skill_id=skill.id,
            semver="1.0.0",
            definition={"requires": {}},
            artifact_hash=uuid.uuid4().bytes,
        )
        db.add(version)
        await db.flush()
        skill.current_version_id = version.id
    await db.flush()
    return office


async def _systems(db: Any, *, tenant_id: uuid.UUID, department: Any) -> list[DepartmentSystem]:
    usable = [DepartmentSystem(f"system_{i:02d}", None, usable=True) for i in range(SYSTEMS)]
    missing = [
        DepartmentSystem(
            f"pending_{i}",
            None,
            usable=False,
            missing="installed, not enabled -- enable it on /capas",
        )
        for i in range(4)
    ]
    return usable + missing


async def _scopes(db: Any, *, tenant_id: uuid.UUID, key: str) -> dict[str, list[str]]:
    return {
        "read": [f"{key}_search_records_by_domain_{i:02d}" for i in range(TOOLS_PER_KIND)],
        "modify": [f"{key}_create_or_update_record_{i:02d}" for i in range(TOOLS_PER_KIND)],
    }


@pytest.fixture
def many_systems(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(builder_tools, "department_systems", _systems)
    monkeypatch.setattr(builder_tools, "system_tool_scopes", _scopes)


async def _run(db: Any, office: BuilderOffice, **ctx: Any) -> tuple[m.AgentRun, m.Task]:
    seat = office.admin
    run = m.AgentRun(
        tenant_id=office.tenant,
        agent_id=office.assistant_id,
        source="chat",
        state="running",
        task_id=seat.task_id,
        context={
            "chat_session_id": str(seat.session_id),
            "door": "web",
            "originating_operator": seat.subject,
            "operator_role": "org_admin",
            "task": "Leg mir einen Rechnungsprüfer an",
            **ctx,
        },
    )
    db.add(run)
    await db.flush()
    task = await db.get(m.Task, seat.task_id)
    assert task is not None
    return run, task


async def _call(
    db: Any, office: BuilderOffice, run: m.AgentRun, task: m.Task, name: str, /, **args: Any
) -> str:
    agent = await db.get(m.Agent, office.assistant_id)
    outcome = await execute_builder_tool(
        db,
        tenant_id=office.tenant,
        agent=agent,
        task=task,
        tc=ToolCall(id="t", name=name, arguments=args),
        run_id=run.id,
    )
    assert outcome is not None
    return outcome.output


@pytest.mark.asyncio
@pytest.mark.usefixtures("many_systems")
async def test_a_large_tenants_options_stay_under_the_spill_threshold(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _large_tenant(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        for section in ("overview", "tools", "dashboards"):
            text = await _call(db, office, run, task, "builder_options", section=section)
            assert not text.startswith("ERROR"), text
            assert len(text) <= LIMIT, (section, len(text))
        overview = await _call(db, office, run, task, "builder_options")
        assert "more: call builder_options with query" in overview, "cut lists are counted"
        assert "Mission guide:" in overview and "Schedules (schedule" in overview
        # The same reason is written once, not on each of the 62 department lines.
        assert overview.count("enable it on /capas") == 1
        # Entering the mode returns its instruction and the options, together.
        fresh, task = await _run(db, office)
        entered = await _call(db, office, fresh, task, "enter_agent_mode")
        assert not entered.startswith("ERROR"), entered
        assert len(entered) <= LIMIT, len(entered)
        assert "Mission guide:" in entered


@pytest.mark.asyncio
@pytest.mark.usefixtures("many_systems")
async def test_a_large_tenants_options_keep_the_ids_a_proposal_needs(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _large_tenant(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        overview = await _call(db, office, run, task, "builder_options")
        assert str(office.department_id) in overview, "Buchhaltung sorts first"
        assert str(office.other_department_id) in overview
        assert "Modell 00 mit" in overview, "the first models"
        assert str(office.skill_version_id) in overview, "Rechnungen prüfen sorts first"
        # The systems every department shares are written once.
        assert overview.count("system_07") == 1
        assert f"- {office.department_id} | Buchhaltung | create directly | shared | shared" in (
            overview
        )
        assert "system_00" in overview, "a department's usable systems"
        # A cut model or skill is one query away.
        assert str(office.model_id) not in overview, "stub sorts after the Modell ones"
        assert str(office.model_id) in await _call(
            db, office, run, task, "builder_options", query="stub"
        )
        last = "Skill 119: Vorgänge prüfen"
        assert last not in overview
        found = await _call(db, office, run, task, "builder_options", query="Skill 119")
        assert last in found and "Filtered by query: Skill 119" in found
        assert not any(ln.startswith("- +") for ln in found.splitlines()), "nothing cut"
        # Every tool of a system is one section away.
        tools = await _call(db, office, run, task, "builder_options", section="tools", query="06")
        line = next(ln for ln in tools.splitlines() if ln.startswith("- system_06 | "))
        assert "system_06_search_records_by_domain_39" in line, "the tools section lists 40"


@pytest.mark.asyncio
async def test_an_unknown_section_is_refused(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        text = await _call(db, office, run, task, "builder_options", section="everything")
        assert text.startswith("ERROR: section is one of overview, tools, dashboards")


def test_a_list_is_cut_to_its_fair_share_and_counted() -> None:
    from oc8.copilot.builder_tools import _fit

    small = ["- a", "- b"]
    big = [f"- item {i:03d} with some padding" for i in range(200)]
    fitted_small, fitted_big = _fit([small, big], 1_000)
    assert fitted_small == small, "a short list is never cut"
    assert sum(len(ln) + 1 for ln in fitted_big) <= 1_000
    assert fitted_big[-1].startswith(f"- +{200 - len(fitted_big) + 1} more: ")
