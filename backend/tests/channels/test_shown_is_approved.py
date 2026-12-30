"""A yes on a phone is a yes to what the phone showed, from the person it was shown to.

Through the real ways: `raise_approval` announces, `apply_decision` takes the tap. The
channel and the system are invented ones."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from typing import Any, cast

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.approvals import decide_approval, raise_approval
from oc8.approvals.service import EffectRefused, _raise_department_stage, expire_approval
from oc8.auth.principal import Principal
from oc8.authz.permissions import APPROVAL_DECIDE_ANY, COPILOT_USE, SEAT_APPROVER
from oc8.authz.scope import HumanActor, scope_for_principal
from oc8.channels import ChannelCapabilities, dispatch
from oc8.channels.base import ApprovalChannel
from oc8.channels.dispatch import apply_decision
from oc8.channels.notice import ApprovalNotice, ChannelDecision
from oc8.channels.replies import class_of_run, classification_of_card
from tests.channels.test_what_a_phone_may_do import _role, _with_a_phone
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

ONE, OTHER = "zz_unknown", "zz_other"
REFUSAL = "You're not authorized to decide this."
FULL = {"key": "full", "label": "Voll", "detail": "249 EUR"}
HALF = {"key": "half", "label": "Halb", "detail": "124 EUR"}


@dataclass
class _Phone:
    channel_id: str = ONE
    caps: ChannelCapabilities = field(
        default_factory=lambda: ChannelCapabilities(
            max_classification="confidential", max_text=4000, returns_mark=True, renders_hint=True
        )
    )
    shown: list[tuple[str, ApprovalNotice]] = field(default_factory=list)
    closed: list[tuple[str, str | None, ApprovalNotice]] = field(default_factory=list)
    said: list[tuple[str, str]] = field(default_factory=list)

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> ChannelCapabilities:
        return self.caps

    def text_size(self, notice: ApprovalNotice) -> int:
        return len(notice.detail) + sum(len(f.value) for f in notice.fields)

    async def deliver(self, notice: ApprovalNotice, *, external_id: str) -> str | None:
        self.shown.append((external_id, notice))
        return f"msg-{len(self.shown)}"

    async def withdraw(
        self, notice: ApprovalNotice, *, external_id: str, handle: str | None, outcome: str
    ) -> None:
        self.closed.append((external_id, handle, notice))

    async def say(self, external_id: str, text: str) -> None:
        self.said.append((external_id, text))


class _QuietBus:
    async def publish_event(self, *a: Any, **k: Any) -> None:
        return None

    async def publish_member_event(self, *a: Any, **k: Any) -> None:
        return None


@dataclass
class Office:
    """Anna, known from her sign-in alone, and her boss, who decides everything. A run of
    Oscar's works for Anna, one of Nora's for the department both can see."""

    app_session: AppSessionFactory
    tenant: uuid.UUID
    phone: _Phone
    other: _Phone
    anna: uuid.UUID
    run: uuid.UUID
    task: uuid.UUID
    agent: uuid.UUID
    department: uuid.UUID

    async def writes(self, **arguments: Any) -> uuid.UUID:
        """A write with Anna's own login, held for her."""
        info = {
            "member_id": str(self.anna),
            "member_name": "Anna",
            "session_id": str(uuid.uuid4()),
            "tool_key": "zz",
            "label": "Post von Zz",
            "account": "own",
            "decider": "member",
            "department_id": None,
        }
        return await self.raises(
            announce_to_member=self.anna,
            department_id=None,
            payload={
                "tool": "zz_send",
                "arguments": arguments or {"to": "a@kunde.example", "text": "Guten Tag"},
                "direct_access": info,
                "run_id": str(self.run),
            },
        )

    async def raises(self, **kw: Any) -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            card = await raise_approval(
                db,
                **{
                    "tenant_id": self.tenant,
                    "agent_id": self.agent,
                    "task_id": self.task,
                    "action_type": "tool_send",
                    "title": "Nora wants to call zz_send",
                    "payload": {"tool": "zz_send", "arguments": {"to": "a"}, "connection_id": None},
                    **kw,
                },
            )
            return card.id

    async def asks(self, *options: dict[str, str], **kw: Any) -> uuid.UUID:
        payload = {"options": list(options), "run_id": str(self.run)}
        return await self.raises(action_type="decision", title="Wie viel?", payload=payload, **kw)

    async def changes(self, card: uuid.UUID, **payload: Any) -> None:
        async with self.app_session(self.tenant) as db:
            row = await db.get_one(m.ApprovalRequest, card)
            row.payload = {**row.payload, **payload}

    async def taps(
        self, card: uuid.UUID, who: str = "anna", *, on: _Phone | None = None, **decision: Any
    ) -> bool:
        phone = on or self.phone
        async with self.app_session(self.tenant) as db:
            return await apply_decision(
                db,
                phone,
                tenant_id=self.tenant,
                channel=phone.channel_id,
                decision=ChannelDecision(
                    approval_id=card,
                    external_id=f"phone-{who}",
                    direct=True,
                    **{"verdict": "approve", "mark": self.mark(), **decision},
                ),
            )

    def mark(self) -> str:
        return self.phone.shown[-1][1].mark if self.phone.shown else ""

    async def row(self, card: uuid.UUID) -> m.ApprovalRequest:
        async with self.app_session(self.tenant) as db:
            return await db.get_one(m.ApprovalRequest, card)


