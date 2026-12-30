"""What a messenger is given of a card once the card is closed.

A card above a channel's `max_classification` is announced as a hint. When it
is approved, rejected, expired or cancelled, the channel redraws that message,
and what it redraws may say no more than the hint did. Run through the real
funnels (`raise_approval`, `decide_approval`, `expire_approval`,
`release_parked_run`), on a channel that records what it is handed and on the
telegram and teams capas, whose requests are caught at `_post`/`_put`.
"""

from __future__ import annotations

import importlib
import json
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import pytest

from oc8 import models as m
from oc8.approvals import decide_approval, raise_approval
from oc8.approvals.service import expire_approval
from oc8.auth.principal import Principal
from oc8.authz.permissions import SEAT_APPROVER
from oc8.authz.scope import HumanActor, scope_for_principal, subject_uuid_for
from oc8.channels import ChannelCapabilities
from oc8.channels.base import ApprovalChannel
from oc8.channels.content import WAITS
from oc8.channels.notice import ApprovalNotice
from oc8.runtime.cancellation import release_parked_run
from oc8.runtime.states import RunState
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_CAPAS = Path(__file__).resolve().parents[3] / "capas"


def _build_of(capa: str) -> Callable[[Mapping[str, str]], Any]:
    """The capa's own `build`. Every messenger capa names its package `channel`,
    so a cached one is dropped before and after (as in test_telegram.py)."""

    def evict() -> None:
        for name in [n for n in sys.modules if n == "channel" or n.startswith("channel.")]:
            del sys.modules[name]

    evict()
    sys.path.insert(0, str(_CAPAS / capa))
    try:
        build = importlib.import_module("channel.channel").build
    finally:
        evict()
        sys.path.remove(str(_CAPAS / capa))
    return cast(Callable[[Mapping[str, str]], Any], build)


_build_telegram = _build_of("telegram_approvals")
_build_teams = _build_of("teams_approvals")

_TITLE = "Freigabe zu Vorgang 42"
_DETAIL = "Kundin Berger, doppelt abgebucht"
_AMOUNT = "249,00 EUR"
_OPTION = "Voll erstatten"
_RECORD = "https://odoo.example.com/odoo/sale.order/42"
_FILE = "Vertrag-Berger.pdf"
_CONTENT = (_DETAIL, _AMOUNT, _OPTION, _RECORD, _FILE)

_TEAMS_ACCOUNT = json.dumps(
    {
        "serviceUrl": "https://smba.trafficmanager.net/emea/",
        "channelId": "msteams",
        "conversationId": "a:chat",
        "botId": "28:bot",
        "userId": "29:user",
    },
    sort_keys=True,
)


@dataclass
class _Recorder:
    """A channel that keeps each notice it is handed."""

    max_classification: str
    channel_id: str = "recorder"
    delivered: list[ApprovalNotice] = field(default_factory=list)
    withdrawn: list[tuple[ApprovalNotice, str]] = field(default_factory=list)

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(max_classification=self.max_classification)

    async def deliver(self, notice: ApprovalNotice, *, external_id: str) -> str | None:
        self.delivered.append(notice)
        return "1"

    async def withdraw(
        self, notice: ApprovalNotice, *, external_id: str, handle: str | None, outcome: str
    ) -> None:
        self.withdrawn.append((notice, outcome))


@dataclass
class _Phone:
    """One channel with one account on it, and what has left for it so far."""

    channel_id: str
    account: str
    impl: Any
    sent: Callable[[], list[Any]]

    def said(self) -> str:
        return json.dumps(self.sent(), ensure_ascii=False, default=str)


def _recorder(ceiling: str) -> _Phone:
    impl = _Recorder(ceiling)
    return _Phone(
        "recorder", "phone-anna", impl, lambda: [*impl.delivered, *(n for n, _ in impl.withdrawn)]
    )


