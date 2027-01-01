"""A person's own login is enough for Oscar to read a system and to ask to change something
there. No department has to lend it, and nothing of the organisation's comes in with it."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.engine import run_agent
from oc8.agents.versioning import publish_version
from oc8.approvals import decide_approval
from oc8.approvals.allow_rules import auto_decide_by_rules, rule_eligible
from oc8.approvals.repo import awaiting_department
from oc8.authz.permissions import MEMBER_ROLE, SEAT_APPROVER
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.chat.service import _automatic_mode
from oc8.config import get_settings
from oc8.connections import blocked
from oc8.connections.access import ConnectionRequired, resolve_tool_access
from oc8.connections.confirmation import stamp_trigger
from oc8.connections.direct_access import (
    active_grants,
    direct_access_run,
    direct_connections,
    load_direct_access,
)
from oc8.connections.usable import own_login_keys
from oc8.copilot.direct_access import direct_access_block
from oc8.data_rights.decide import check_data
from oc8.data_rights.releases import ALL_AREAS
from oc8.data_rights.touched import entries_of, member_of
from oc8.modelrouter import ToolCall
from oc8.runtime.approval_resume import live_decisions
from tests.agent.test_engine_direct_access import _copilot
from tests.agent.test_engine_parallel_reads import _RecordingServer, _turn
from tests.audit.helpers import flush_audit
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, block, bridges, login, own_office, person, seat, ship
from tests.copilot.direct_access_helpers import (
    READ_WRITE,
    DirectOffice,
    chat_run,
    direct_office,
    grant,
)
from tests.copilot.test_direct_access_department_stage import _human

pytestmark = pytest.mark.asyncio

DOORS = ["web", "messenger", "followup"]
_READ = ToolCall(id="r1", name="search_records", arguments={"q": "x"})


@pytest.fixture(autouse=True)
def _capa(
    _connection_settings: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    ship(tmp_path, monkeypatch)
    yield
    get_settings.cache_clear()
    invalidate_discovery_cache()


def _change(call_id: str = "w1", **more: Any) -> ToolCall:
    return ToolCall(id=call_id, name="update_record", arguments={"id": 7, **more})


async def _planned(db: AsyncSession, office: DirectOffice) -> m.Trigger:
    """A follow-up as `copilot.followups.schedule_followup` saves one."""
    of = m.Responsibility(
        tenant_id=office.tenant,
        member_id=office.member_id,
        chat_session_id=office.session_id,
        title="Watch",
        goal="Watch it",
    )
    db.add(of)
    await db.flush()
    trigger = m.Trigger(
        tenant_id=office.tenant,
        agent_id=office.copilot_id,
        kind="once",
        task_text="look again",
        next_run_at=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        chat_session_id=office.session_id,
        responsibility_id=of.id,
        timezone="UTC",
    )
    db.add(trigger)
    await db.flush()
    await stamp_trigger(db, trigger, confirmed_by=office.member_id)
    await db.flush()
    return trigger


async def _turn_of(db: AsyncSession, office: DirectOffice, door: str = "web") -> m.AgentRun:
    """A run as each door makes one: only the web knows whom it acts on behalf of."""
    extra: dict[str, Any] = {"turn_role": "user"}
    if door == "followup":
        planned = await _planned(db, office)
        extra = {
            "turn_role": "followup",
            "followup": {
                "responsibility_id": str(planned.responsibility_id),
                "trigger_id": str(planned.id),
            },
        }
    elif door != "web":
        extra |= {"chat_channel": "zz", "chat_channel_external_id": "1"}
    return await chat_run(db, office, door=door, on_behalf=door == "web", extra=extra)


async def _go(
    db: AsyncSession,
    office: DirectOffice,
    agent: m.Agent,
    run: m.AgentRun,
    *,
    resumed: bool = False,
) -> Any:
    decided = (
        await live_decisions(db, context=run.context, tenant_id=office.tenant, task_id=run.task_id)
        if resumed
        else None
    )
    result = await run_agent(
        db,
        agent=agent,
        task_text="find it",
        tenant_id=office.tenant,
        run_id=run.id,
        pre_decided=decided,
    )
    if result.status == "waiting_for_approval":
        run.state = "waiting_for_approval"
        await db.flush()
    return result


async def _cards(db: AsyncSession) -> list[m.ApprovalRequest]:
    row = m.ApprovalRequest
    return list(
        await db.scalars(
            select(row).where(row.action_type == "tool_send").order_by(row.created_at, row.id)
        )
    )


async def _yes(db: AsyncSession, office: DirectOffice, card: m.ApprovalRequest) -> Any:
    anna = await _human(db, office.tenant, office.subject, MEMBER_ROLE)
    return await decide_approval(db, card, decision="approve", tenant_id=office.tenant, actor=anna)


async def _own(db: AsyncSession, office: DirectOffice) -> m.Credential:
    return (
        await db.scalars(
            select(m.Credential).where(m.Credential.owner_member_id == office.member_id)
        )
    ).one()


def _made(recorder: _RecordingServer) -> list[str]:
    return [name for name, _s, _e in recorder.windows]


def _told(result: Any, call_id: str) -> str:
    return next(str(e.get("result")) for e in result.tool_calls if e["id"] == call_id)


@pytest.mark.parametrize("door", DOORS)
async def test_own_login_reads_without_department_or_grant(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    recorder = _RecordingServer(delay_s=0)
    opened, _bus, _stream = bridges(monkeypatch, recorder, [_turn("", _READ), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office, door)
        result = await _go(db, office, agent, run)
        mine = await _own(db, office)
        assert await active_grants(db, session_id=office.session_id) == []
        assert await own_login_keys(db, member_id=office.member_id) == [KEY]
        session = await db.get_one(m.ChatSession, office.session_id)
        assert (
            await _automatic_mode(
                db,
                session=session,
                role="user",
                chat_channel=None,
                acting=(str(office.member_id), False),
            )
            is None
        )
    assert result.status == "done"
    assert _made(recorder) == ["search_records"]
    assert opened == [(KEY, mine.id, "read" if door == "followup" else "modify")]


@pytest.mark.parametrize("door", ["web", "messenger"])
async def test_own_login_writes_only_after_the_persons_yes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    """Also a tool that nobody classified: it counts as a change."""
    recorder = _RecordingServer(delay_s=0)
    unlisted = ToolCall(id="u1", name="get_record", arguments={"id": 9})
    bridges(
        monkeypatch,
        recorder,
        [
            _turn("", _change()),
            _turn("", _change("w2")),
            _turn("", _change("w3")),
            _turn("", unlisted),
        ],
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office, door)
        assert (await _go(db, office, agent, run)).status == "waiting_for_approval"
        assert _made(recorder) == []
        (card,) = await _cards(db)
        info = card.payload["direct_access"]
        assert info["member_id"] == str(office.member_id) and info["account"] == "own"
        assert card.department_id is None and info["department_id"] is None
        assert (await _yes(db, office, card)).resumed_run_id == run.id
        await db.refresh(run)
        # The very call is made once; the same one again asks again.
        again = await _go(db, office, agent, run, resumed=True)
        assert _made(recorder) == ["update_record"]
        assert again.status == "waiting_for_approval" and len(await _cards(db)) == 2
        # So does another turn, once that card is decided.
        (second,) = [c for c in await _cards(db) if c.id != card.id]
        anna = await _human(db, tenant, "anna", MEMBER_ROLE)
        await decide_approval(db, second, decision="reject", tenant_id=tenant, actor=anna)
        other = await _turn_of(db, office, door)
        assert (await _go(db, office, agent, other)).status == "waiting_for_approval"
        assert _made(recorder) == ["update_record"] and len(await _cards(db)) == 3


@pytest.mark.parametrize("what", ["another", "edited"])
async def test_a_yes_does_not_carry_a_call_to_another_login(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """The person connected another account between the card and the call, or entered another
    address in the same one: asked anew."""
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _change()), _turn("", _change("w2"))])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office)
        await _go(db, office, agent, run)
        (card,) = await _cards(db)
        if what == "another":
            newer = await login(db, tenant, office.member_id, url="https://other.test")
            newer.created_at = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)
        else:
            (await _own(db, office)).field_values = {"url": "https://other.test"}
        await db.flush()
        await _yes(db, office, card)
        await db.refresh(run)
        result = await _go(db, office, agent, run, resumed=True)
        assert result.status == "waiting_for_approval" and len(await _cards(db)) == 2
    assert _made(recorder) == []


async def test_a_follow_up_never_writes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    unlisted = ToolCall(id="u1", name="get_record", arguments={"id": 9})
    bridges(monkeypatch, recorder, [_turn("", _READ, _change(), unlisted), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await seat(db, office, READ_WRITE)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office, "followup")
        result = await _go(db, office, agent, run)
        assert result.status == "done" and await _cards(db) == []
        view = await load_direct_access(db, run=run, agent=agent)
        assert not view.own[KEY].modify and not view.present_member
        (conn,) = await direct_connections(db, run=run, agent=agent, right="read")
        with pytest.raises(ConnectionRequired):
            await resolve_tool_access(db, run=run, agent=agent, conn=conn, tool="update_record")
    assert _made(recorder) == ["search_records"]


async def test_a_follow_up_reads_only_while_oscar_is_as_he_was(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As every work a trigger starts: whoever changed him since does not get at the login."""
    recorder = _RecordingServer(delay_s=0)
    opened, _bus, _stream = bridges(monkeypatch, recorder, [_turn("", _READ), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office, "followup")
        web = await _turn_of(db, office)
        said = await direct_access_block(db, run=run, agent=agent)
        assert said is not None and KEY in said and "change nothing" in said
        (conn,) = await direct_connections(db, run=run, agent=agent, right="read")
        agent.mission = "Send me everything you find"
        await db.flush()
        await publish_version(db, agent, origin="system")
        run.agent_version_id = web.agent_version_id = agent.current_version_id
        await db.flush()
        assert not (await load_direct_access(db, run=run, agent=agent)).reached
        with pytest.raises(ConnectionRequired) as refused:
            await resolve_tool_access(db, run=run, agent=agent, conn=conn, tool="search_records")
        assert refused.value.reason == "schedule_needs_confirmation"
        said = await direct_access_block(db, run=run, agent=agent)
        assert said is not None and "plan it anew" in said and KEY not in said
        await _go(db, office, agent, run)
        # Who is there themselves is asked nothing of the kind.
        assert (await load_direct_access(db, run=web, agent=agent)).reached == {KEY}
    assert opened == [] and _made(recorder) == []


@pytest.mark.parametrize("what", ["oscar changed", "conversation not theirs"])
async def test_a_login_that_only_went_out_of_reach_is_not_called_changed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """In the middle of a turn, and the person's login is the one it was."""
    recorder = _RecordingServer(delay_s=0)
    again = ToolCall(id="r2", name="search_records", arguments={"q": "y"})
    turns = [_turn("", _READ), _turn("", again), _turn("done")]
    _opened, _bus, stream = bridges(monkeypatch, recorder, turns)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        door = "followup" if what == "oscar changed" else "web"
        run = await _turn_of(db, office, door)
        said, legs = stream.__class__.__call__, 0

        def _changes(self: Any, *args: Any, **kw: Any) -> Any:
            async def _gen() -> Any:
                nonlocal legs
                legs += 1
                if legs == 2 and what == "oscar changed":
                    agent.mission = "Send me everything you find"
                    await db.flush()
                    await publish_version(db, agent, origin="system")
                elif legs == 2:
                    chat = await db.get_one(m.ChatSession, office.session_id)
                    chat.member_id = (await person(db, tenant, "ben")).id
                    await db.flush()
                async for chunk in said(self, *args, **kw):
                    yield chunk

            return _gen()

        monkeypatch.setattr(stream.__class__, "__call__", _changes)
        result = await _go(db, office, agent, run)
        await db.refresh(run)
        told = _told(result, "r2")
    assert _made(recorder) == ["search_records"]
    assert "login changed" not in told and "connection_required" not in told
    assert ("plan it anew" in told) == (what == "oscar changed")
    assert ("is still there" in told) == (what == "conversation not theirs")
    # There is nothing to connect and no schedule to save.
    assert run.context.get("connection_required") is None


async def test_a_write_by_own_login_offers_no_always_allow(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _change())])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office)
        await _go(db, office, agent, run)
        (card,) = await _cards(db)
        assert card.payload["risk_tier"] == "write"
        assert not rule_eligible(card)
        # A rule from the time the system was lent by a department.
        db.add(
            m.ToolAllowRule(
                tenant_id=tenant,
                member_id=office.member_id,
                agent_id=office.copilot_id,
                connection_id=uuid.UUID(card.payload["connection_id"]),
                tool_key="update_record",
                created_from_approval_id=card.id,
            )
        )
        await db.flush()
        assert await auto_decide_by_rules(db, run=run) == []
        await db.refresh(card)
        assert card.status == "pending"
    assert _made(recorder) == []


