"""The main conversation (`oc8.chat.main`): one for each member, never deleted while they are
here, and what they allow in it ends by itself."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.approvals import decide_approval, member_direct_access_cards
from oc8.auth import get_identity_provider
from oc8.auth.principal import Principal
from oc8.authz.scope import HumanActor, scope_for_principal
from oc8.chat.main import MAIN_GRANT_TTL, MainSessionKept, MemberGone, get_or_create_main_session
from oc8.chat.service import (
    _title_seed,
    delete_session,
    list_sessions,
    rename_session,
    send_message,
)
from oc8.connections.direct_access import (
    active_grant,
    active_grants,
    load_direct_access,
    note_direct_action,
)
from oc8.copilot.direct_access import direct_access_block
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.copilot.direct_access_helpers import (
    DirectOffice,
    approved_offer,
    chat_run,
    direct_office,
    grant,
)
from tests.copilot.helpers import copilot_seat

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


def _h(tenant: uuid.UUID, subject: str, role: str = "member") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


async def _main(db: AsyncSession, office: DirectOffice) -> m.ChatSession:
    return await get_or_create_main_session(
        db, tenant_id=office.tenant, member_id=office.member_id, assistant_id=office.copilot_id
    )


# --- one for each member -----------------------------------------------------------------


async def test_web_and_messenger_first_at_once_make_one(app_session: AppSessionFactory) -> None:
    """Two transactions, neither of which sees the other's row when it looks."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
    first_wrote, second_waits = asyncio.Event(), asyncio.Event()

    async def web() -> uuid.UUID:
        async with app_session(tenant) as db:
            row = await _main(db, office)
            first_wrote.set()
            await second_waits.wait()
            # Long enough for the second to stand at the index.
            await asyncio.sleep(0.3)
            return row.id

    async def messenger() -> uuid.UUID:
        async with app_session(tenant) as db:
            await first_wrote.wait()
            second_waits.set()
            row = await _main(db, office)
            # Its transaction, and the tenant bound to it, survived the lost race.
            assert await db.get(m.OrgMember, office.member_id) is not None
            return row.id

    one, other = await asyncio.gather(web(), messenger())
    assert one == other
    async with app_session(tenant) as db:
        count = await db.scalar(
            select(func.count()).select_from(m.ChatSession).where(m.ChatSession.main.is_(True))
        )
    assert count == 1