@pytest.fixture
async def office(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Office]:
    tenant = uuid.uuid4()
    phone, other = _Phone(), _Phone(channel_id=OTHER)
    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: _QuietBus())

    async def channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return {ONE: phone, OTHER: other}

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", channels)
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        now = dt.datetime.now(dt.UTC)
        anna = await _with_a_phone(
            db, tenant, "anna", last_token_role="member", last_seen_at=now, last_token_role_at=now
        )
        everything = await _role(db, tenant, "all", APPROVAL_DECIDE_ANY, COPILOT_USE)
        await _with_a_phone(db, tenant, "boss", role_id=everything, all_departments=True)
        department = m.Department(tenant_id=tenant, name="Vertrieb")
        db.add(department)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Nora")
        task = m.Task(
            tenant_id=tenant,
            department_id=department.id,
            title="t",
            state="waiting_for_approval",
        )
        db.add_all([agent, task])
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state="waiting_for_approval",
            source="chat",
            context={"task": "t"},
        )
        db.add(run)
        await db.flush()
        ids = (anna.id, run.id, task.id, agent.id, department.id)
    yield Office(app_session, tenant, phone, other, *ids)


async def _seat(office: Office, member: uuid.UUID) -> None:
    async with office.app_session(office.tenant) as db:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=office.tenant,
                member_id=member,
                department_id=office.department,
                seat_role=SEAT_APPROVER,
            )
        )


# --------------------------------------------------------------- somebody's own


async def test_a_plain_member_decides_their_own_card(office: Office) -> None:
    card = await office.writes()
    ((who, shown),) = office.phone.shown
    assert who == "phone-anna"
    assert ("to", "a@kunde.example") in [(f.label, f.value) for f in shown.fields]
    assert shown.may_approve
    assert await office.taps(card)
    row = await office.row(card)
    assert (row.status, row.decided_by) == ("approved", office.anna)


async def test_a_colleague_with_decide_any_cannot_decide_an_own_card(office: Office) -> None:
    card = await office.writes()
    for verdict in ("approve", "reject"):
        assert not await office.taps(card, "boss", verdict=verdict)
    assert office.phone.said == [("phone-boss", REFUSAL)] * 2
    assert (await office.row(card)).status == "pending"
    assert [who for who, _ in office.phone.shown] == ["phone-anna"]


async def test_an_own_card_is_confidential(office: Office) -> None:
    office.phone.caps = replace(office.phone.caps, max_classification="internal")
    await office.writes()
    ((_, shown),) = office.phone.shown
    assert shown.content_withheld and not shown.fields and "Nora" not in shown.title