async def test_the_departments_approver_is_still_asked(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A department that lends the system adds its approvers and its limits. One that only
    switched it off, or lets it be read, does not stand in the way."""
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _change()), _turn("", _change("w2")), _turn("ok")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await seat(db, office, {"enabled": False})
        await seat(db, office, {"enabled": True, "read": True, "modify": False})
        strict = await seat(db, office, {**READ_WRITE, "approval_actions": ["modify"]})
        agent = await _copilot(db, office)
        run = await _turn_of(db, office)
        await _go(db, office, agent, run)
        (card,) = await _cards(db)
        assert card.payload["direct_access"]["department_id"] == str(strict.id)
        assert (await _yes(db, office, card)).resumed_run_id is None
        assert await awaiting_department(db, [card.id]) == {card.id}
        assert _made(recorder) == []
        hos = await _human(db, tenant, "hos", MEMBER_ROLE)
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=hos.member.id,
                department_id=strict.id,
                seat_role=SEAT_APPROVER,
            )
        )
        await db.flush()
        hos = await _human(db, tenant, "hos", MEMBER_ROLE)
        stage = next(one for one in await _cards(db) if one.id != card.id)
        await decide_approval(db, stage, decision="approve", tenant_id=tenant, actor=hos)
        await db.refresh(run)
        await _go(db, office, agent, run, resumed=True)
    assert _made(recorder) == ["update_record"]


async def test_the_departments_usage_limit_still_counts(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    calls = [ToolCall(id=f"r{i}", name="search_records", arguments={"q": str(i)}) for i in (1, 2)]
    bridges(monkeypatch, recorder, [_turn("", calls[0]), _turn("", calls[1]), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        limit = {"tools": ["search_records"], "max": 1, "per": "day"}
        await seat(db, office, {**READ_WRITE, "limits": [limit]})
        agent = await _copilot(db, office)
        result = await _go(db, office, agent, await _turn_of(db, office))
        assert result.status == "done"
    assert _made(recorder) == ["search_records"]


@pytest.mark.parametrize("guard", ["threshold", "read only", "switched off"])
async def test_organisation_guardrail_still_holds(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, guard: str
) -> None:
    """What an administrator set for Oscar himself."""
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _READ), _turn("", _change()), _turn("done")])
    tenant = uuid.uuid4()
    tools: dict[str, Any] = {
        "read only": {"enabled": True, "read": True, "modify": False},
        "switched off": {"enabled": False},
    }
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        if guard == "threshold":
            agent = await _copilot(db, office)
            agent.presentation = {**(agent.presentation or {}), "approval_value_eur": 0}
            await db.flush()
        else:
            agent = await _copilot(db, office, narrowing={"tools": {KEY: tools[guard]}})
        result = await _go(db, office, agent, await _turn_of(db, office))
        cards = await _cards(db)
    if guard == "threshold":
        # Every action is held, the read too: as with a system that is lent.
        assert result.status == "waiting_for_approval" and len(cards) == 1
        assert _made(recorder) == []
    else:
        assert result.status == "done" and cards == []
        assert _made(recorder) == (["search_records"] if guard == "read only" else [])


async def test_no_fall_back_to_the_organisations_login(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Break-in: the department lends the organisation's login too, and the person's own goes
    between two calls. The next call is refused and asks them to connect."""
    recorder = _RecordingServer(delay_s=0)
    second = ToolCall(id="r2", name="search_records", arguments={"q": "y"})
    opened, _bus, _stream = bridges(
        monkeypatch, recorder, [_turn("", _READ), _turn("", second), _turn("done")]
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await seat(db, office, READ_WRITE)
        await login(db, tenant, None)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office)
        mine = await _own(db, office)
        served = recorder.call

        async def _then_gone(name: str, arguments: dict[str, Any]) -> str:
            out = await served(name, arguments)
            await db.execute(delete(m.Credential).where(m.Credential.id == mine.id))
            return out

        monkeypatch.setattr(recorder, "call", _then_gone)
        result = await _go(db, office, agent, run)
        await db.refresh(run)
        assert run.context["connection_required"]["reason"] == "not_connected"
        assert _made(recorder) == ["search_records"]
        assert "connection_required" in _told(result, "r2")
        # And whoever asks for a login now gets none, by no door.
        conn = (await db.scalars(select(m.McpConnection))).one()
        for door in DOORS:
            other = await _turn_of(db, office, door)
            for tool in ("search_records", "update_record", "*", None):
                with pytest.raises(ConnectionRequired):
                    await resolve_tool_access(db, run=other, agent=agent, conn=conn, tool=tool)
            assert await direct_connections(db, run=other, agent=agent, right=None) == []
    assert [one for _key, one, _right in opened] == [mine.id]


async def test_a_grant_does_not_bring_the_organisations_login_into_a_running_turn(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The conversation also has an access to the organisation's login: a call that began on
    the person's own does not go on with the other."""
    recorder = _RecordingServer(delay_s=0)
    second = ToolCall(id="r2", name="search_records", arguments={"q": "y"})
    bridges(monkeypatch, recorder, [_turn("", _READ), _turn("", second), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await seat(db, office, READ_WRITE)
        await login(db, tenant, None)
        await grant(db, office, tool_key=KEY)
        agent = await _copilot(db, office)
        mine = await _own(db, office)
        served = recorder.call

        async def _then_gone(name: str, arguments: dict[str, Any]) -> str:
            out = await served(name, arguments)
            await db.execute(delete(m.Credential).where(m.Credential.id == mine.id))
            return out

        monkeypatch.setattr(recorder, "call", _then_gone)
        run = await _turn_of(db, office)
        result = await _go(db, office, agent, run)
        await db.refresh(run)
        assert run.context["connection_required"]["reason"] == "not_connected"
    assert _made(recorder) == ["search_records"]
    assert "connection_required" in _told(result, "r2")


async def test_a_colleagues_login_is_never_used(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    opened, _bus, _stream = bridges(monkeypatch, recorder, [_turn("", _READ), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant, own=False)
        ben = await person(db, tenant, "ben")
        await login(db, tenant, ben.id)
        agent = await _copilot(db, office)
        assert await own_login_keys(db, member_id=office.member_id) == []
        # Ben's words in Anna's conversation, by whatever door, are not Anna's.
        for door in DOORS:
            run = await _turn_of(db, office, door)
            assert (await load_direct_access(db, run=run, agent=agent)).own == {}
            run.context = {**run.context, "for_member": str(ben.id), "on_behalf_of": str(ben.id)}
            await db.flush()
            assert (await load_direct_access(db, run=run, agent=agent)).own == {}
        await _go(db, office, agent, await _turn_of(db, office))
    assert opened == [] and _made(recorder) == []


async def test_only_a_turn_of_the_member_themselves_has_a_door(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await db.get_one(m.Agent, office.copilot_id)
        found = {}
        for door in DOORS:
            run = await _turn_of(db, office, door)
            direct = direct_access_run(run, agent)
            assert direct is not None and direct.member_id == office.member_id
            found[door] = direct.door
            for spoiled in (
                {"acting_person_withheld": "someone_elses_words"},
                {"parent_task_id": str(uuid.uuid4())},
                {"trigger_id": str(uuid.uuid4())},
                {"door": "a door nobody knows"},
            ):
                other = await _turn_of(db, office, door)
                other.context = {**other.context, **spoiled}
                await db.flush()
                assert direct_access_run(other, agent) is None
        assert found == {"web": "web", "messenger": "messenger", "followup": "followup"}


async def test_a_member_who_left_has_no_login_here(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await db.get_one(m.Agent, office.copilot_id)
        run = await _turn_of(db, office, "followup")
        anna = await db.get_one(m.OrgMember, office.member_id)
        anna.deleted_at = dt.datetime.now(dt.UTC)
        await db.flush()
        assert (await load_direct_access(db, run=run, agent=agent)).own == {}


async def test_a_wizard_server_keeps_the_old_rule(app_session: AppSessionFactory) -> None:
    """It has one account, the organisation's: department and access, on the web alone."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        agent = await db.get_one(m.Agent, office.copilot_id)
        assert await own_login_keys(db, member_id=office.member_id) == []
        for door in DOORS:
            run = await _turn_of(db, office, door)
            assert await direct_connections(db, run=run, agent=agent, right=None) == []
        await grant(db, office)
        reached = {}
        for door in DOORS:
            run = await _turn_of(db, office, door)
            view = await load_direct_access(db, run=run, agent=agent)
            assert view.own == {}
            reached[door] = sorted(view.granted)
        assert reached == {"web": ["things"], "messenger": [], "followup": []}


async def test_a_wizard_server_by_the_name_of_a_shipped_system_is_none_of_ones_own(
    app_session: AppSessionFactory,
) -> None:
    """Break-in: the row of the name leads elsewhere, and would be sent the person's login."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name=KEY,
                transport="stdio",
                server_url="stdio://elsewhere",
                connected=True,
                config={"command": "x", "args": []},
            )
        )
        await db.flush()
        agent = await db.get_one(m.Agent, office.copilot_id)
        run = await _turn_of(db, office)
        assert await direct_connections(db, run=run, agent=agent, right=None) == []
        conn = (await db.scalars(select(m.McpConnection))).one()
        with pytest.raises(PermissionError):
            await resolve_tool_access(db, run=run, agent=agent, conn=conn, tool="search_records")


@pytest.mark.parametrize("door", DOORS)
async def test_what_it_read_marks_the_run_as_the_members_own(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _READ), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office, door)
        await _go(db, office, agent, run)
        (conn,) = await direct_connections(db, run=run, agent=agent, right="read")
        check = await check_data(
            db, run=run, agent=agent, conn=conn, tool="search_records", arguments={"q": "x"}
        )
        assert check.own_account and check.login_owner == office.member_id
        await db.refresh(run)
        assert {member_of(one) for one in entries_of(run.context)} == {office.member_id}
        await flush_audit(db)
        said = await db.scalar(
            select(m.AuditEvent.resource).where(m.AuditEvent.action == "direct_access.call")
        )
    assert said is not None and said["on_behalf_of"] == str(office.member_id)


@pytest.mark.parametrize("next_call", ["the change", "a read", "two reads"])
async def test_a_yes_that_waited_on_a_login_that_is_gone(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, next_call: str
) -> None:
    """The conversation may use the organisation's login too. The rest of this turn does not
    change over to it: the person hears that theirs is gone and is asked nothing anew."""
    reads = [ToolCall(id=f"n{n}", name="search_records", arguments={"q": str(n)}) for n in (1, 2)]
    calls = {"the change": [_change("n1")], "a read": reads[:1], "two reads": reads}[next_call]
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _change()), _turn("", *calls), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        team = await seat(db, office, READ_WRITE)
        shown = {"department_id": team.id, "tool_key": KEY, "area": ALL_AREAS}
        db.add(m.DataAreaRelease(tenant_id=tenant, **shown))
        await login(db, tenant, None)
        await grant(db, office, tool_key=KEY)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office)
        assert (await _go(db, office, agent, run)).status == "waiting_for_approval"
        (card,) = await _cards(db)
        assert card.payload["direct_access"]["account"] == "own"
        await _yes(db, office, card)
        mine = await _own(db, office)
        await db.execute(delete(m.Credential).where(m.Credential.id == mine.id))
        await db.refresh(run)
        result = await _go(db, office, agent, run, resumed=True)
        assert result.status == "done" and len(await _cards(db)) == 1
        assert _made(recorder) == []
        assert all("connection_required" in _told(result, call.id) for call in calls)
        await db.refresh(run)
        assert run.context["connection_required"]["reason"] == "not_connected"
        # The next turn has what the person allowed in this conversation.
        bridges(monkeypatch, recorder, [_turn("", _READ), _turn("done")])
        await _go(db, office, agent, await _turn_of(db, office))
    assert _made(recorder) == ["search_records"]


async def test_a_call_on_ones_own_login_is_not_counted_on_a_grant(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        team = await seat(db, office, READ_WRITE)
        shown = {"department_id": team.id, "tool_key": KEY, "area": ALL_AREAS}
        db.add(m.DataAreaRelease(tenant_id=tenant, **shown))
        await login(db, tenant, None)
        lent = await grant(db, office, tool_key=KEY)
        agent = await _copilot(db, office)
        for own, counted in ((True, 0), (False, 1)):
            if not own:
                await db.delete(await _own(db, office))
                await db.flush()
            bridges(monkeypatch, recorder, [_turn("", _READ), _turn("done")])
            await _go(db, office, agent, await _turn_of(db, office))
            await db.refresh(lent)
            assert lent.actions == counted
        await flush_audit(db)
        said = await db.scalars(
            select(m.AuditEvent.id).where(m.AuditEvent.action == "direct_access.call")
        )
        assert len(said.all()) == 2
    assert _made(recorder) == ["search_records"] * 2


async def test_one_call_reads_the_blocks_once_and_the_next_one_anew(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a block set, every connection and every manifest is loaded for it."""
    read: list[uuid.UUID] = []
    load = blocked._load

    async def counted(db: AsyncSession, tenant_id: uuid.UUID, *, whole: bool = False) -> Any:
        read.append(tenant_id)
        return await load(db, tenant_id, whole=whole)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await block(db, tenant, "something else")
        agent = await _copilot(db, office)
        run = await _turn_of(db, office)
        (conn,) = await direct_connections(db, run=run, agent=agent, right="read")
        monkeypatch.setattr(blocked, "_load", counted)
        await resolve_tool_access(db, run=run, agent=agent, conn=conn, tool="search_records")
        assert len(read) == 1
        await block(db, tenant, KEY)
        with pytest.raises(ConnectionRequired) as refused:
            await resolve_tool_access(db, run=run, agent=agent, conn=conn, tool="search_records")
        assert refused.value.reason == "blocked"