async def test_it_starts_empty_and_no_old_chat_becomes_it(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await _main(db, office)
        assert row.id != office.session_id
        assert (row.main, row.kind, row.temporary) == (True, "chat", False)
        assert row.last_message_at is None and row.task_id is None
        assert (await _main(db, office)).id == row.id
        old = await db.get(m.ChatSession, office.session_id)
        assert old is not None and old.main is False


async def test_a_message_does_not_name_it(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await _main(db, office)
        assert await _title_seed(db, row, [], "Where is my parcel?") is None


async def test_it_follows_the_tenants_assistant(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await _main(db, office)
        row.task_id = office.task_id
        old = await db.get(m.Agent, office.copilot_id)
        assert old is not None
        old.deleted_at = dt.datetime.now(dt.UTC)
        old.is_tenant_assistant = False
        await db.flush()
        new = await get_or_create_assistant(db, tenant_id=tenant)
        assert new.id != office.copilot_id
        again = await get_or_create_main_session(
            db, tenant_id=tenant, member_id=office.member_id, assistant_id=new.id
        )
        assert (again.id, again.agent_id) == (row.id, new.id)
        # The next message opens a task of the new one.
        assert again.task_id is None


async def test_the_route_answers_with_the_same_one_and_the_list_has_it_first(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with _client() as c:
        r = await c.get("/api/v1/copilot/main-session", headers=_h(tenant, "anna"))
        assert r.status_code == 200, r.text
        main = r.json()
        assert main["main"] is True and main["temporary"] is False
        again = await c.get("/api/v1/copilot/main-session", headers=_h(tenant, "anna"))
        assert again.json()["id"] == main["id"]
        for pinned in (False, True):
            made = await c.post(
                "/api/v1/chat/sessions",
                json={"agentId": main["agentId"]},
                headers=_h(tenant, "anna"),
            )
            assert made.status_code == 201 and made.json()["main"] is False
            if pinned:
                put = await c.put(
                    f"/api/v1/chat/sessions/{made.json()['id']}/pinned",
                    json={"pinned": True},
                    headers=_h(tenant, "anna"),
                )
                assert put.status_code == 200, put.text
        listed = (await c.get("/api/v1/chat/sessions", headers=_h(tenant, "anna"))).json()
        assert [s["main"] for s in listed] == [True, False, False]


async def test_the_messengers_latest_chat_stays_by_recency(app_session: AppSessionFactory) -> None:
    """The main conversation is first in the person's own list only."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await _main(db, office)
        used = await db.get(m.ChatSession, office.session_id)
        assert used is not None
        used.last_message_at = dt.datetime.now(dt.UTC)
        await db.flush()
        rows = await list_sessions(db, tenant_id=tenant, member_id=office.member_id)
        assert rows[0].id == office.session_id


# --- it stays, and it is theirs alone ----------------------------------------------------


@pytest.mark.parametrize("role", ["member", "org_admin"])
async def test_the_main_conversation_cannot_be_deleted(
    app_session: AppSessionFactory, role: str
) -> None:
    tenant = uuid.uuid4()
    async with _client() as c:
        mine = (
            await c.get("/api/v1/copilot/main-session", headers=_h(tenant, "anna", role))
        ).json()
        url = f"/api/v1/chat/sessions/{mine['id']}"
        gone = await c.delete(url, headers=_h(tenant, "anna", role))
        assert gone.status_code == 409, gone.text
        named = await c.patch(url, json={"title": "Mine"}, headers=_h(tenant, "anna", role))
        assert named.status_code == 409, named.text
        # Not an administrator's to delete either, nor to learn that it exists.
        other = await c.delete(url, headers=_h(tenant, "boss", "org_admin"))
        assert other.status_code == 404
        still = await c.get(url, headers=_h(tenant, "anna", role))
        assert still.status_code == 200 and still.json()["title"] == mine["title"]


async def test_it_goes_into_no_project_and_is_not_pinned(app_session: AppSessionFactory) -> None:
    """A project's instructions would apply to everything the person ever asks in it."""
    headers = _h(uuid.uuid4(), "anna")
    async with _client() as c:
        mine = (await c.get("/api/v1/copilot/main-session", headers=headers)).json()
        made = await c.post("/api/v1/chat/projects", json={"name": "Offers"}, headers=headers)
        assert made.is_success, made.text
        url = f"/api/v1/chat/sessions/{mine['id']}"
        project = {"projectId": made.json()["id"]}
        moved = await c.put(f"{url}/project", json=project, headers=headers)
        assert moved.status_code == 409, moved.text
        pinned = await c.put(f"{url}/pinned", json={"pinned": True}, headers=headers)
        assert pinned.status_code == 409, pinned.text
        still = (await c.get(url, headers=headers)).json()
        assert not still.get("projectId") and still["pinned"] is False


async def test_the_service_refuses_too(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await _main(db, office)
        await grant(db, office, session_id=row.id)
        with pytest.raises(MainSessionKept):
            await delete_session(db, tenant_id=tenant, session=row)
        with pytest.raises(MainSessionKept):
            await rename_session(db, session=row, title="Mine")
        # Refused before anything of it went.
        assert len(await active_grants(db, session_id=row.id)) == 1


async def test_a_colleague_gets_404_on_it(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with _client() as c:
        mine = (await c.get("/api/v1/copilot/main-session", headers=_h(tenant, "anna"))).json()
        for subject, role in (("tom", "member"), ("boss", "org_admin")):
            who = _h(tenant, subject, role)
            for path in ("", "/messages", "/export?format=md", "/direct-access"):
                r = await c.get(f"/api/v1/chat/sessions/{mine['id']}{path}", headers=who)
                assert r.status_code == 404, (path, r.text)
            sent = await c.post(
                f"/api/v1/chat/sessions/{mine['id']}/messages", json={"message": "hi"}, headers=who
            )
            assert sent.status_code == 404
            theirs = (await c.get("/api/v1/copilot/main-session", headers=who)).json()
            assert theirs["id"] != mine["id"]
            listed = (await c.get("/api/v1/chat/sessions", headers=who)).json()
            assert mine["id"] not in [s["id"] for s in listed]


async def test_offboarding_removes_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the route that removes a member, and only once their logins are revoked at the
    providers: deleting a chat takes the organisation's audit lock, which must not be held
    during a network call."""
    tenant = uuid.uuid4()
    still_there: list[bool] = []

    async def purge(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID) -> int:
        found = await db.scalar(
            select(m.ChatSession.id).where(
                m.ChatSession.member_id == member_id, m.ChatSession.main.is_(True)
            )
        )
        still_there.append(found is not None)
        return 0

    monkeypatch.setattr("oc8.api.v1.members.purge_member_connections", purge)
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await _main(db, office)
        db.add(m.ChatMessage(tenant_id=tenant, session_id=row.id, role="user", content="private"))
        await grant(db, office, session_id=row.id)
        tom = await copilot_seat(db, tenant, "tom@example.com")
        toms = await get_or_create_main_session(
            db, tenant_id=tenant, member_id=tom.member_id, assistant_id=office.copilot_id
        )
    async with _client() as c:
        gone = await c.delete(
            f"/api/v1/members/{office.member_id}", headers=_h(tenant, "boss", "org_admin")
        )
        assert gone.status_code == 204, gone.text
    assert still_there == [True]
    async with app_session(tenant) as db:
        main = await db.scalars(select(m.ChatSession.id).where(m.ChatSession.main.is_(True)))
        assert list(main) == [toms.id]
        words = await db.scalar(
            select(func.count())
            .select_from(m.ChatMessage)
            .where(m.ChatMessage.session_id == row.id)
        )
        assert words == 0
        assert await active_grants(db, session_id=row.id) == []


async def test_none_is_made_for_a_member_who_is_being_removed(
    app_session: AppSessionFactory,
) -> None:
    """Their first request read them before the removal committed: the row would come after
    `delete_main_conversation` looked, and nobody would ever reach it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
    removed, asked = asyncio.Event(), asyncio.Event()

    async def remove() -> None:
        async with app_session(tenant) as db:
            member = await db.get(m.OrgMember, office.member_id)
            assert member is not None
            member.deleted_at = dt.datetime.now(dt.UTC)
            await db.flush()
            removed.set()
            await asked.wait()
            await asyncio.sleep(0.3)

    async def first_visit() -> None:
        async with app_session(tenant) as db:
            await removed.wait()
            asked.set()
            with pytest.raises(MemberGone):
                await _main(db, office)

    await asyncio.gather(remove(), first_visit())


# --- a grant in it has an end ------------------------------------------------------------


async def _anna(db: AsyncSession, office: DirectOffice) -> HumanActor:
    principal = Principal(subject=office.subject, tenant_id=office.tenant, role="member")
    member, scope = await scope_for_principal(db, principal, upsert=True)
    assert member is not None and member.id == office.member_id
    return HumanActor(principal=principal, member=member, scope=scope)


async def _allow(db: AsyncSession, office: DirectOffice, session_id: uuid.UUID) -> uuid.UUID:
    """The person's yes to an offer in that conversation; the card's id."""
    offer = await approved_offer(db, office, status="pending")
    payload = dict(offer.payload)
    payload["direct_access"] = {**payload["direct_access"], "session_id": str(session_id)}
    offer.payload = payload
    await db.flush()
    await decide_approval(
        db, offer, decision="approve", tenant_id=office.tenant, actor=await _anna(db, office)
    )
    return offer.id


async def _end(db: AsyncSession, session_id: uuid.UUID) -> None:
    """Its 24 hours are over."""
    await db.execute(
        update(m.DirectAccessGrant)
        .where(m.DirectAccessGrant.chat_session_id == session_id)
        .values(expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1))
    )


async def test_a_grant_in_it_is_gone_after_24_hours(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await _main(db, office)
        card = await _allow(db, office, row.id)
        (given,) = await active_grants(db, session_id=row.id)
        assert MAIN_GRANT_TTL == dt.timedelta(hours=24)
        assert given.expires_at is not None
        left = given.expires_at - dt.datetime.now(dt.UTC)
        assert dt.timedelta(hours=23, minutes=55) < left <= dt.timedelta(hours=24, minutes=5)
        _msg, run = await send_message(
            db, session=row, tenant_id=tenant, message="find it", originating_operator="anna"
        )
        assert run is not None and run.context["chat_mode"] == "act"
        agent = await db.get(m.Agent, office.copilot_id)
        assert agent is not None
        assert "things" in (await load_direct_access(db, run=run, agent=agent)).granted
        assert card in [
            c.id for c in await member_direct_access_cards(db, member_id=office.member_id)
        ]

        await _end(db, row.id)
        # The run that is under way, and the next one.
        assert (await load_direct_access(db, run=run, agent=agent)).granted == {}
        assert await active_grant(db, session_id=row.id, tool_key="things") is None
        cards = await member_direct_access_cards(db, member_id=office.member_id)
        assert card not in [c.id for c in cards]
        _msg, after = await send_message(
            db, session=row, tenant_id=tenant, message="and now?", originating_operator="anna"
        )
        assert after is not None and "chat_mode" not in after.context


async def test_an_end_reached_within_one_transaction_counts(app_session: AppSessionFactory) -> None:
    """A turn works for minutes in one transaction, whose `now()` stands still."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await grant(db, office)
        started = await db.scalar(select(func.now()))
        assert started is not None
        await asyncio.sleep(0.05)
        row.expires_at = started + dt.timedelta(milliseconds=10)
        await db.flush()
        assert await active_grants(db, session_id=office.session_id) == []


async def test_after_its_end_the_person_can_allow_it_again(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await _main(db, office)
        first = await _allow(db, office, row.id)
        await _end(db, row.id)
        second = await _allow(db, office, row.id)
        (given,) = await active_grants(db, session_id=row.id)
        assert given.approval_id == second != first
        assert given.expires_at is not None and given.expires_at > dt.datetime.now(dt.UTC)
        old = (
            await db.execute(
                select(m.DirectAccessGrant)
                .where(m.DirectAccessGrant.approval_id == first)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        # Closed at the moment it ended, not when somebody noticed.
        assert old.revoked_at == old.expires_at


async def test_one_without_an_end_never_counts_in_it(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """An older version of oc8 answers the offer while two of them run: it writes no end, and
    the row would outlive the update for good."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await _main(db, office)
        old = await grant(db, office, session_id=row.id)
        old.expires_at = None
        await db.flush()
        assert await active_grants(db, session_id=row.id) == []
        assert await active_grant(db, session_id=row.id, tool_key="things") is None
        cards = await member_direct_access_cards(db, member_id=office.member_id)
        assert old.approval_id not in [c.id for c in cards]
        # It does not stand in the way of a new one either.
        card = await _allow(db, office, row.id)
        (given,) = await active_grants(db, session_id=row.id)
        assert given.approval_id == card and given.expires_at is not None


@pytest.mark.parametrize(
    ("main", "days", "stands"),
    [(True, 0.9, True), (True, 1.1, False), (False, 300, True)],
)
async def test_a_no_counts_for_a_day_in_it(
    app_session: AppSessionFactory, main: bool, days: float, stands: bool
) -> None:
    """Elsewhere it counts for as long as the chat is there."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        session_id = (await _main(db, office)).id if main else office.session_id
        offer = await approved_offer(db, office, status="rejected")
        offer.payload = {
            "direct_access": {**offer.payload["direct_access"], "session_id": str(session_id)}
        }
        offer.decided_at = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
        await db.flush()
        agent = await db.get(m.Agent, office.copilot_id)
        assert agent is not None
        run = await chat_run(db, office, extra={"chat_session_id": str(session_id)})
        block = await direct_access_block(db, run=run, agent=agent)
        assert block is not None and ("declined" in block) is stands


@pytest.mark.parametrize(
    ("main", "days", "again"), [(True, 29, False), (True, 31, True), (False, 300, False)]
)
async def test_an_agent_is_suggested_at_most_once_in_30_days_in_it(
    app_session: AppSessionFactory, main: bool, days: int, again: bool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        session_id = (await _main(db, office)).id if main else office.session_id
        then = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
        old = await grant(db, office, session_id=session_id)
        old.granted_at, old.agent_suggested_at, old.actions = then, then, 5
        old.revoked_at = then + dt.timedelta(days=1)
        await db.flush()
        await grant(db, office, session_id=session_id)
        run = await chat_run(db, office, extra={"chat_session_id": str(session_id)})
        said = [
            await note_direct_action(
                db, run=run, tool_key="things", tool="search_records", succeeded=True, own=False
            )
            for _ in range(3)
        ]
        # After the second action, as the first time: those before the last hint are over.
        assert said == [False, again, False]


async def test_a_grant_elsewhere_stays(app_session: AppSessionFactory, redis_url: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await _main(db, office)
        await _allow(db, office, office.session_id)
        (given,) = await active_grants(db, session_id=office.session_id)
        assert given.expires_at is None


async def test_a_card_that_is_open_when_the_grant_ends_can_still_be_answered(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await _main(db, office)
        await _allow(db, office, row.id)
        run = await chat_run(
            db, office, state="waiting_for_approval", extra={"chat_session_id": str(row.id)}
        )
        held = await approved_offer(db, office, status="pending")
        held.action_type = "tool_send"
        info = {**held.payload["direct_access"], "session_id": str(row.id)}
        held.payload = {
            "direct_access": info,
            "run_id": str(run.id),
            "tool": "update_record",
            "arguments": {"id": 7},
        }
        await db.flush()
        await _end(db, row.id)
        mine = await member_direct_access_cards(db, member_id=office.member_id)
        assert held.id in [c.id for c in mine]
        done = await decide_approval(
            db, held, decision="approve", tenant_id=tenant, actor=await _anna(db, office)
        )
        assert done.approval.status == "approved" and done.resumed_run_id == run.id
        # The yes is to the card; it opens no system again.
        assert await active_grants(db, session_id=row.id) == []
