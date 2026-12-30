"""Oscar goes by the clock of the person he answers, on every door; whatever else runs goes
by the organisation's."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Final
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool
from oc8.agent.harness.caps import resolve_caps
from oc8.agent.preamble import build_run_preamble, run_context
from oc8.authz.pdp import Decision, Effect
from oc8.copilot.schedule import next_fire
from oc8.modelrouter import ToolCall
from oc8.world.calls import time_of, zone_of
from tests.conftest import AppSessionFactory
from tests.copilot.helpers import Seat, copilot_seat

pytestmark = pytest.mark.asyncio

BERLIN: Final = "Europe/Berlin"
NEW_YORK: Final = "America/New_York"


async def _office(db: Any, tenant: uuid.UUID, zone: str | None) -> Seat:
    """Anna, `zone` as her browser last named it, in an organisation in Berlin."""
    slug = f"t-{tenant.hex[:8]}"
    db.add(m.Organization(id=tenant, slug=slug, name="T", settings={}, timezone=BERLIN))
    await db.flush()
    anna = await copilot_seat(db, tenant, "anna")
    if zone is not None:
        db.add(m.CopilotProfile(tenant_id=tenant, member_id=anna.member_id, timezone=zone))
        await db.flush()
    return anna


async def _turn(db: Any, tenant: uuid.UUID, seat: Seat, door: str = "web") -> m.AgentRun:
    task = await db.get_one(m.Task, seat.task_id)
    context: dict[str, Any] = {
        "task": "hello",
        "chat_session_id": str(seat.session_id),
        "door": door,
        "for_member": str(seat.member_id),
        **({"for_person": "anna"} if door == "messenger" else {"originating_operator": "anna"}),
    }
    if door == "messenger":
        context |= {"chat_channel": "zz_unknown", "chat_channel_external_id": "1"}
    if door == "followup":
        context["followup"] = {"responsibility_id": None}
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=task.assigned_agent_id,
        task_id=task.id,
        source="chat",
        state="running",
        context=context,
    )
    db.add(run)
    await db.flush()
    return run


async def _told(db: Any, run: m.AgentRun) -> tuple[str, str]:
    """The zone a run is told the time in, by either way a runtime starts."""
    task = await db.get(m.Task, run.task_id)
    line = (await run_context(db, tenant_id=run.tenant_id, task=task, run_id=run.id)).split("\n")
    preamble = await build_run_preamble(
        db,
        agent=await db.get_one(m.Agent, run.agent_id),
        tenant_id=run.tenant_id,
        task_text="hello",
        frame={},
        model_locality="local",
        caps=resolve_caps(None),
        max_steps=5,
        task=task,
        run_id=run.id,
    )
    text = "\n".join(str(message.content) for message in preamble.messages)
    assert f"({preamble.tz}). Treat" in text
    return line[0].split()[-2], preamble.tz


@pytest.mark.parametrize("door", ["web", "messenger", "followup"])
@pytest.mark.parametrize(("theirs", "zone"), [(NEW_YORK, NEW_YORK), (None, BERLIN)])
async def test_the_time_a_turn_is_told_is_the_persons(
    app_session: AppSessionFactory, door: str, theirs: str | None, zone: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna = await _office(db, tenant, theirs)
        assert await _told(db, await _turn(db, tenant, anna, door)) == (zone, zone)


async def test_another_agent_and_a_run_of_nobody_go_by_the_organisation(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna = await _office(db, tenant, NEW_YORK)
        nobodys = await _turn(db, tenant, anna)
        nobodys.context, nobodys.source = {"task": "hello"}, "cron"
        nobodys.task_id = None
        await db.flush()
        assert await _told(db, nobodys) == (BERLIN, BERLIN)
        assert await zone_of(db, nobodys) == ZoneInfo(BERLIN)

        department = m.Department(tenant_id=tenant, name="Sales", frame={})
        db.add(department)
        await db.flush()
        nora = m.Agent(tenant_id=tenant, department_id=department.id, name="Nora")
        db.add(nora)
        await db.flush()
        (await db.get_one(m.ChatSession, anna.session_id)).agent_id = nora.id
        (await db.get_one(m.Task, anna.task_id)).assigned_agent_id = nora.id
        run = await _turn(db, tenant, anna)
        assert run.agent_id == nora.id
        assert await _told(db, run) == (BERLIN, BERLIN)


async def _plans(db: Any, tenant: uuid.UUID, seat: Seat, **when: str) -> m.Trigger:
    run = await _turn(db, tenant, seat)
    oscar = await db.get_one(m.Agent, run.agent_id)

    async def call(name: str, **arguments: str) -> str:
        out = await execute_control_tool(
            db,
            tenant_id=tenant,
            agent=oscar,
            task=await db.get_one(m.Task, seat.task_id),
            tc=ToolCall(id="1", name=name, arguments=arguments),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator="anna",
            run_id=run.id,
            pinned=None,
        )
        assert out is not None
        return str(out.output)

    await call("responsibility_open", title="Offsite", goal="Keep it on track")
    responsibility = await db.scalar(select(m.Responsibility.id))
    said = await call(
        "schedule_followup", responsibility_id=str(responsibility), prompt="Look", **when
    )
    assert said.startswith("Follow-up saved"), said
    trigger = await db.scalar(select(m.Trigger))
    assert trigger is not None
    return trigger


def _nine_after_the_change(zone: str) -> tuple[str, dt.datetime]:
    """9:00 on the day after the next change of the clocks in `zone`, as said and as meant."""
    day = dt.datetime.now(ZoneInfo(zone)).replace(hour=9, minute=0, second=0, microsecond=0)
    day += dt.timedelta(days=2)
    offset = day.utcoffset()
    while day.utcoffset() == offset:
        day += dt.timedelta(days=1)
    return day.strftime("%Y-%m-%dT%H:%M"), day.astimezone(dt.UTC)


@pytest.mark.parametrize(("theirs", "zone"), [(NEW_YORK, NEW_YORK), (None, BERLIN)])
async def test_nine_oclock_is_nine_on_their_clock_over_a_change_of_the_clocks(
    app_session: AppSessionFactory, theirs: str | None, zone: str
) -> None:
    tenant = uuid.uuid4()
    said, meant = _nine_after_the_change(zone)
    async with app_session(tenant) as db:
        anna = await _office(db, tenant, theirs)
        trigger = await _plans(db, tenant, anna, kind="once", run_at=said)
        assert (trigger.timezone, trigger.next_run_at) == (zone, meant)


async def test_what_is_planned_stays_when_the_person_moves(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    ends = (dt.datetime.now(dt.UTC) + dt.timedelta(days=60)).strftime("%Y-%m-%dT00:00")
    async with app_session(tenant) as db:
        anna = await _office(db, tenant, NEW_YORK)
        trigger = await _plans(
            db, tenant, anna, kind="cron", cron_expression="0 9 * * *", ends_at=ends
        )
        planned = trigger.next_run_at
        assert planned is not None and planned.astimezone(ZoneInfo(NEW_YORK)).hour == 9
        profile = await db.scalar(select(m.CopilotProfile))
        assert profile is not None
        profile.timezone = "Asia/Tokyo"
        await db.flush()
        await db.refresh(trigger)
        assert (trigger.next_run_at, trigger.timezone) == (planned, NEW_YORK)
        after = next_fire("0 9 * * *", timezone=str(trigger.timezone), after=planned)
        assert after.astimezone(ZoneInfo(NEW_YORK)).hour == 9


async def test_the_tools_of_the_map_go_by_their_clock(app_session: AppSessionFactory) -> None:
    from oc8.world.calls import told_in, told_time

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna = await _office(db, tenant, NEW_YORK)
        zone = await zone_of(db, await _turn(db, tenant, anna))
    since = time_of("2026-12-01", "since", zone)
    assert since is not None and since.astimezone(dt.UTC).hour == 5
    with told_in(zone):
        assert told_time(since) == "2026-12-01T00:00-05:00"
    assert told_time(since) == "2026-12-01T05:00Z"