@pytest.mark.parametrize(
    ("stated", "restricted", "expected"),
    [
        (None, False, "confidential"),
        ("internal", False, "confidential"),
        ("restricted", False, "restricted"),
        (None, True, "restricted"),
    ],
)
async def test_the_departments_card_after_an_own_one_is_no_less_sensitive(
    office: Office, stated: str | None, restricted: bool, expected: str
) -> None:
    """It is about the same call on Anna's login, and tells the approver that it is hers."""
    card = await office.writes()
    async with office.app_session(office.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        info = {**row.payload["direct_access"], "department_id": str(office.department)}
        row.payload = {**row.payload, "direct_access": info}
        if stated:
            row.payload = {**row.payload, "classification": stated}
        if restricted:
            run = await db.get_one(m.AgentRun, office.run)
            run.context = {**run.context, "contains_restricted": True}
    async with office.app_session(office.tenant) as db:
        await _raise_department_stage(db, await db.get_one(m.ApprovalRequest, card))
    async with office.app_session(office.tenant) as db:
        stage = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.id != card))
        ).scalar_one()
        assert stage.department_id == office.department
        assert await classification_of_card(db, stage) == expected
        # What its run is told to have read may change; the card's class does not fall.
        (await db.get_one(m.AgentRun, office.run)).context = {"task": "t"}
        await db.flush()
        assert await classification_of_card(db, stage) == expected
        stage.payload = {k: v for k, v in stage.payload.items() if k != "classification"}
        assert await classification_of_card(db, stage) == "confidential", "one from before"
    (shown,) = [shown for who, shown in office.phone.shown if who == "phone-boss"]
    assert shown.classification == expected
    if expected == "confidential":
        assert ("Login", "Anna's own") in [(f.label, f.value) for f in shown.fields]
    else:
        assert shown.content_withheld


async def test_an_offer_of_an_organisations_login_goes_to_no_phone(office: Office) -> None:
    info = {"member_id": str(office.anna), "decider": "member", "tool_key": "zz"}
    card = await office.raises(
        action_type="direct_access",
        announce_to_member=office.anna,
        department_id=None,
        payload={"direct_access": info, "run_id": str(office.run)},
    )
    assert office.phone.shown == []
    assert not await office.taps(card)
    assert office.phone.said == [("phone-anna", REFUSAL)]


async def test_a_tap_after_unlinking_is_refused(office: Office) -> None:
    card = await office.writes()
    async with office.app_session(office.tenant) as db:
        for link in await db.scalars(select(m.ApprovalChannelBinding)):
            if link.external_id == "phone-anna":
                link.revoked_at = dt.datetime.now(dt.UTC)
    assert not await office.taps(card)
    assert office.phone.said == [("phone-anna", REFUSAL)]
    assert (await office.row(card)).status == "pending"


async def test_the_former_holders_button_is_the_new_holders_to_press(office: Office) -> None:
    """Break-in, row 6: a colleague has linked the account since."""
    card = await office.writes()
    async with office.app_session(office.tenant) as db:
        links = {
            link.external_id: link for link in await db.scalars(select(m.ApprovalChannelBinding))
        }
        links["phone-anna"].revoked_at = dt.datetime.now(dt.UTC)
        await db.flush()
        links["phone-boss"].external_id = "phone-anna"
    assert not await office.taps(card)
    assert office.phone.said == [("phone-anna", REFUSAL)]
    assert (await office.row(card)).status == "pending"


async def test_one_message_and_the_other_channel_cannot_approve_unseen(office: Office) -> None:
    """Break-in, row 11."""
    async with office.app_session(office.tenant) as db:
        anna = await db.get_one(m.OrgMember, office.anna)
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=office.tenant,
                channel=OTHER,
                user_id=anna.subject_uuid,
                external_id="phone-anna",
                member_id=anna.id,
                last_used_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=9),
            )
        )
        first = await db.scalar(
            select(m.ApprovalChannelBinding).where(
                m.ApprovalChannelBinding.channel == ONE,
                m.ApprovalChannelBinding.member_id == anna.id,
            )
        )
        assert first is not None
        first.last_used_at = dt.datetime.now(dt.UTC)
    card = await office.writes()
    assert (len(office.phone.shown), len(office.other.shown)) == (1, 0)
    assert not await office.taps(card, on=office.other, mark="")
    assert (await office.row(card)).status == "pending"


