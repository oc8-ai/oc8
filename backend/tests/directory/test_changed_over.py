"""Who is told that the list in "Who's who" is another one now, while people are hidden."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.authz.scope import subject_uuid_for
from oc8.directory import source
from oc8.directory.hiding import entry_key, hide
from oc8.notifications import delivery, events
from oc8.realtime import emit
from oc8.world.sources import login_edited
from tests.backup.test_oscar_chats_stay_out import _export
from tests.directory.test_source import (
    _accept,
    _admin,
    _many,
    _remove_login,
    _restore,
    _switch,
)
from tests.directory.there import DAY, NOW, Fetching

pytestmark = pytest.mark.asyncio

KIND = "directory.changed_over"
ELSEWHERE = "22222222-2222-4222-8222-222222222222"


async def _settled() -> None:
    while emit._after_commit_tasks:
        await asyncio.gather(*list(emit._after_commit_tasks))


@pytest.fixture(autouse=True)
async def sent(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    async def deliver(**said: Any) -> None:
        calls.append(said)

    monkeypatch.setattr(delivery, "deliver", deliver)
    yield calls
    await _settled()


@pytest.fixture
async def admin(fetching: Fetching) -> uuid.UUID:
    """Who switches it off in these tests. Beside them somebody who does not manage the
    members."""
    await fetching.acme.member("Ben", last_token_role="member")
    return await fetching.acme.member(
        "Anna", subject="admin", subject_uuid=subject_uuid_for("admin"), last_token_role="org_admin"
    )


async def _hide_somebody(one: Fetching) -> None:
    async with one.acme.app_session(one.acme.tenant) as db:
        await hide(db, one.acme.tenant, entry_key("microsoft", "gone"))


async def _told(one: Fetching) -> list[m.MemberNotification]:
    """What was told since it was last looked, which is read then."""
    await _settled()
    async with one.acme.app_session(one.acme.tenant) as db:
        row = m.MemberNotification
        rows = list(await db.scalars(select(row).where(row.read_at.is_(None))))
        for found in rows:
            found.read_at = NOW
    return rows


async def _lead_elsewhere(one: Fetching, *, say: bool) -> None:
    async with one.acme.app_session(one.acme.tenant) as db:
        login = await db.get_one(m.OAuthConnection, one.login)
        login.azure_tenant_id = ELSEWHERE
        if say:
            await login_edited(db, login)


async def _change_over(one: Fetching, how: str) -> None:
    if how == "first reading":
        assert await one.read() == "ready"
    elif how == "switched off":
        await _switch(one, False)
    elif how == "login removed":
        await _remove_login(one)
    elif how == "led elsewhere":
        await _lead_elsewhere(one, say=True)
    elif how == "led elsewhere without a word":
        await _lead_elsewhere(one, say=False)
        one.there.fail(RuntimeError())
        assert await one.read(NOW + DAY) == "failed"
    else:
        await _restore(one, await _export(one.acme.app_session, one.acme.tenant))


WAYS = (
    "first reading",
    "switched off",
    "login removed",
    "led elsewhere",
    "led elsewhere without a word",
    "restored",
)


@pytest.mark.parametrize("how", WAYS)
async def test_who_manages_the_members_is_told_once(
    fetching: Fetching, admin: uuid.UUID, sent: list[dict[str, Any]], how: str
) -> None:
    fetching.there.people_ = _many(7)
    if how != "first reading":
        await fetching.read()
    await _hide_somebody(fetching)
    assert await _told(fetching) == [] and sent == []
    await _change_over(fetching, how)
    [told] = await _told(fetching)
    assert (told.kind, told.member_id, told.link) == (KIND, admin, "/directory")
    assert [(one["kind"], one["member_ids"]) for one in sent] == [(KIND, [admin])]
    # Neither how many nor who.
    said = str((told.title, told.body))
    assert not any(one.isdigit() for one in said) and "Person 0" not in said


@pytest.mark.parametrize("how", WAYS)
async def test_nobody_is_told_while_nobody_is_hidden(
    fetching: Fetching, admin: uuid.UUID, how: str
) -> None:
    fetching.there.people_ = _many(3)
    if how != "first reading":
        await fetching.read()
    await _change_over(fetching, how)
    assert await _told(fetching) == []


async def test_what_leaves_the_list_as_it_is_tells_nobody(
    fetching: Fetching, admin: uuid.UUID
) -> None:
    await _hide_somebody(fetching)
    # Nobody was fetched, before or after.
    assert await fetching.read() == "ready"
    await _restore(fetching, await _export(fetching.acme.app_session, fetching.acme.tenant))
    await _switch(fetching, False)
    await _switch(fetching, True)
    assert await _told(fetching) == []
    fetching.there.people_ = _many(4)
    await fetching.read()
    assert len(await _told(fetching)) == 1
    # Others were, but it is the same list.
    fetching.there.people_ = _many(4, first=2)
    assert await fetching.read(NOW + DAY) == "ready"
    fetching.there.people_ = _many(1)
    assert await fetching.read(NOW + 2 * DAY) == "asks"
    assert await _accept(fetching, 1)
    assert await fetching.read(NOW + 2 * DAY) == "ready"
    assert await _told(fetching) == []


async def test_a_change_that_was_taken_back_tells_nobody(
    fetching: Fetching, admin: uuid.UUID
) -> None:
    fetching.there.people_ = _many(3)
    await fetching.read()
    await _hide_somebody(fetching)
    with pytest.raises(RuntimeError):
        async with fetching.acme.app_session(fetching.acme.tenant) as db:
            await source.switch(db, _admin(fetching.acme.tenant), on=False)
            raise RuntimeError
    assert await _told(fetching) == []


async def test_nobody_waits_until_all_members_were_looked_at(
    fetching: Fetching, admin: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each is looked at on their own, which takes long with 20,000."""
    fetching.there.people_ = _many(3)
    await fetching.read()
    await _hide_somebody(fetching)
    looking, go_on, holders = asyncio.Event(), asyncio.Event(), events._holders

    async def slow(*asked: Any) -> list[uuid.UUID]:
        looking.set()
        await go_on.wait()
        return await holders(*asked)

    monkeypatch.setattr(events, "_holders", slow)
    async with asyncio.timeout(20):
        await _switch(fetching, False)
        await looking.wait()
        # Neither is anything of the directory held meanwhile.
        await _switch(fetching, True)
        assert await fetching.read(NOW + DAY) == "ready"
        go_on.set()
        assert {one.kind for one in await _told(fetching)} == {KIND}
