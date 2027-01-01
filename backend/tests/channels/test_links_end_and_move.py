"""An account belongs to whoever linked it last, a link ends with its member, and the
audit log says who linked, lost or ended one -- never which account it was."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.auth.provider import get_identity_provider
from oc8.channels.binding import issue_code, resolve
from oc8.channels.dispatch import process_inbound
from oc8.channels.notice import ChannelLink
from oc8.copilot.profile import offboard_member
from oc8.notifications import service
from oc8.workspace.members import delete_member
from tests.channels.linking import sign_in
from tests.channels.test_webhook import CHANNEL, FakeChannel, _http
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

PHONE = "phone-4711"
CONNECTED = "Connected. Approvals will arrive here from now on."


async def _member(app_session: AppSessionFactory, tenant: uuid.UUID, name: str) -> m.OrgMember:
    async with app_session(tenant) as db:
        member = sign_in(
            m.OrgMember(
                tenant_id=tenant, subject=name, display_name=name, subject_uuid=uuid.uuid4()
            )
        )
        db.add(member)
        await db.flush()
        return member


async def _code(app_session: AppSessionFactory, member: m.OrgMember) -> str:
    async with app_session(member.tenant_id) as db:
        row = await issue_code(
            db,
            tenant_id=member.tenant_id,
            user_id=member.subject_uuid,
            channel=CHANNEL,
            member_id=member.id,
        )
        return str(row.code)


async def _sends(
    app_session: AppSessionFactory, tenant: uuid.UUID, code: str, account: str = PHONE
) -> list[str]:
    """The code is written to the bot from the account; what the bot answers."""
    channel = FakeChannel(parsed=ChannelLink(code=code, external_id=account, direct=True))
    async with app_session(tenant) as db:
        await process_inbound(db, channel, tenant_id=tenant, channel=CHANNEL, update={})
    return [text for _, text in channel.said]


async def _links(app_session: AppSessionFactory, member: m.OrgMember, account: str = PHONE) -> None:
    code = await _code(app_session, member)
    assert await _sends(app_session, member.tenant_id, code, account) == [CONNECTED]


async def _holder(
    app_session: AppSessionFactory, tenant: uuid.UUID, account: str = PHONE
) -> uuid.UUID | None:
    async with app_session(tenant) as db:
        row = await resolve(db, tenant_id=tenant, channel=CHANNEL, external_id=account)
        return row.member_id if row is not None else None


async def _audited(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AuditEvent]:
    async with app_session(tenant) as db:
        return list(
            await db.scalars(
                select(m.AuditEvent)
                .where(m.AuditEvent.action.like("channel.link%"))
                .order_by(m.AuditEvent.seq)
            )
        )


async def _notices(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.MemberNotification]:
    if service._background_tasks:
        await asyncio.gather(*service._background_tasks)
    async with app_session(tenant) as db:
        return list(await db.scalars(select(m.MemberNotification)))


async def test_the_new_link_wins_and_its_former_holder_is_told_in_oc8(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna, carl = [await _member(app_session, tenant, name) for name in ("Anna", "Carl")]
    await _links(app_session, anna)
    await _links(app_session, carl)
    assert await _holder(app_session, tenant) == carl.id

    [notice] = await _notices(app_session, tenant)
    assert (notice.member_id, notice.kind) == (anna.id, "messenger.link_ended")
    said = json.dumps([notice.title, notice.body, notice.link])
    assert "Carl" not in said and PHONE not in said


async def test_linking_and_taking_over_are_audited_without_the_account(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna, carl = [await _member(app_session, tenant, name) for name in ("Anna", "Carl")]
    await _links(app_session, anna)
    await _links(app_session, carl)
    events = await _audited(app_session, tenant)
    assert [(e.action, e.actor_id, e.resource["member_id"]) for e in events] == [
        ("channel.linked", anna.id, str(anna.id)),
        ("channel.link_taken_over", carl.id, str(anna.id)),
        ("channel.linked", carl.id, str(carl.id)),
    ]
    assert all(e.resource["channel"] == CHANNEL for e in events)
    assert PHONE not in json.dumps([[e.resource, e.reason] for e in events])


async def test_the_same_person_links_the_same_account_again(app_session: AppSessionFactory) -> None:
    """Often enough that the order the rows are written in would show."""
    tenant = uuid.uuid4()
    anna = await _member(app_session, tenant, "Anna")
    for _ in range(6):
        await _links(app_session, anna)
    assert await _holder(app_session, tenant) == anna.id
    assert await _notices(app_session, tenant) == []


async def test_two_who_link_one_account_at_once_leave_one_link(
    app_session: AppSessionFactory,
) -> None:
    for _ in range(5):
        tenant = uuid.uuid4()
        people = [await _member(app_session, tenant, name) for name in ("Anna", "Carl", "Eve")]
        codes = [await _code(app_session, one) for one in people]
        said = await asyncio.gather(*(_sends(app_session, tenant, code) for code in codes))
        assert said == [[CONNECTED]] * 3
        assert await _holder(app_session, tenant) in {one.id for one in people}
        assert len(await _notices(app_session, tenant)) == 2


async def test_one_person_who_links_two_accounts_at_once_keeps_one(
    app_session: AppSessionFactory,
) -> None:
    for _ in range(5):
        tenant = uuid.uuid4()
        anna = await _member(app_session, tenant, "Anna")
        codes = [await _code(app_session, anna) for _ in range(2)]
        # A new code ends the one before. Two that were asked for at once do not.
        async with app_session(tenant) as db:
            await db.execute(update(m.ApprovalChannelBinding).values(revoked_at=None))
        await asyncio.gather(
            *(_sends(app_session, tenant, code, f"phone-{n}") for n, code in enumerate(codes))
        )
        held = [await _holder(app_session, tenant, f"phone-{n}") for n in range(2)]
        assert sorted(held, key=str) == sorted([None, anna.id], key=str)


async def test_one_code_sent_from_two_accounts_at_once_links_one(
    app_session: AppSessionFactory,
) -> None:
    for _ in range(5):
        tenant = uuid.uuid4()
        anna = await _member(app_session, tenant, "Anna")
        code = await _code(app_session, anna)
        said = await asyncio.gather(
            *(_sends(app_session, tenant, code, f"phone-{n}") for n in range(2))
        )
        assert sorted(said) == [[CONNECTED], ["This code is not valid."]]


async def test_an_account_linked_in_another_organisation_stays_linked_there(
    app_session: AppSessionFactory,
) -> None:
    here, there = uuid.uuid4(), uuid.uuid4()
    anna, eve = await _member(app_session, here, "Anna"), await _member(app_session, there, "Eve")
    await _links(app_session, eve)
    await _links(app_session, anna)
    assert await _holder(app_session, here) == anna.id
    assert await _holder(app_session, there) == eve.id
    assert await _notices(app_session, there) == []


async def test_removing_a_member_ends_their_links_and_their_open_codes(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna, carl = [await _member(app_session, tenant, name) for name in ("Anna", "Carl")]
    await _links(app_session, anna)
    await _links(app_session, carl, "phone-2")
    code = await _code(app_session, anna)
    token = get_identity_provider().mint(tenant_id=tenant, subject="boss", role="org_admin")
    headers = {"Authorization": f"Bearer {token}"}
    async with _http() as http:
        r = await http.delete(f"/api/v1/members/{anna.id}", headers=headers)
        assert r.status_code == 204, r.text
    assert await _holder(app_session, tenant) is None
    assert await _holder(app_session, tenant, "phone-2") == carl.id
    assert await _sends(app_session, tenant, code, "phone-3") == ["This code is not valid."]

    ended = [e for e in await _audited(app_session, tenant) if e.action == "channel.link_ended"]
    assert [e.resource["member_id"] for e in ended] == [str(anna.id)]


async def test_a_code_of_a_member_who_is_gone_links_nothing(app_session: AppSessionFactory) -> None:
    """Whatever came first, the removal or the code."""
    from oc8.workspace.members import delete_member

    tenant = uuid.uuid4()
    anna = await _member(app_session, tenant, "Anna")
    code = await _code(app_session, anna)
    async with app_session(tenant) as db:
        await delete_member(db, tenant_id=tenant, member_id=anna.id)
    assert await _sends(app_session, tenant, code) == ["This code is not valid."]
    assert await _holder(app_session, tenant) is None


async def test_ending_a_link_is_audited_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    anna = await _member(app_session, tenant, "Anna")
    await _links(app_session, anna)
    async with app_session(tenant) as db:
        row: Any = await resolve(db, tenant_id=tenant, channel=CHANNEL, external_id=PHONE)
    token = get_identity_provider().mint(tenant_id=tenant, subject="boss", role="org_admin")
    headers = {"Authorization": f"Bearer {token}"}
    async with _http() as http:
        for _ in range(2):
            r = await http.delete(f"/api/v1/channels/bindings/{row.id}", headers=headers)
            assert r.status_code == 204, r.text
    assert await _holder(app_session, tenant) is None
    [ended] = [e for e in await _audited(app_session, tenant) if e.action == "channel.link_ended"]
    assert ended.resource["member_id"] == str(anna.id) and ended.responsible_id == "boss"
    assert PHONE not in json.dumps(ended.resource)


async def test_a_code_sent_while_its_member_is_being_removed_links_nothing(
    app_session: AppSessionFactory,
) -> None:
    """The removal is not committed yet: linking waits for it."""
    tenant = uuid.uuid4()
    anna = await _member(app_session, tenant, "Anna")
    code = await _code(app_session, anna)
    async with app_session(tenant) as db:
        await delete_member(db, tenant_id=tenant, member_id=anna.id)
        await offboard_member(db, tenant_id=tenant, member_id=anna.id)
        answer = asyncio.create_task(_sends(app_session, tenant, code))
        await asyncio.sleep(0.4)
        assert not answer.done()
    assert await asyncio.wait_for(answer, 20) == ["This code is not valid."]
    assert await _holder(app_session, tenant) is None