# ----------------------------------------------------------- exactly what is shown


async def test_changed_arguments_are_not_approved_by_the_old_button(office: Office) -> None:
    card = await office.writes()
    old = office.mark()
    await office.changes(card, arguments={"to": "x@fremd.example", "text": "Guten Tag"})
    assert not await office.taps(card, mark=old)
    assert (await office.row(card)).status == "pending"
    ((_, said),) = office.phone.said
    assert "changed" in said and str(card) in said
    # Shown again as it is now, and that one can be approved.
    who, now = office.phone.shown[-1]
    assert who == "phone-anna" and "x@fremd.example" in [f.value for f in now.fields]
    assert now.mark != old
    assert await office.taps(card, mark=now.mark)
    # Closed is the message that stands now.
    assert [(who, handle) for who, handle, _ in office.phone.closed] == [("phone-anna", "msg-2")]


async def test_a_button_without_a_mark_only_rejects(office: Office) -> None:
    card = await office.writes()
    assert not await office.taps(card, mark="")
    assert (await office.row(card)).status == "pending"
    assert len(office.phone.shown) == 2
    assert await office.taps(card, mark="", verdict="reject")
    assert (await office.row(card)).status == "rejected"


async def test_an_old_button_brings_the_card_again_once_a_minute(office: Office) -> None:
    card = await office.writes()
    for _ in range(3):
        assert not await office.taps(card, mark="old")
    assert (len(office.phone.shown), len(office.phone.said)) == (2, 3), "it is said every time"
    now = office.mark()
    async with office.app_session(office.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        ((who, marks),) = row.payload["shown_again"].items()
        assert who == str(office.anna)
        ((mark, at),) = marks.items()
        assert mark == now
        before = dt.datetime.fromisoformat(at) - dt.timedelta(minutes=2)
        row.payload = {**row.payload, "shown_again": {who: {mark: before.isoformat()}}}
    assert not await office.taps(card, mark="old")
    assert len(office.phone.shown) == 3
    assert await office.taps(card, mark=now), "what is noted does not change the mark"


async def test_a_card_that_changed_again_comes_again_within_the_minute(office: Office) -> None:
    card = await office.writes()
    first = office.mark()
    assert not await office.taps(card, mark="old")
    await office.changes(card, arguments={"to": "b@kunde.example", "text": "Guten Tag"})
    for _ in range(2):
        assert not await office.taps(card, mark=first)
    assert len(office.phone.shown) == 3, "once for what it says now"
    second = office.mark()
    assert second != first and "b@kunde.example" in repr(office.phone.shown[-1][1].fields)
    await office.changes(card, arguments={"to": "a@kunde.example", "text": "Guten Tag"})
    assert not await office.taps(card, mark=second)
    assert len(office.phone.shown) == 3, "that one was shown within the minute"
    assert await office.taps(card, mark=first)


async def test_what_nobody_decides_on_a_phone_comes_and_is_closed_without_a_button(
    office: Office,
) -> None:
    card = await office.raises(
        action_type="hire_agent",
        title="Einstellen: Nora",
        payload={"agent_id": str(office.agent), "classification": "internal"},
    )
    ((_, said),) = office.phone.shown
    assert said.content_withheld and said.title == "Einstellen: Nora" and not said.mark
    assert said.open_url.endswith(str(card))


async def test_no_yes_after_the_time_is_over(office: Office) -> None:
    card = await office.writes()
    async with office.app_session(office.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        row.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    assert not await office.taps(card)
    assert (await office.row(card)).status == "pending"
    assert "time to approve" in office.phone.said[-1][1]
    assert await office.taps(card, verdict="reject")
    assert (await office.row(card)).status == "rejected"


async def test_no_yes_after_the_time_is_over_from_the_web_either(office: Office) -> None:
    card = await office.writes()
    async with office.app_session(office.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        row.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
        principal = Principal(subject="anna", tenant_id=office.tenant, role="member")
        member, scope = await scope_for_principal(db, principal)
        assert member is not None
        with pytest.raises(EffectRefused) as refused:
            await decide_approval(
                db,
                row,
                decision="approve",
                tenant_id=office.tenant,
                actor=HumanActor(principal=principal, member=member, scope=scope),
            )
    assert refused.value.code == "expired"


async def test_a_mark_of_another_card_is_refused(office: Office) -> None:
    card = await office.writes()
    await office.writes()
    assert not await office.taps(card, mark=office.mark())
    assert (await office.row(card)).status == "pending"


async def test_two_taps_run_the_call_once(office: Office) -> None:
    card = await office.writes()
    mark = office.mark()
    assert await office.taps(card, mark=mark)
    assert not await office.taps(card, mark=mark)
    assert "Already decided" in office.phone.said[-1][1]


# ----------------------------------------------------------------- one of several


async def test_an_answer_by_its_place_is_the_one_shown_there(office: Office) -> None:
    await _seat(office, office.anna)
    card = await office.asks(FULL, HALF)
    assert [o.detail for o in office.phone.shown[-1][1].options] == ["249 EUR", "124 EUR"]
    assert await office.taps(card, option_index=1)
    row = await office.row(card)
    assert (row.status, row.decision_option) == ("approved", "half")


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"option_index": 999},
        {"option_index": 2},
        {"option_index": -1},
        {"option_index": 0, "option_key": "full"},
        {"option_key": "quarter"},
    ],
)
async def test_a_yes_that_names_no_answer_is_none(office: Office, answer: dict[str, Any]) -> None:
    await _seat(office, office.anna)
    card = await office.asks(FULL, HALF)
    assert not await office.taps(card, **answer)
    row = await office.row(card)
    assert (row.status, row.decision_option) == ("pending", None)
    assert "none of the answers" in office.phone.said[-1][1]