def _telegram(ceiling: str) -> _Phone:
    impl = _build_telegram({"bot_token": "t", "max_classification": ceiling})
    posts: list[Any] = []

    async def _post(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        posts.append((method, payload))
        return {"message_id": 7}

    impl._post = _post
    return _Phone("telegram", "4711", impl, lambda: posts)


def _teams(ceiling: str) -> _Phone:
    impl = _build_teams({"bot_token": "t", "app_id": "a", "max_classification": ceiling})
    posts: list[Any] = []

    async def _post(url: str, conversation: str, activity: dict[str, Any]) -> dict[str, Any]:
        posts.append(("post", activity))
        return {"id": "7"}

    async def _put(url: str, conversation: str, handle: str, activity: dict[str, Any]) -> None:
        posts.append(("put", activity))

    impl._post = _post
    impl._put = _put
    return _Phone("teams", _TEAMS_ACCOUNT, impl, lambda: posts)


_PHONES = {"recorder": _recorder, "telegram": _telegram, "teams": _teams}
_ENDS = ("approved", "rejected", "expired", "cancelled")


class _QuietBus:
    async def publish_event(self, *a: Any, **k: Any) -> None:
        return None

    async def publish_member_event(self, *a: Any, **k: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_follow_up(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: _QuietBus())
    monkeypatch.setattr("oc8.agent.decision_followup.carry_out_decision", _no_follow_up)


def _switch_on(monkeypatch: pytest.MonkeyPatch, phone: _Phone) -> None:
    async def _channels(db: Any, *, tenant_id: uuid.UUID) -> dict[str, ApprovalChannel]:
        return {phone.channel_id: cast(ApprovalChannel, phone.impl)}

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", _channels)


async def _raise(
    db: Any, tenant: uuid.UUID, phone: _Phone, *, classification: str, parks: bool
) -> tuple[m.ApprovalRequest, m.AgentRun]:
    """A card with content in every field, raised by a run of Nora's; `anna`
    is an approver of the department and has linked `phone`."""
    db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
    department = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
    anna = m.OrgMember(
        tenant_id=tenant, subject="anna", subject_uuid=subject_uuid_for("anna"), display_name="Anna"
    )
    db.add_all([department, anna])
    await db.flush()
    agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Nora")
    task = m.Task(
        tenant_id=tenant, department_id=department.id, title="t", state="waiting_for_approval"
    )
    db.add_all(
        [
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=anna.id,
                department_id=department.id,
                seat_role=SEAT_APPROVER,
            ),
            m.ApprovalChannelBinding(
                tenant_id=tenant,
                channel=phone.channel_id,
                user_id=anna.subject_uuid,
                external_id=phone.account,
                member_id=anna.id,
            ),
            agent,
            task,
        ]
    )
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state=RunState.WAITING_FOR_APPROVAL.value,
        context={},
    )
    db.add(run)
    await db.flush()
    payload: dict[str, Any] = {
        "run_id": str(run.id),
        "classification": classification,
        "files": [{"resolved": True, "name": _FILE, "size": 2048}],
    }
    if parks:
        payload |= {"tool": "mail.send", "arguments": {}}
    else:
        payload |= {"options": [{"key": "full", "label": _OPTION}]}
    card = await raise_approval(
        db,
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        action_type="tool_send" if parks else "decision",
        title=_TITLE,
        detail=_DETAIL,
        amount_text=_AMOUNT,
        record_url=_RECORD,
        payload=payload,
    )
    return card, run


async def _end(db: Any, card: m.ApprovalRequest, run: m.AgentRun, how: str) -> None:
    if how == "expired":
        await expire_approval(db, card)
    elif how == "cancelled":
        await release_parked_run(db, run)
    else:
        principal = Principal(subject="anna", tenant_id=card.tenant_id, role="member")
        member, scope = await scope_for_principal(db, principal)
        assert member is not None
        await decide_approval(
            db,
            card,
            decision="approve" if how == "approved" else "reject",
            tenant_id=card.tenant_id,
            actor=HumanActor(principal=principal, member=member, scope=scope),
            option="full" if how == "approved" else None,
        )
    # A cancelled run's cards are closed as expired.
    assert card.status == ("expired" if how == "cancelled" else how)


