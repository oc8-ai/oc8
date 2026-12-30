"""A person's own web card reaches their own messenger, and nobody else's.

A web card raised on a member's own chat turn (`connections.direct_access.
web_hold`) is that person's card: until now it was announced to their sockets
only, so somebody who started work in a chat and walked away never heard of
it. It carries the agent's name, the host and the URL -- no chat text -- so it
goes to that person's own bound phone. Every other member-owned card (a
direct-access offer, the person's stage of a direct write) carries private
chat text and stays off the messenger.

The world: `anna` and `ben` both hold an approver seat in "Vertrieb" (agent
Nora); `everywhere` stands in every department; `anna` owns a personal
department with agent Pia. All three have bound a phone.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.harness.stages.b_web_access import web_access_verdict
from oc8.approvals import decide_approval, raise_approval
from oc8.auth.principal import Principal
from oc8.authz.permissions import SEAT_APPROVER
from oc8.authz.scope import HumanActor, scope_for_principal
from oc8.channels import ChannelCapabilities
from oc8.channels import binding as binding_mod
from oc8.channels.base import ApprovalChannel
from oc8.channels.dispatch import close_out, decision_from
from oc8.channels.notice import ApprovalNotice
from oc8.connections.direct_access import DirectAccessRun, web_hold
from tests.channels.linking import mark_of
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_CHANNEL = "fake"
_SUBJECTS = ("anna", "ben", "everywhere")


@dataclass(frozen=True)
class _World:
    tenant: uuid.UUID
    members: dict[str, uuid.UUID]
    shared: uuid.UUID
    personal: uuid.UUID
    nora: uuid.UUID
    pia: uuid.UUID


@dataclass
class _FakeChannel:
    channel_id: str = _CHANNEL
    delivered: list[str] = field(default_factory=list)
    notices: list[ApprovalNotice] = field(default_factory=list)
    withdrawn: list[tuple[str, str | None]] = field(default_factory=list)
    ceiling: str = "confidential"

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(
            max_classification=self.ceiling, max_text=4000, returns_mark=True, supports_options=True
        )

    def text_size(self, notice: ApprovalNotice) -> int:
        return len(repr(notice))

    async def deliver(self, notice: ApprovalNotice, *, external_id: str) -> str | None:
        self.delivered.append(external_id)
        self.notices.append(notice)
        return f"msg-{external_id}"

    async def withdraw(
        self, notice: ApprovalNotice, *, external_id: str, handle: str | None, outcome: str
    ) -> None:
        self.withdrawn.append((external_id, handle))


def _subject_uuid(subject: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"oc8:subject:{subject}")


async def _world(app_session: AppSessionFactory) -> _World:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        shared = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
        db.add(shared)
        members: dict[str, m.OrgMember] = {}
        for subject in _SUBJECTS:
            member = m.OrgMember(
                tenant_id=tenant,
                subject=subject,
                subject_uuid=_subject_uuid(subject),
                display_name=subject.title(),
                all_departments=subject == "everywhere",
            )
            db.add(member)
            members[subject] = member
        await db.flush()
        personal = m.Department(
            tenant_id=tenant,
            name="Anna",
            frame={"closed": True},
            kind="personal",
            owner_member_id=members["anna"].id,
        )
        db.add(personal)
        await db.flush()
        seats = [(members["anna"].id, personal.id)] + [
            (members[s].id, shared.id) for s in ("anna", "ben")
        ]
        for member_id, department_id in seats:
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=member_id,
                    department_id=department_id,
                    seat_role=SEAT_APPROVER,
                )
            )
        for subject in _SUBJECTS:
            db.add(
                m.ApprovalChannelBinding(
                    tenant_id=tenant,
                    channel=_CHANNEL,
                    user_id=_subject_uuid(subject),
                    external_id=f"phone-{subject}",
                    member_id=members[subject].id,
                )
            )
        nora = m.Agent(tenant_id=tenant, department_id=shared.id, name="Nora")
        pia = m.Agent(tenant_id=tenant, department_id=personal.id, name="Pia")
        db.add_all([nora, pia])
        await db.flush()
        return _World(
            tenant=tenant,
            members={s: members[s].id for s in _SUBJECTS},
            shared=shared.id,
            personal=personal.id,
            nora=nora.id,
            pia=pia.id,
        )


class _QuietBus:
    async def publish_event(self, *a: Any, **k: Any) -> None:
        return None

    async def publish_member_event(self, *a: Any, **k: Any) -> None:
        return None


def _spy(monkeypatch: pytest.MonkeyPatch) -> _FakeChannel:
    channel = _FakeChannel()
    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: _QuietBus())

    async def _channels(db: Any, *, tenant_id: uuid.UUID) -> dict[str, ApprovalChannel]:
        return {_CHANNEL: cast(ApprovalChannel, channel)}

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", _channels)
    return channel


_PAGE_URL = "https://Example.com/reports/q3?token=s3cret&q=anna+salary#section-2"
_SEARCH = "anna mueller salary negotiation"


async def _raise_web_card(
    app_session: AppSessionFactory,
    w: _World,
    *,
    agent_id: uuid.UUID,
    tool: str = "fetch_url",
    arguments: dict[str, Any] | None = None,
) -> uuid.UUID:
    """The card as the engine raises it on anna's own chat turn: the B
    gate's real verdict, its preview as the card's detail (the engine's
    `decision.reason or gate.preview`), `web_hold`'s terms."""
    args = arguments if arguments is not None else {"url": _PAGE_URL}
    verdict = web_access_verdict(tool, args, approved=frozenset())
    assert verdict is not None and verdict.scope is not None
    async with app_session(w.tenant) as db:
        agent = (await db.execute(select(m.Agent).where(m.Agent.id == agent_id))).scalar_one()
        direct = DirectAccessRun(member_id=w.members["anna"], session_id=uuid.uuid4(), door="web")
        title, extra, kwargs = await web_hold(db, direct=direct, agent=agent, scope=verdict.scope)
        card = await raise_approval(
            db,
            tenant_id=w.tenant,
            agent_id=agent_id,
            action_type="tool_send",
            title=title,
            detail=verdict.preview,
            payload={
                "tool": tool,
                "arguments": args,
                "preview": verdict.preview,
                "scope": verdict.scope,
                "risk_tier": verdict.tier,
                # No run stands behind it here.
                "classification": "internal",
                **extra,
            },
            **kwargs,
        )
        return card.id