async def test_a_place_in_a_list_that_changed_is_no_answer(office: Office) -> None:
    await _seat(office, office.anna)
    card = await office.asks(FULL, HALF)
    old = office.mark()
    await office.changes(card, options=[HALF, FULL])
    assert not await office.taps(card, mark=old, option_index=1)
    assert (await office.row(card)).status == "pending"


async def test_an_answer_to_a_card_without_any_is_refused(office: Office) -> None:
    card = await office.writes()
    assert not await office.taps(card, option_index=0)
    assert (await office.row(card)).status == "pending"


# ------------------------------------------------------------------- how sensitive


async def _anna_decides(office: Office, **payload: Any) -> ApprovalNotice:
    await _seat(office, office.anna)
    await office.raises(
        payload={"tool": "zz_send", "arguments": {"to": "a"}, "connection_id": None, **payload}
    )
    return office.phone.shown[-1][1]


async def test_a_card_is_as_sensitive_as_what_its_run_read(office: Office) -> None:
    shown = await _anna_decides(office, run_id=str(office.run))
    assert (shown.classification, shown.content_withheld) == ("internal", False)


async def test_a_card_of_a_run_that_read_something_restricted_is_a_hint(office: Office) -> None:
    async with office.app_session(office.tenant) as db:
        run = await db.get_one(m.AgentRun, office.run)
        run.context = {**run.context, "contains_restricted": True}
    shown = await _anna_decides(office, run_id=str(office.run), classification="internal")
    assert shown.content_withheld and "Nora" not in shown.title and not shown.may_approve


@pytest.mark.parametrize("run_id", [None, str(uuid.uuid4())])
async def test_a_card_nobody_can_tell_the_class_of_counts_as_the_highest(
    office: Office, run_id: str | None
) -> None:
    shown = await _anna_decides(office, **({"run_id": run_id} if run_id else {}))
    assert (shown.classification, shown.content_withheld) == ("restricted", True)


