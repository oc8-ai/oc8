"""Notices and approvals reach a member on one messenger: the one they chose, else the one
they last wrote from. The channels are invented ones."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.approvals import raise_approval
from oc8.approvals.service import expire_approval
from oc8.authz.permissions import COPILOT_USE
from oc8.authz.scope import subject_uuid_for
from oc8.channels import ChannelCapabilities
from oc8.channels.base import ApprovalChannel
from oc8.channels.binding import account_of, channel_for, issue_code
from oc8.channels.dispatch import process_inbound
from oc8.channels.notice import ApprovalNotice, ChannelDecision, ChannelFreeText, ChannelLink
from oc8.notifications import delivery
from oc8.runtime.queue import RunQueue
from tests.channels.linking import mark_of
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

ONE, TWO = "zz_unknown", "zz_other"
T0 = dt.datetime(2026, 1, 1, 12, tzinfo=dt.UTC)


@dataclass
class _Channel:
    name: str
    down: bool = False
    no_handle: bool = False
    parsed: Any = None
    group: bool = False
    delivered: list[str] = field(default_factory=list)
    withdrawn: list[tuple[str, str | None]] = field(default_factory=list)
    said: list[str] = field(default_factory=list)

    def is_direct(self, external_id: str) -> bool:
        return not self.group

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(max_classification="confidential")

    def parse_inbound(self, update: Any) -> Any:
        return self.parsed

    async def deliver(self, notice: ApprovalNotice, *, external_id: str) -> str | None:
        if self.down:
            raise RuntimeError("the messenger is down")
        self.delivered.append(external_id)
        return None if self.no_handle else f"msg-{external_id}"

    async def withdraw(
        self, notice: ApprovalNotice, *, external_id: str, handle: str | None, outcome: str
    ) -> None:
        self.withdrawn.append((external_id, handle))

    async def say(self, external_id: str, text: str) -> None:
        if self.down:
            raise RuntimeError("the messenger is down")
        self.said.append(text)


@dataclass
class _Office:
    tenant: uuid.UUID
    member: uuid.UUID
    channels: dict[str, _Channel]


@pytest.fixture
async def office(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> _Office:
    """Anna, who decides everywhere and may talk to Oscar, with an account on each channel.
    She last wrote from the second."""
    tenant = uuid.uuid4()
    channels = {name: _Channel(name) for name in (ONE, TWO)}

    async def _channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return channels

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", _channels)
    runs = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: runs)
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        role = m.Role(tenant_id=tenant, name="Eigene", builtin=False, kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=tenant, role_id=role.id, permission=COPILOT_USE))
        anna = m.OrgMember(
            tenant_id=tenant,
            subject="anna",
            subject_uuid=subject_uuid_for("anna"),
            all_departments=True,
            role_id=role.id,
        )
        db.add(anna)
        await db.flush()
        for name, used in ((ONE, T0), (TWO, T0 + dt.timedelta(hours=1))):
            db.add(
                m.ApprovalChannelBinding(
                    tenant_id=tenant,
                    channel=name,
                    user_id=anna.subject_uuid,
                    member_id=anna.id,
                    external_id=f"anna-{name}",
                    last_used_at=used,
                )
            )
    return _Office(tenant, anna.id, channels)


async def _choose(app_session: AppSessionFactory, o: _Office, channel: str | None) -> None:
    from oc8.copilot.profile import get_or_create_profile

    async with app_session(o.tenant) as db:
        profile = await get_or_create_profile(db, tenant_id=o.tenant, member_id=o.member)
        profile.channel = channel


async def _card(app_session: AppSessionFactory, o: _Office) -> uuid.UUID:
    async with app_session(o.tenant) as db:
        department = m.Department(tenant_id=o.tenant, name="Vertrieb")
        db.add(department)
        await db.flush()
        agent = m.Agent(tenant_id=o.tenant, department_id=department.id, name="Ada")
        db.add(agent)
        await db.flush()
        card = await raise_approval(
            db,
            tenant_id=o.tenant,
            agent_id=agent.id,
            action_type="tool_send",
            title="Angebot",
            detail="x",
        )
        return card.id


async def _close(app_session: AppSessionFactory, o: _Office, card_id: uuid.UUID) -> None:
    async with app_session(o.tenant) as db:
        await expire_approval(db, await db.get_one(m.ApprovalRequest, card_id))


async def _notice(o: _Office) -> None:
    await delivery.deliver(
        tenant_id=o.tenant,
        member_ids=[o.member],
        kind="board.available",
        title=("a", "a"),
        body=("b", "b"),
        link="/x",
        classification="internal",
    )


async def _used(app_session: AppSessionFactory, o: _Office, channel: str) -> dt.datetime | None:
    async with app_session(o.tenant) as db:
        return await db.scalar(
            select(m.ApprovalChannelBinding.last_used_at).where(
                m.ApprovalChannelBinding.channel == channel,
                m.ApprovalChannelBinding.member_id == o.member,
            )
        )


async def _goes_to(app_session: AppSessionFactory, o: _Office) -> str | None:
    async with app_session(o.tenant) as db:
        link = await channel_for(db, tenant_id=o.tenant, member_id=o.member, reaches=None)
        return link.channel if link is not None else None


async def _end(app_session: AppSessionFactory, o: _Office, channel: str) -> None:
    async with app_session(o.tenant) as db:
        await db.execute(
            update(m.ApprovalChannelBinding)
            .where(m.ApprovalChannelBinding.channel == channel)
            .values(revoked_at=dt.datetime.now(dt.UTC))
        )


@pytest.mark.parametrize(("chosen", "to"), [(None, TWO), (ONE, ONE), (TWO, TWO)])
async def test_two_channels_get_one_message(
    app_session: AppSessionFactory, office: _Office, chosen: str | None, to: str
) -> None:
    await _choose(app_session, office, chosen)
    await _card(app_session, office)
    await _notice(office)
    assert {n: (c.delivered, len(c.said)) for n, c in office.channels.items()} == {
        n: ([f"anna-{n}"], 1) if n == to else ([], 0) for n in (ONE, TWO)
    }


async def test_a_dead_chosen_link_falls_back_to_the_last_used(
    app_session: AppSessionFactory, office: _Office
) -> None:
    await _choose(app_session, office, ONE)
    assert await _goes_to(app_session, office) == ONE
    await _end(app_session, office, ONE)
    assert await _goes_to(app_session, office) == TWO
    await _notice(office)
    assert (len(office.channels[ONE].said), len(office.channels[TWO].said)) == (0, 1)
    await _end(app_session, office, TWO)
    assert await _goes_to(app_session, office) is None


@pytest.mark.parametrize("why", ["switched off", "a group"])
async def test_a_chosen_link_nothing_can_be_sent_to_is_passed_over(
    app_session: AppSessionFactory, office: _Office, why: str
) -> None:
    await _choose(app_session, office, ONE)
    one = office.channels[ONE]
    if why == "switched off":
        del office.channels[ONE]
    one.group = why == "a group"
    await _card(app_session, office)
    await _notice(office)
    assert (one.delivered, one.said) == ([], [])
    assert (len(office.channels[TWO].delivered), len(office.channels[TWO].said)) == (1, 1)


async def test_a_messenger_that_is_down_is_not_replaced_by_another(
    app_session: AppSessionFactory, office: _Office
) -> None:
    await _choose(app_session, office, ONE)
    office.channels[ONE].down = True
    await _card(app_session, office)
    await _notice(office)
    assert (office.channels[TWO].delivered, office.channels[TWO].said) == ([], [])


async def test_links_never_used_give_the_one_linked_last(
    app_session: AppSessionFactory, office: _Office
) -> None:
    async with app_session(office.tenant) as db:
        for name, linked in ((ONE, T0 + dt.timedelta(days=1)), (TWO, T0)):
            await db.execute(
                update(m.ApprovalChannelBinding)
                .where(m.ApprovalChannelBinding.channel == name)
                .values(last_used_at=None, updated_at=linked)
            )
    assert await _goes_to(app_session, office) == ONE


async def test_a_removed_member_and_another_organisation_have_no_channel(
    app_session: AppSessionFactory, office: _Office
) -> None:
    async with app_session(office.tenant) as db:
        nobody = await channel_for(
            db, tenant_id=uuid.uuid4(), member_id=office.member, reaches=None
        )
        assert nobody is None
        (await db.get_one(m.OrgMember, office.member)).deleted_at = dt.datetime.now(dt.UTC)
        await db.flush()
        gone = await channel_for(db, tenant_id=office.tenant, member_id=office.member, reaches=None)
        assert gone is None


# ---- Closing a card ----


async def test_a_card_is_closed_where_it_was_sent_not_where_the_next_would_go(
    app_session: AppSessionFactory, office: _Office
) -> None:
    await _choose(app_session, office, ONE)
    card = await _card(app_session, office)
    await _choose(app_session, office, TWO)
    await _close(app_session, office, card)
    assert office.channels[ONE].withdrawn == [(f"anna-{ONE}", f"msg-anna-{ONE}")]
    assert office.channels[TWO].withdrawn == []


async def test_a_card_on_a_channel_that_gives_no_handle_is_closed_there_too(
    app_session: AppSessionFactory, office: _Office
) -> None:
    office.channels[TWO].no_handle = True
    card = await _card(app_session, office)
    await _choose(app_session, office, ONE)
    await _close(app_session, office, card)
    assert office.channels[TWO].withdrawn == [(f"anna-{TWO}", None)]
    assert office.channels[ONE].withdrawn == []


async def test_a_card_that_may_have_arrived_is_closed_there(
    app_session: AppSessionFactory, office: _Office
) -> None:
    """An error on delivery does not say that nothing arrived. No other channel is told."""
    office.channels[TWO].down = True
    card = await _card(app_session, office)
    await _close(app_session, office, card)
    assert office.channels[TWO].withdrawn == [(f"anna-{TWO}", None)]
    assert office.channels[ONE].withdrawn == []


async def test_a_card_raised_without_any_channel_is_closed_nowhere(
    app_session: AppSessionFactory, office: _Office
) -> None:
    """Also when a messenger is switched on before it is decided."""
    later = dict(office.channels)
    office.channels.clear()
    card = await _card(app_session, office)
    office.channels.update(later)
    await _close(app_session, office, card)
    assert [c.withdrawn for c in office.channels.values()] == [[], []]


async def test_a_card_without_a_record_of_where_it_went_is_closed_everywhere(
    app_session: AppSessionFactory, office: _Office
) -> None:
    """One from before the record named accounts without a handle."""
    card = await _card(app_session, office)
    async with app_session(office.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        row.payload = {k: v for k, v in row.payload.items() if k != "channel_handles"}
    await _close(app_session, office, card)
    assert [len(c.withdrawn) for c in office.channels.values()] == [1, 1]


# ---- What counts as using a link ----


async def _writes(
    app_session: AppSessionFactory, o: _Office, channel: str, parsed: Any
) -> list[str]:
    impl = o.channels[channel]
    impl.parsed = parsed
    impl.said.clear()
    async with app_session(o.tenant) as db:
        await process_inbound(
            db, cast(ApprovalChannel, impl), tenant_id=o.tenant, channel=channel, update={}
        )
    return impl.said


async def test_an_accepted_message_makes_its_channel_the_last_used(
    app_session: AppSessionFactory, office: _Office
) -> None:
    before = dt.datetime.now(dt.UTC)
    text = ChannelFreeText(text="Hallo", external_id=f"anna-{ONE}", direct=True)
    await _writes(app_session, office, ONE, text)
    used = await _used(app_session, office, ONE)
    assert used is not None and used >= before
    assert await _goes_to(app_session, office) == ONE


async def test_an_accepted_tap_makes_its_channel_the_last_used(
    app_session: AppSessionFactory, office: _Office
) -> None:
    card = await _card(app_session, office)
    async with app_session(office.tenant) as db:
        mark = await mark_of(db, card)
    tap = ChannelDecision(
        approval_id=card, verdict="approve", external_id=f"anna-{ONE}", direct=True, mark=mark
    )
    assert await _writes(app_session, office, ONE, tap) == ["Recorded: approved."]
    assert await _goes_to(app_session, office) == ONE


@pytest.mark.parametrize("kind", ["text", "unknown card", "answered card"])
async def test_a_refused_one_does_not(
    app_session: AppSessionFactory, office: _Office, kind: str
) -> None:
    card = uuid.uuid4()
    if kind == "answered card":
        card = await _card(app_session, office)
        await _close(app_session, office, card)
    async with app_session(office.tenant) as db:
        if kind == "text":
            (await db.get_one(m.OrgMember, office.member)).role_id = None
    sender = f"anna-{ONE}"
    parsed = (
        ChannelFreeText(text="Hallo", external_id=sender, direct=True)
        if kind == "text"
        else ChannelDecision(approval_id=card, verdict="approve", external_id=sender, direct=True)
    )
    assert len(await _writes(app_session, office, ONE, parsed)) == 1
    assert await _used(app_session, office, ONE) == T0


async def test_a_message_waits_for_nobody_who_holds_the_link(
    app_session: AppSessionFactory, office: _Office
) -> None:
    text = ChannelFreeText(text="Hallo", external_id=f"anna-{ONE}", direct=True)
    async with app_session(office.tenant) as db:
        await db.execute(
            select(m.ApprovalChannelBinding)
            .where(m.ApprovalChannelBinding.channel == ONE)
            .with_for_update()
        )
        said = await asyncio.wait_for(_writes(app_session, office, ONE, text), 20)
    assert len(said) == 1
    assert await _used(app_session, office, ONE) == T0


async def test_a_message_is_answered_before_its_use_is_noted_and_whatever_becomes_of_that(
    app_session: AppSessionFactory, office: _Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    said_by_then: list[int] = []

    async def _fails(*_a: Any, **_k: Any) -> None:
        said_by_then.append(len(office.channels[ONE].said))
        raise RuntimeError("no database")

    monkeypatch.setattr("oc8.channels.binding.note_use", _fails)
    text = ChannelFreeText(text="Hallo", external_id=f"anna-{ONE}", direct=True)
    await _writes(app_session, office, ONE, text)
    assert said_by_then == [1]
    async with app_session(office.tenant) as db:
        assert await db.scalar(select(m.AgentRun.id).where(m.AgentRun.source == "chat"))


async def _links_anew(app_session: AppSessionFactory, o: _Office) -> str:
    """Anna links another account on the first channel; what the bot says."""
    async with app_session(o.tenant) as db:
        row = await issue_code(
            db,
            tenant_id=o.tenant,
            user_id=subject_uuid_for("anna"),
            channel=ONE,
            member_id=o.member,
        )
        code = str(row.code)
    link = ChannelLink(code=code, external_id="anna-new", direct=True)
    (said,) = await _writes(app_session, o, ONE, link)
    return said


async def test_a_new_link_is_told_where_the_cards_really_go(
    app_session: AppSessionFactory, office: _Office
) -> None:
    """The messenger she chose is switched off, so they come here."""
    await _choose(app_session, office, TWO)
    del office.channels[TWO]
    assert "will arrive here" in await _links_anew(app_session, office)
    await _card(app_session, office)
    assert office.channels[ONE].delivered == ["anna-new"]


@pytest.mark.parametrize("chosen", [None, TWO])
async def test_a_new_link_is_the_last_used_and_changes_no_choice(
    app_session: AppSessionFactory, office: _Office, chosen: str | None
) -> None:
    await _choose(app_session, office, chosen)
    said = await _links_anew(app_session, office)
    assert await _goes_to(app_session, office) == (chosen or ONE)
    assert ("will arrive here" in said) == (chosen is None)
    assert (TWO in said) == (chosen is not None), "and which one they go to instead"
    # An answer goes back to where the question came from, whatever was chosen.
    async with app_session(office.tenant) as db:
        asked = {"tenant_id": office.tenant, "member_id": office.member}
        assert await account_of(db, channel=ONE, **asked) == "anna-new"
        assert await account_of(db, channel=TWO, **asked) == f"anna-{TWO}"