async def _actor(db: Any, w: _World, subject: str) -> HumanActor:
    principal = Principal(subject=subject, tenant_id=w.tenant, role="member")
    member, scope = await scope_for_principal(db, principal)
    assert member is not None
    return HumanActor(principal=principal, member=member, scope=scope)


async def _row(app_session: AppSessionFactory, w: _World, card: uuid.UUID) -> m.ApprovalRequest:
    async with app_session(w.tenant) as db:
        return (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.id == card))
        ).scalar_one()


# ------------------------------------------------------------------ who is told


async def test_a_persons_web_card_reaches_their_own_phone_only(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world(app_session)
    channel = _spy(monkeypatch)

    card = await _raise_web_card(app_session, w, agent_id=w.nora)

    # Not ben (an approver in Nora's department), not `everywhere`.
    assert channel.delivered == ["phone-anna"]
    row = await _row(app_session, w, card)
    assert row.department_id is None
    assert row.payload["channel_handles"] == {_CHANNEL: {"phone-anna": "msg-phone-anna"}}
    # The whole address, but for the credential in it, which the card in oc8 keeps: so a yes
    # has to be given there.
    assert "token=s3cret" in row.detail
    (notice,) = channel.notices
    assert notice.title == "Nora wants to open example.com"
    assert {f.label: f.value for f in notice.fields} == {
        "System": "example.com",
        "Tool": "fetch_url",
        "Address": "https://Example.com/reports/q3?token=[redacted]&q=anna+salary#section-2",
    }
    assert "s3cret" not in repr(notice)
    assert notice.classification == "confidential" and not notice.may_approve


async def test_a_channel_below_confidential_gets_the_hint_of_an_own_web_card(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world(app_session)
    channel = _spy(monkeypatch)
    channel.ceiling = "internal"
    await _raise_web_card(
        app_session, w, agent_id=w.pia, tool="web_search", arguments={"query": _SEARCH}
    )
    assert channel.delivered == ["phone-anna"]
    (notice,) = channel.notices
    assert notice.content_withheld and not notice.fields and not notice.may_approve
    assert "salary" not in repr(notice)


async def test_a_personal_agents_web_card_reaches_its_owners_phone(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world(app_session)
    channel = _spy(monkeypatch)

    card = await _raise_web_card(
        app_session, w, agent_id=w.pia, tool="web_search", arguments={"query": _SEARCH}
    )

    assert channel.delivered == ["phone-anna"]
    row = await _row(app_session, w, card)
    assert _SEARCH in row.detail
    (notice,) = channel.notices
    assert notice.title == "Pia wants to search the web"
    assert [(f.label, f.value) for f in notice.fields] == [
        ("System", "web search"),
        ("Tool", "web_search"),
        ("Search words", _SEARCH),
    ]
    assert notice.may_approve and notice.detail == ""


async def test_a_persons_own_write_reaches_their_phone_and_an_offer_none(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A direct write's person stage goes to its person's own phone alone. An offer to use
    an organisation's login goes to none: what it opens never counts there."""
    w = await _world(app_session)
    channel = _spy(monkeypatch)
    anna = w.members["anna"]
    info = {
        "member_id": str(anna),
        "member_name": "Anna",
        "session_id": str(uuid.uuid4()),
        "tool_key": "mail",
        "label": "Mail",
        "account": None,
        "decider": "member",
        "department_id": None,
    }
    async with app_session(w.tenant) as db:
        write = await raise_approval(
            db,
            tenant_id=w.tenant,
            agent_id=w.nora,
            action_type="tool_send",
            title="Copilot wants to send Anna's private mail",
            detail="the private chat purpose",
            # Even a `scope` key on the payload does not make it a web card.
            payload={
                "tool": "mail.send",
                "arguments": {},
                "scope": "x",
                "direct_access": info,
                "classification": "internal",
            },
            department_id=None,
            announce_to_member=anna,
        )
        offer = await raise_approval(
            db,
            tenant_id=w.tenant,
            agent_id=w.nora,
            action_type="direct_access",
            title="Anna asks for mail access",
            detail="the private chat purpose",
            payload={"direct_access": info},
            department_id=None,
            announce_to_member=anna,
        )
        write_id, offer_id = write.id, offer.id

    assert channel.delivered == ["phone-anna"]
    assert "the private chat purpose" in channel.notices[0].detail

    # Decided in the app: only the one that was sent is withdrawn -- no "decided" post to a
    # phone that never got the question.
    async with app_session(w.tenant) as db:
        actor = await _actor(db, w, "anna")
        for card in (write_id, offer_id):
            row = (
                await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.id == card))
            ).scalar_one()
            await decide_approval(db, row, decision="reject", tenant_id=w.tenant, actor=actor)
    assert channel.withdrawn == [("phone-anna", "msg-phone-anna")]


async def test_recipients_for_one_member_ignores_the_department(
    app_session: AppSessionFactory,
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        only = await binding_mod.recipients(
            db,
            tenant_id=w.tenant,
            channel=_CHANNEL,
            department_id=w.shared,
            action_type="tool_send",
            only_member=w.members["anna"],
        )
        assert [p.external_id for p in only] == ["phone-anna"]
        # A member with no live binding on this channel: nobody, not a fallback.
        nobody = await binding_mod.recipients(
            db,
            tenant_id=w.tenant,
            channel=_CHANNEL,
            department_id=w.shared,
            action_type="tool_send",
            only_member=uuid.uuid4(),
        )
        assert nobody == []

    # Required: no caller reaches -- or leaves -- the narrow audience by
    # forgetting the argument.
    with pytest.raises(TypeError):
        no_session: Any = object()
        coro: Any = binding_mod.recipients(  # type: ignore[call-arg]
            no_session,
            tenant_id=w.tenant,
            channel=_CHANNEL,
            department_id=w.shared,
            action_type="tool_send",
        )
        coro.close()


# ------------------------------------------------------------------ deciding


async def test_only_the_person_decides_their_web_card_from_the_messenger(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world(app_session)
    _spy(monkeypatch)
    card = await _raise_web_card(app_session, w, agent_id=w.nora)

    for stranger in ("phone-ben", "phone-everywhere"):
        async with app_session(w.tenant) as db:
            with pytest.raises(PermissionError):
                await decision_from(
                    db,
                    tenant_id=w.tenant,
                    channel_id=_CHANNEL,
                    external_id=stranger,
                    approval_id=card,
                    verdict="approve",
                    mark=await mark_of(db, card),
                )
    assert (await _row(app_session, w, card)).status == "pending"

    async with app_session(w.tenant) as db:
        result = await decision_from(
            db,
            tenant_id=w.tenant,
            channel_id=_CHANNEL,
            external_id="phone-anna",
            approval_id=card,
            verdict="approve",
            mark=await mark_of(db, card),
        )
        assert result.approval.status == "approved"
        assert result.approval.decided_by == w.members["anna"]

    # The department's stage follows as before: Nora's approvers are asked.
    async with app_session(w.tenant) as db:
        stage = (
            await db.execute(
                select(m.ApprovalRequest).where(
                    m.ApprovalRequest.tenant_id == w.tenant,
                    m.ApprovalRequest.id != card,
                )
            )
        ).scalar_one()
        assert stage.department_id == w.shared
        assert stage.status == "pending"


@pytest.mark.parametrize("kind", ["tool_send", "direct_access"])
async def test_a_persons_own_write_is_theirs_to_decide_there_and_an_offer_is_not(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    w = await _world(app_session)
    _spy(monkeypatch)
    anna = w.members["anna"]
    async with app_session(w.tenant) as db:
        info = {"member_id": str(anna), "decider": "member", "tool_key": "m", "account": "own"}
        card = await raise_approval(
            db,
            tenant_id=w.tenant,
            agent_id=w.nora,
            action_type=kind,
            title="Copilot wants to send Anna's private mail",
            payload={"tool": "mail.send", "arguments": {}, "direct_access": info},
            department_id=None,
            announce_to_member=anna,
        )
        card_id = card.id
    may = {"phone-anna"} if kind == "tool_send" else set()
    for phone in ("phone-ben", "phone-everywhere", "phone-anna"):
        async with app_session(w.tenant) as db:
            tap = decision_from(
                db,
                tenant_id=w.tenant,
                channel_id=_CHANNEL,
                external_id=phone,
                approval_id=card_id,
                verdict="approve",
                mark=await mark_of(db, card_id),
            )
            if phone in may:
                assert (await tap).approval.status == "approved"
                continue
            with pytest.raises(PermissionError):
                await tap
        assert (await _row(app_session, w, card_id)).status == "pending"


async def test_deciding_in_the_app_withdraws_the_message_from_the_phone(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world(app_session)
    channel = _spy(monkeypatch)
    card = await _raise_web_card(app_session, w, agent_id=w.pia)

    async with app_session(w.tenant) as db:
        row = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.id == card))
        ).scalar_one()
        actor = await _actor(db, w, "anna")
        await decide_approval(db, row, decision="reject", tenant_id=w.tenant, actor=actor)

    assert channel.withdrawn == [("phone-anna", "msg-phone-anna")]


@pytest.mark.parametrize("linked", [True, False])
async def test_a_card_is_withdrawn_from_an_owner_who_may_no_longer_answer_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    """Else it goes on looking open on the phone. Never on an account that is not hers
    any more."""
    w = await _world(app_session)
    channel = _spy(monkeypatch)
    card = await _raise_web_card(app_session, w, agent_id=w.pia)
    assert channel.delivered == ["phone-anna"]
    async with app_session(w.tenant) as db:
        now = dt.datetime.now(dt.UTC)
        for seat in (await db.execute(select(m.OrgMemberDepartment))).scalars():
            if seat.member_id == w.members["anna"]:
                seat.revoked_at = now
        if not linked:
            for phone in (await db.execute(select(m.ApprovalChannelBinding))).scalars():
                phone.revoked_at = now
    async with app_session(w.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        await close_out(db, row, channels={_CHANNEL: cast(ApprovalChannel, channel)}, outcome="x")
    assert [phone for phone, _ in channel.withdrawn] == (["phone-anna"] if linked else [])