@pytest.mark.parametrize("how", _ENDS)
@pytest.mark.parametrize("channel", _PHONES)
async def test_a_card_sent_as_a_hint_stays_one_when_it_is_closed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel: str, how: str
) -> None:
    tenant = uuid.uuid4()
    phone = _PHONES[channel]("internal")
    _switch_on(monkeypatch, phone)
    async with app_session(tenant) as db:
        card, run = await _raise(
            db, tenant, phone, classification="confidential", parks=how == "cancelled"
        )
        # Not the title either: a run that read something confidential wrote it.
        assert len(phone.sent()) == 1 and WAITS in phone.said()
        assert _TITLE not in phone.said()
        assert [word for word in _CONTENT if word in phone.said()] == []

        await _end(db, card, run, how)

    assert len(phone.sent()) == 2, "the message is still closed"
    assert WAITS in json.dumps(phone.sent()[1], ensure_ascii=False, default=str)
    assert [word for word in (*_CONTENT, _TITLE) if word in phone.said()] == []


@pytest.mark.parametrize("how", _ENDS)
@pytest.mark.parametrize("channel", _PHONES)
async def test_a_card_at_the_ceiling_is_closed_with_its_content(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel: str, how: str
) -> None:
    tenant = uuid.uuid4()
    phone = _PHONES[channel]("confidential")
    _switch_on(monkeypatch, phone)
    async with app_session(tenant) as db:
        card, run = await _raise(
            db, tenant, phone, classification="confidential", parks=how == "cancelled"
        )
        await _end(db, card, run, how)

    assert len(phone.sent()) == 2
    for message in phone.sent():
        # Without the joiners that keep an address in it from becoming a link.
        text = json.dumps(message, ensure_ascii=False, default=str).replace("\u200d", "")
        assert all(word in text for word in (_TITLE, _DETAIL, _AMOUNT))
        # Only a held call takes files.
        assert (_FILE in text) is (how == "cancelled")


@pytest.mark.parametrize("ceiling", ["internal", "confidential"])
async def test_a_card_is_closed_with_what_it_was_announced_with(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, ceiling: str
) -> None:
    tenant = uuid.uuid4()
    phone = _recorder(ceiling)
    _switch_on(monkeypatch, phone)
    async with app_session(tenant) as db:
        card, run = await _raise(db, tenant, phone, classification="confidential", parks=False)
        await _end(db, card, run, "approved")

    assert phone.impl.withdrawn == [(phone.impl.delivered[0], "approved")]
    assert phone.impl.delivered[0].content_withheld is (ceiling == "internal")


async def test_a_ceiling_lowered_in_between_counts_when_the_card_is_closed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    phone = _recorder("confidential")
    _switch_on(monkeypatch, phone)
    async with app_session(tenant) as db:
        card, run = await _raise(db, tenant, phone, classification="confidential", parks=False)
        phone.impl.max_classification = "internal"
        await _end(db, card, run, "approved")

    ((closed, _),) = phone.impl.withdrawn
    assert closed == replace(phone.impl.delivered[0].redacted(), title=WAITS)


@pytest.mark.parametrize("ceiling", ["internal", "confidential"])
@pytest.mark.parametrize("how", _ENDS)
async def test_who_may_not_read_the_card_is_told_only_that_there_was_one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, ceiling: str, how: str
) -> None:
    """Whatever the channel may carry: not even the title."""

    async def _all_withheld(db: Any, cards: Any, *, member_id: Any) -> frozenset[uuid.UUID]:
        return frozenset(card.id for card in cards)

    tenant = uuid.uuid4()
    phone = _recorder(ceiling)
    _switch_on(monkeypatch, phone)
    async with app_session(tenant) as db:
        card, run = await _raise(
            db, tenant, phone, classification="confidential", parks=how == "cancelled"
        )
        monkeypatch.setattr("oc8.approvals.content.withheld_from", _all_withheld)
        await _end(db, card, run, how)

    ((closed, _),) = phone.impl.withdrawn
    assert closed == replace(closed.redacted(), title="Eine Freigabe", content_withheld=False)
