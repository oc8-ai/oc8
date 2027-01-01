"""Everybody with `copilot:use` links their own messenger account, sees it and ends it --
theirs alone. The channels are invented ones: core knows no messenger by name."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event, func, select

from oc8 import models as m
from oc8.auth.provider import get_identity_provider
from oc8.authz.scope import subject_uuid_for
from oc8.channels import ChannelCapabilities
from oc8.channels.base import ApprovalChannel
from oc8.channels.dispatch import process_inbound
from oc8.channels.notice import ChannelLink
from oc8.notifications import service
from tests.channels.test_webhook import FakeChannel, _http
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

CHANNEL = "zz_unknown"
API = "/api/v1/channels"


@pytest.fixture(autouse=True)
def channels(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    found: dict[str, Any] = {CHANNEL: FakeChannel(channel_id=CHANNEL)}

    async def _channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return found

    monkeypatch.setattr("oc8.api.v1.channels.channels_for_tenant", _channels)
    return found


def _as(tenant: uuid.UUID, who: str, role: str = "member") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=who, role=role)
    return {"Authorization": f"Bearer {token}"}


async def _delivered() -> None:
    """What is sent after a commit is over before the test is."""
    if service._background_tasks:
        await asyncio.gather(*service._background_tasks)


async def _links(
    app_session: AppSessionFactory, http: AsyncClient, tenant: uuid.UUID, who: str, account: str
) -> list[str]:
    """`who` asks for a code and sends it from `account`; what the bot answers."""
    return await _sends(app_session, tenant, await _code(http, tenant, who), account)


async def _mine(http: AsyncClient, tenant: uuid.UUID, who: str) -> list[dict[str, Any]]:
    r = await http.get(f"{API}/mine", headers=_as(tenant, who))
    assert r.status_code == 200, r.text
    return list(r.json())


async def _events(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AuditEvent]:
    async with app_session(tenant) as db:
        return list(
            await db.scalars(
                select(m.AuditEvent)
                .where(m.AuditEvent.category == "channel")
                .order_by(m.AuditEvent.seq)
            )
        )


async def test_a_plain_member_links_lists_and_ends_their_own(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with _http() as http:
        available = await http.get(API, headers=_as(tenant, "anna"))
        assert available.status_code == 200, available.text
        assert [c["id"] for c in available.json()] == [CHANNEL]
        assert await _mine(http, tenant, "anna") == []

        await _links(app_session, http, tenant, "anna", "phone-anna")
        (link,) = await _mine(http, tenant, "anna")
        assert (link["channel"], link["needsRelink"], link["receives"]) == (CHANNEL, False, True)

        r = await http.delete(f"{API}/mine/{link['id']}", headers=_as(tenant, "anna"))
        assert r.status_code == 204, r.text
        assert await _mine(http, tenant, "anna") == []

        # The whole organisation's links stay with who may see and manage them.
        for method, path in (("GET", "bindings"), ("DELETE", f"bindings/{link['id']}")):
            r = await http.request(method, f"{API}/{path}", headers=_as(tenant, "anna"))
            assert r.status_code == 403, r.text
    linked, ended = await _events(app_session, tenant)
    assert (linked.action, ended.action) == ("channel.linked", "channel.link_ended")
    assert ended.responsible_id == "anna"
    assert ended.resource["member_id"] == str(ended.actor_id)


async def test_ending_a_colleagues_link_answers_404(app_session: AppSessionFactory) -> None:
    """Break-in: a colleague's link, one that has ended, an unused code and an id that never
    was read the same."""
    tenant, elsewhere = uuid.uuid4(), uuid.uuid4()
    async with _http() as http:
        await _links(app_session, http, tenant, "ben", "phone-ben")
        await _links(app_session, http, elsewhere, "eve", "phone-eve")
        await _links(app_session, http, tenant, "anna", "phone-anna")
        (ben,) = await _mine(http, tenant, "ben")
        (eve,) = await _mine(http, elsewhere, "eve")
        (ended,) = await _mine(http, tenant, "anna")
        headers = _as(tenant, "anna")
        await http.delete(f"{API}/mine/{ended['id']}", headers=headers)
        await http.post(f"{API}/{CHANNEL}/link", headers=headers)
        async with app_session(tenant) as db:
            code = await db.scalar(
                select(m.ApprovalChannelBinding.id).where(
                    m.ApprovalChannelBinding.external_id.is_(None)
                )
            )
        before = len(await _events(app_session, tenant))

        async def end(binding_id: Any) -> Response:
            return await http.delete(f"{API}/mine/{binding_id}", headers=headers)

        answers = [
            await end(i) for i in (ben["id"], eve["id"], ended["id"], code, str(uuid.uuid4()))
        ]
        assert {(r.status_code, r.text) for r in answers} == {(404, '{"detail":"no such link"}')}
        assert await _mine(http, tenant, "ben") == [ben]
        assert await _mine(http, elsewhere, "eve") == [eve]
    assert len(await _events(app_session, tenant)) == before


async def test_the_own_list_names_no_colleague(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with _http() as http:
        await _links(app_session, http, tenant, "ben", "phone-ben")
        assert await _mine(http, tenant, "anna") == []
        await _links(app_session, http, tenant, "anna", "phone-anna")
        r = await http.get(f"{API}/mine", headers=_as(tenant, "anna"))
        (link,) = r.json()
    assert set(link) == {"id", "channel", "label", "needsRelink", "receives", "createdAt"}
    for word in ("ben", "phone", str(subject_uuid_for("ben"))):
        assert word not in r.text


async def test_an_account_a_colleague_had_changes_hands_without_a_word_of_them(
    app_session: AppSessionFactory,
) -> None:
    """Whoever links it is told what everybody is told; its former holder has it no more."""
    tenant = uuid.uuid4()
    async with _http() as http:
        first = await _links(app_session, http, tenant, "ben", "shared-phone")
        (old,) = await _mine(http, tenant, "ben")
        assert await _links(app_session, http, tenant, "anna", "shared-phone") == first
        assert await _mine(http, tenant, "ben") == []
        assert len(await _mine(http, tenant, "anna")) == 1
        r = await http.delete(f"{API}/mine/{old['id']}", headers=_as(tenant, "ben"))
        assert r.status_code == 404
    await _delivered()
    actions = [e.action for e in await _events(app_session, tenant)]
    assert actions == ["channel.linked", "channel.link_taken_over", "channel.linked"]


async def _may(app_session: AppSessionFactory, tenant: uuid.UUID, who: str, right: str) -> None:
    """`who` holds this one right from now on."""
    async with app_session(tenant) as db:
        role = m.Role(tenant_id=tenant, name=f"Nur {right}", builtin=False, kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=tenant, role_id=role.id, permission=right))
        member = await db.scalar(select(m.OrgMember).where(m.OrgMember.subject == who))
        if member is None:
            member = m.OrgMember(tenant_id=tenant, subject=who, subject_uuid=subject_uuid_for(who))
            db.add(member)
        member.role_id = role.id


async def test_without_the_right_to_talk_to_oscar_nothing_is_linked(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    await _may(app_session, tenant, "anna", "agent:view")
    async with _http() as http:
        for method, path in (("GET", ""), ("POST", f"/{CHANNEL}/link")):
            r = await http.request(method, API + path, headers=_as(tenant, "anna"))
            assert r.status_code == 403, (method, path, r.text)


async def test_who_may_no_longer_talk_to_oscar_still_sees_and_ends_their_link(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with _http() as http:
        await _links(app_session, http, tenant, "anna", "phone-anna")
        await _links(app_session, http, tenant, "ben", "phone-ben")
        await _may(app_session, tenant, "anna", "agent:view")
        (link,) = await _mine(http, tenant, "anna")
        (bens,) = await _mine(http, tenant, "ben")
        for one, answer in ((bens, 404), (link, 204)):
            r = await http.delete(f"{API}/mine/{one['id']}", headers=_as(tenant, "anna"))
            assert r.status_code == answer, r.text
        assert await _mine(http, tenant, "anna") == []
        assert len(await _mine(http, tenant, "ben")) == 1


async def _code(http: AsyncClient, tenant: uuid.UUID, who: str) -> str:
    r = await http.post(f"{API}/{CHANNEL}/link", headers=_as(tenant, who))
    assert r.status_code == 200, r.text
    return str(r.json()["code"])


async def _sends(
    app_session: AppSessionFactory, tenant: uuid.UUID, code: str, account: str
) -> list[str]:
    link = ChannelLink(code=code, external_id=account, direct=True)
    bot = FakeChannel(channel_id=CHANNEL, parsed=link)
    async with app_session(tenant) as db:
        await process_inbound(
            db, cast(ApprovalChannel, bot), tenant_id=tenant, channel=CHANNEL, update={}
        )
    return [text for _, text in bot.said]


async def test_a_code_is_worth_nothing_once_its_person_may_not_talk_to_oscar(
    app_session: AppSessionFactory,
) -> None:
    """Answered as an invented one is."""
    tenant = uuid.uuid4()
    async with _http() as http:
        code = await _code(http, tenant, "anna")
        await _may(app_session, tenant, "anna", "agent:view")
        refused = await _sends(app_session, tenant, code, "phone-anna")
        assert refused == await _sends(app_session, tenant, "invented", "phone-other")
        assert await _mine(http, tenant, "anna") == []


@pytest.mark.parametrize(("days", "links"), [(29, True), (31, False), (None, False)])
async def test_a_role_from_sign_in_links_only_for_a_while_after_it(
    app_session: AppSessionFactory, days: int | None, links: bool
) -> None:
    """Else a role that was taken away at the identity provider would link for ever."""
    tenant = uuid.uuid4()
    seen = None if days is None else dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    async with _http() as http:
        code = await _code(http, tenant, "anna")
        async with app_session(tenant) as db:
            [anna] = await db.scalars(select(m.OrgMember))
            assert anna.role_id is None and anna.last_token_role is not None
            anna.last_seen_at = seen
        said = await _sends(app_session, tenant, code, "phone-anna")
    assert (said == ["This code is not valid."]) is not links
    async with app_session(tenant) as db:
        [link] = await db.scalars(select(m.ApprovalChannelBinding))
        assert link.external_id == ("phone-anna" if links else None)


async def test_a_new_code_ends_the_one_before_and_nobody_elses(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with _http() as http:
        first, bens = await _code(http, tenant, "anna"), await _code(http, tenant, "ben")
        second = await _code(http, tenant, "anna")
        assert await _sends(app_session, tenant, first, "p1") == ["This code is not valid."]
        for who, code in (("anna", second), ("ben", bens)):
            await _sends(app_session, tenant, code, f"phone-{who}")
            assert len(await _mine(http, tenant, who)) == 1


async def test_a_word_that_is_no_code_reads_no_old_codes(
    app_session: AppSessionFactory,
) -> None:
    """Every single word somebody writes to the bot takes this way."""
    tenant = uuid.uuid4()
    long_ago = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
    async with app_session(tenant) as db:
        for n in range(30):
            db.add(
                m.ApprovalChannelBinding(
                    tenant_id=tenant,
                    channel=CHANNEL,
                    user_id=uuid.uuid4(),
                    code=f"old-{n}",
                    code_expires_at=long_ago,
                )
            )
    read: list[Any] = []

    def _read(row: Any, _context: Any) -> None:
        read.append(row)

    event.listen(m.ApprovalChannelBinding, "load", _read)
    try:
        said = await _sends(app_session, tenant, "Danke", "phone-1")
    finally:
        event.remove(m.ApprovalChannelBinding, "load", _read)
    assert said == ["This code is not valid."]
    assert read == []


async def test_a_word_that_is_no_code_waits_for_nobody_who_links(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        key = f"channel-link:{tenant}:{CHANNEL}"
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
        said = await asyncio.wait_for(_sends(app_session, tenant, "Danke", "phone-1"), 10)
    assert said == ["This code is not valid."]


async def test_a_link_that_is_a_group_says_so_and_receives_nothing(
    app_session: AppSessionFactory, channels: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    monkeypatch.setattr(channels[CHANNEL], "is_direct", lambda external_id: False, raising=False)
    async with _http() as http:
        await _links(app_session, http, tenant, "anna", "group-1")
        (link,) = await _mine(http, tenant, "anna")
    assert (link["needsRelink"], link["receives"]) == (True, False)


@pytest.fixture
def _a_capa(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """A capa on disk, which core has never heard of, offers the channel."""
    from oc8.capas import contributions
    from oc8.config import get_settings

    folder = tmp_path / "zz_messenger"
    folder.mkdir()
    (folder / "plugin.toml").write_text(
        '[plugin]\nname = "zz_messenger"\nlabel = "Zett Messenger"\nversion = "1.0.0"\n'
        'type = "approval_channel"\ntrust = "first_party"\nsummary = "x"\n'
    )
    monkeypatch.setenv("OC8_CAPAS_PATH", str(tmp_path))
    get_settings.cache_clear()
    monkeypatch.setattr(
        contributions,
        "contributors_of_channel",
        lambda channel: ["zz_messenger"] if channel == CHANNEL else [],
    )
    yield
    get_settings.cache_clear()


async def test_an_unknown_channel_shows_its_manifest_label(
    app_session: AppSessionFactory, channels: dict[str, Any], _a_capa: None
) -> None:
    """In all three lists; without a label its id stands there."""
    channels["zz_nameless"] = FakeChannel(channel_id="zz_nameless")
    channels[CHANNEL].capabilities = lambda: ChannelCapabilities(max_classification="public")
    tenant = uuid.uuid4()
    async with _http() as http:
        r = await http.get(API, headers=_as(tenant, "anna"))
        assert r.json() == [
            {"id": "zz_nameless", "label": "zz_nameless", "carriesContent": True},
            {"id": CHANNEL, "label": "Zett Messenger", "carriesContent": False},
        ]
        await _links(app_session, http, tenant, "anna", "phone-anna")
        assert [x["label"] for x in await _mine(http, tenant, "anna")] == ["Zett Messenger"]
        r = await http.get(f"{API}/bindings", headers=_as(tenant, "boss", "org_admin"))
        assert [x["label"] for x in r.json()] == ["Zett Messenger"]


async def _told_of_the_takeover(app_session: AppSessionFactory) -> str:
    """Anna links the account Ben had; the notice Ben gets."""
    tenant = uuid.uuid4()
    async with _http() as http:
        await _links(app_session, http, tenant, "ben", "shared-phone")
        await _links(app_session, http, tenant, "anna", "shared-phone")
    await _delivered()
    async with app_session(tenant) as db:
        (notice,) = await db.scalars(
            select(m.MemberNotification).where(m.MemberNotification.kind == "messenger.link_ended")
        )
    return json.dumps(notice.body)


async def test_the_notice_of_a_takeover_calls_the_messenger_by_its_label(
    app_session: AppSessionFactory, _a_capa: None
) -> None:
    body = await _told_of_the_takeover(app_session)
    assert "(Zett Messenger)" in body
    assert CHANNEL not in body


async def test_the_notice_of_a_takeover_names_the_id_where_there_is_no_label(
    app_session: AppSessionFactory,
) -> None:
    assert f"({CHANNEL})" in await _told_of_the_takeover(app_session)
