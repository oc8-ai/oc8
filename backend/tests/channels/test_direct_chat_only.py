"""Linking, words to Oscar and decisions work in a chat with the bot alone.

A code sent into a group would bind the group: Oscar would answer there, with what only
the linked member may read. Core asks the capa and refuses whatever does not say so.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.channels.binding import issue_code, resolve
from oc8.channels.dispatch import announce, close_out, process_inbound, tell_sender
from oc8.channels.notice import ChannelAudioRef, ChannelDecision, ChannelFreeText, ChannelLink
from tests.channels.test_webhook import CHANNEL, FakeChannel, _approval, _bind, _http
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

GROUP, ALONE = "group-1", "alone-1"


class Grouped(FakeChannel):
    """It knows groups, and can say there where to write instead."""

    def __init__(self, parsed: Any = None) -> None:
        super().__init__(parsed=parsed)
        self.pointed: list[dict[str, Any]] = []
        self.delivered: list[str] = []
        self.withdrawn: list[str] = []

    def is_direct(self, external_id: str) -> bool:
        return external_id == ALONE

    async def point_to_direct_chat(self, update: dict[str, Any]) -> None:
        self.pointed.append(update)

    async def deliver(self, notice: Any, *, external_id: str) -> str | None:
        self.delivered.append(external_id)
        return "handle"

    async def withdraw(self, notice: Any, *, external_id: str, **_: Any) -> None:
        self.withdrawn.append(external_id)


async def _receive(
    app_session: AppSessionFactory, tenant: uuid.UUID, channel: FakeChannel, update: Any
) -> None:
    async with app_session(tenant) as db:
        await process_inbound(db, channel, tenant_id=tenant, channel=CHANNEL, update=update)


@pytest.mark.parametrize("knows_groups", [True, False], ids=["says so", "says nothing"])
async def test_a_code_that_was_not_sent_directly_binds_nothing_and_stays_good(
    app_session: AppSessionFactory, knows_groups: bool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        code = (await issue_code(db, tenant_id=tenant, user_id=uuid.uuid4(), channel=CHANNEL)).code
    assert code is not None
    channel = Grouped() if knows_groups else FakeChannel()
    for sent in (code, "never-issued"):
        channel.parsed = ChannelLink(code=sent, external_id=GROUP)
        await _receive(app_session, tenant, channel, {"n": 1})
    # The same for a good code as for any other, and nothing else is said.
    assert channel.said == []
    if isinstance(channel, Grouped):
        assert channel.pointed == [{"n": 1}] * 2
    async with app_session(tenant) as db:
        assert not await resolve(db, tenant_id=tenant, channel=CHANNEL, external_id=GROUP)

    channel.parsed = ChannelLink(code=code, external_id=ALONE, direct=True)
    await _receive(app_session, tenant, channel, {})
    async with app_session(tenant) as db:
        assert await resolve(db, tenant_id=tenant, channel=CHANNEL, external_id=ALONE)


async def test_a_linked_group_decides_nothing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        approval = (await _approval(db, tenant)).id
        await _bind(db, tenant, GROUP)
    channel = Grouped(ChannelDecision(approval_id=approval, verdict="approve", external_id=GROUP))
    await _receive(app_session, tenant, channel, {})
    async with app_session(tenant) as db:
        assert (await db.get_one(m.ApprovalRequest, approval)).status == "pending"
    assert channel.said == [] and len(channel.pointed) == 1


@pytest.mark.parametrize("spoken", [False, True], ids=["typed", "spoken"])
async def test_a_linked_group_says_nothing_to_oscar(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, spoken: bool
) -> None:
    async def reached(*_: Any, **__: Any) -> None:
        raise AssertionError("it was read")

    monkeypatch.setattr("oc8.channels.dispatch.bind_from_free_text", reached)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _bind(db, tenant, GROUP)
    audio = ChannelAudioRef(file_id="f", mime="audio/ogg") if spoken else None
    channel = Grouped(ChannelFreeText(text="My mails?", external_id=GROUP, audio_ref=audio))
    await _receive(app_session, tenant, channel, {})
    assert channel.said == [] and len(channel.pointed) == 1


async def test_a_channel_that_cannot_point_there_costs_no_webhook(
    app_session: AppSessionFactory,
) -> None:
    class Broken(Grouped):
        async def point_to_direct_chat(self, update: dict[str, Any]) -> None:
            raise RuntimeError

    channel = Broken(ChannelLink(code="abc", external_id=GROUP))
    await _receive(app_session, uuid.uuid4(), channel, {})


async def test_nothing_goes_out_to_a_group_that_was_linked_before(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    channel = Grouped()
    async with app_session(tenant) as db:
        approval = await _approval(db, tenant)
        await _bind(db, tenant, GROUP)
        await _bind(db, tenant, ALONE)
        handles = await announce(db, approval, channels={CHANNEL: channel})
        await close_out(db, approval, channels={CHANNEL: channel}, outcome="approved")
    assert handles == {CHANNEL: {ALONE: "handle"}}
    assert channel.delivered == channel.withdrawn == [ALONE]
    for account in (GROUP, ALONE):
        await tell_sender(channel, account, "Your mail from Carl")
    assert channel.said == [(ALONE, "Your mail from Carl")]


async def test_the_app_says_which_links_have_to_be_made_again(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _bind(db, tenant, GROUP)
        await _bind(db, tenant, ALONE)
    there: dict[str, Any] = {CHANNEL: Grouped()}

    async def channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return there

    monkeypatch.setattr("oc8.api.v1.channels.channels_for_tenant", channels)
    token = get_identity_provider().mint(tenant_id=tenant, subject="viewer", role="org_admin")
    async with _http() as http:

        async def flags() -> list[bool]:
            r = await http.get(
                "/api/v1/channels/bindings", headers={"Authorization": f"Bearer {token}"}
            )
            assert r.status_code == 200 and GROUP not in r.text
            return sorted(one["needsRelink"] for one in r.json())

        assert await flags() == [False, True]
        # Of a channel that is switched off, or knows no difference, nothing is claimed.
        there[CHANNEL] = FakeChannel()
        assert await flags() == [False, False]
        there.clear()
        assert await flags() == [False, False]
