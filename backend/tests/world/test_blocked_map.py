"""A system an administrator blocked, on the map: Oscar has none of its records, by no way of
asking; people on their own pages and the other agents have them as before."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.connections.blocked import set_blocked_systems
from oc8.data_rights.asker import AUTOMATIC
from oc8.data_rights.touched import AREAS_KEY
from oc8.world.given import PIN, given_text
from tests.world.chart import Chart
from tests.world.test_sight import _sees
from tests.world.test_tools import _in_process, _run_of

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

BLOCKED, OPEN = "desk", "shop"
_USE = {"enabled": True, "read": True, "modify": True}
_FRAME = {"tools": {BLOCKED: _USE, OPEN: _USE}}


async def _team(chart: Chart, name: str) -> uuid.UUID:
    team = await chart.acme.team(name, frame=_FRAME)
    for system in (BLOCKED, OPEN):
        await chart.acme.release(team, system, {"all"})
    return team


async def _block(chart: Chart, *systems: str) -> None:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await set_blocked_systems(db, tenant_id=chart.acme.tenant, tool_keys=systems)


async def _two_systems(chart: Chart) -> tuple[uuid.UUID, uuid.UUID]:
    """The same firm in both, which the map knows for one."""
    tenant = chart.acme.tenant
    slug = f"t{tenant.hex[:8]}"
    await chart.add(m.Organization(id=tenant, slug=slug, name="A", tier="standard", region="eu"))
    for system in (BLOCKED, OPEN):
        await chart.on(system)
    hidden = await chart.ref("Sunny in the blocked one", system=BLOCKED, facts={"city": "Hidden"})
    shown = await chart.ref("Sunny in the open one", system=OPEN)
    await chart.join(hidden, shown)
    return hidden, shown


async def _note(chart: Chart, ref: uuid.UUID, words: str, entry: str) -> None:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        of = await db.get_one(m.WorldRef, ref)
        source = await db.get_one(m.WorldSource, of.source_id)
        db.add(
            m.WorldNote(
                tenant_id=chart.acme.tenant,
                system_key=source.system_key,
                target=source.target,
                entity=of.entity,
                record_id=of.record_id,
                text=words,
                by_agent=True,
                data_rights={AREAS_KEY: [entry]},
            )
        )


async def test_oscar_has_no_record_of_a_blocked_system(chart: Chart) -> None:
    await _two_systems(chart)
    anna = await chart.acme.person("anna@acme.test", await _team(chart, "Sales"))
    oscar = await chart.acme.agent(await chart.acme.team("Oscar"), is_tenant_assistant=True)
    nora = await chart.acme.agent(await _team(chart, "Agents"))
    both = {"Sunny in the blocked one", "Sunny in the open one"}
    only = {"Sunny in the open one"}

    async def everybody(oscars: set[str]) -> None:
        assert await _sees(chart, anna, oscar) == oscars
        assert await _sees(chart, anna) == both
        assert await _sees(chart, AUTOMATIC, nora) == both
        assert await _sees(chart, anna, nora) == both

    await everybody(both)
    await _block(chart, BLOCKED)
    await everybody(only)
    await _block(chart, OPEN, "zz_none")
    await everybody({"Sunny in the blocked one"})
    await _block(chart)
    await everybody(both)


async def test_nor_does_he_tell_of_one_by_any_tool_or_pin(chart: Chart) -> None:
    hidden, shown = await _two_systems(chart)
    anna = await chart.acme.person("anna@acme.test", await _team(chart, "Sales"))
    await _note(chart, shown, "Told by the blocked one", chart.entry("all", BLOCKED))
    await _note(chart, shown, "Told by the open one", chart.entry("all", OPEN))
    oscar = await chart.acme.agent(await chart.acme.team("Oscar"), is_tenant_assistant=True)

    async def told() -> dict[str, str]:
        found: dict[str, str] = {}
        for name, call in {
            "world_find": {"text": "sunny"},
            "world_look": {"ref": str(shown)},
            "at the blocked one": {"ref": str(hidden)},
        }.items():
            run_id = await _run_of(chart, oscar, anna)
            tool = name if name.startswith("world") else "world_look"
            found[name] = await _in_process(chart, run_id, oscar, tool, call)
        run_id = await _run_of(chart, oscar, anna)
        async with chart.acme.app_session(chart.acme.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            pins: list[dict[str, Any]] = [{"kind": PIN, "id": str(one)} for one in (hidden, shown)]
            run.context = {**run.context, "context_manifest": pins}
            await db.commit()
        async with chart.acme.app_session(chart.acme.tenant) as db:
            run = (await db.scalars(select(m.AgentRun).where(m.AgentRun.id == run_id))).one()
            found["pinned"] = await given_text(db, run) or ""
        return found

    before = await told()
    assert all("blocked one" in said for said in before.values()), before
    await _block(chart, BLOCKED)
    now = await told()
    assert not any("blocked one" in said or "Hidden" in said for said in now.values()), now
    for name in ("world_find", "world_look", "pinned"):
        assert "Sunny in the open one" in now[name], now[name]
    assert "Told by the open one" in now["world_look"]
    # In the words for what is not there.
    run_id = await _run_of(chart, oscar, anna)
    nothing = await _in_process(chart, run_id, oscar, "world_look", {"ref": str(uuid.uuid4())})
    assert now["at the blocked one"] == nothing
    await _block(chart)
    after = await told()
    assert all("blocked one" in said for said in after.values()), after