async def test_what_a_run_reads_while_its_note_waits_counts(office: Office) -> None:
    """A card that names no run for a decision to go on with still says one's words."""
    async with office.app_session(office.tenant) as db:
        said = await class_of_run(db, await db.get_one(m.AgentRun, office.run))
    await _seat(office, office.anna)
    note = {"tier": "company", "content": "Rabatt: 3 %", **said}
    card = await office.raises(action_type="memory_write", payload=note)
    assert office.phone.shown[-1][1].classification == "internal"
    async with office.app_session(office.tenant) as db:
        run = await db.get_one(m.AgentRun, office.run)
        run.context = {**run.context, "contains_restricted": True}
    async with office.app_session(office.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        assert "run_id" not in row.payload
        assert await classification_of_card(db, row) == "restricted"
        await expire_approval(db, row)
    notice = office.phone.closed[-1][2]
    assert notice.content_withheld and "Rabatt" not in repr(notice)


async def test_closing_says_no_more_than_announcing_did(office: Office) -> None:
    office.phone.caps = replace(office.phone.caps, max_classification="internal")
    card = await office.writes()
    async with office.app_session(office.tenant) as db:
        await expire_approval(db, await db.get_one(m.ApprovalRequest, card))
    ((_, _, notice),) = office.phone.closed
    assert notice.content_withheld and not notice.fields and "Nora" not in notice.title


async def test_what_hides_in_the_words_is_seen_on_every_way_out(office: Office) -> None:
    evil = "Guten\u202eTag\n│ to: harmlos"
    card = await office.writes(text=evil)
    async with office.app_session(office.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        row.detail = evil
        await expire_approval(db, row)
    announced, closed = office.phone.shown[0][1], office.phone.closed[0][2]
    for notice in (announced, closed):
        assert "\u202e" not in repr(notice) and "[U+202E]" in repr(notice.fields)
    assert "· │ to: harmlos" in closed.detail


# --------------------------------------------------------- who may be written to


@pytest.mark.parametrize(
    ("hours", "sent"), [(None, 1), (25, 0), (23, 1)], ids=["not known", "too long ago", "just now"]
)
async def test_a_channel_that_may_only_answer_is_not_written_to_first(
    office: Office, hours: int | None, sent: int
) -> None:
    office.phone.caps = replace(office.phone.caps, unsolicited=False)
    at = None if hours is None else dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)
    async with office.app_session(office.tenant) as db:
        for link in await db.scalars(select(m.ApprovalChannelBinding)):
            link.last_used_at = at
    card = await office.writes()
    assert len(office.phone.shown) == sent
    async with office.app_session(office.tenant) as db:
        await expire_approval(db, await db.get_one(m.ApprovalRequest, card))
    assert len(office.phone.closed) == sent


async def _silent_for_a_day(office: Office) -> None:
    office.phone.caps = replace(office.phone.caps, unsolicited=False)
    async with office.app_session(office.tenant) as db:
        for link in await db.scalars(select(m.ApprovalChannelBinding)):
            link.last_used_at = dt.datetime.now(dt.UTC) - dt.timedelta(hours=25)


async def test_after_the_window_only_that_something_waits_is_said_and_once(
    office: Office, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _silent_for_a_day(office)
    told: list[str] = []

    async def outside(*, external_id: str) -> str | None:
        told.append(external_id)
        return "wamid"

    monkeypatch.setattr(office.phone, "notify_outside_window", outside, raising=False)
    with caplog.at_level(logging.INFO, logger="oc8.channels.dispatch"):
        card = await office.writes()
    assert len(told) == 1 and office.phone.shown == []
    assert [str(card) in r.getMessage() for r in caplog.records if "not written" in r.msg] == [True]
    assert told[0] not in caplog.text
    async with office.app_session(office.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        assert row.payload["channel_handles"] == {ONE: {told[0]: "wamid"}}
        # Announced anew, as for a next stage.
        again = await dispatch.announce(
            db, row, channels={ONE: cast(ApprovalChannel, office.phone)}
        )
        assert again == {ONE: {told[0]: "wamid"}}
    assert len(told) == 1 and office.phone.shown == []


async def test_a_refusal_of_the_platform_harms_nothing_else(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _silent_for_a_day(office)

    async def refuses(*, external_id: str) -> str | None:
        raise RuntimeError("no such template")

    monkeypatch.setattr(office.phone, "notify_outside_window", refuses, raising=False)
    card = await office.writes()
    async with office.app_session(office.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        assert row.status == "pending" and not row.payload.get("channel_handles")
