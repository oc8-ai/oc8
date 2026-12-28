"""Who is told that the list in "Who's who" is another one now, while people are hidden."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text

from oc8 import models as m
from oc8.authz.scope import subject_uuid_for
from oc8.backup import service as backup
from oc8.directory import hiding, source, sync
from oc8.directory.hiding import entry_key, hide
from oc8.notifications import delivery, events, service
from oc8.world.own.contract import ScopeMissing
from oc8.world.sources import login_edited
from tests.backup.test_oscar_chats_stay_out import _export
from tests.directory.test_source import (
    MINUTE,
    _accept,
    _admin,
    _many,
    _remove_login,
    _restore,
    _switch,
)
from tests.directory.test_store import _with_rows
from tests.directory.there import DAY, NOW, Fetching

pytestmark = pytest.mark.asyncio

KIND = "directory.changed_over"
HOUR = dt.timedelta(hours=1)
ELSEWHERE = "22222222-2222-4222-8222-222222222222"


async def _delivered() -> None:
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks))


@pytest.fixture(autouse=True)
async def sent(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    async def deliver(**said: Any) -> None:
        calls.append(said)

    monkeypatch.setattr(delivery, "deliver", deliver)
    yield calls
    await _delivered()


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


async def _changed_at(one: Fetching) -> dt.datetime | None:
    async with one.acme.app_session(one.acme.tenant) as db:
        found: dt.datetime | None = await db.scalar(select(m.DirectoryChangedOver.changed_at))
        return found


async def _told(one: Fetching, *, after: dt.timedelta = HOUR) -> list[m.MemberNotification]:
    """What the scheduler tells so long after the change, which is read then."""
    changed = await _changed_at(one)
    await sync.tell_changed_over(one.acme.tenant, now=(changed or NOW) + after)
    await _delivered()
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
    assert await _told(fetching) == [] and await _changed_at(fetching) is None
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


async def test_one_notice_once_the_new_list_is_there(
    fetching: Fetching, admin: uuid.UUID, sent: list[dict[str, Any]]
) -> None:
    fetching.there.people_ = _many(3)
    await fetching.read()
    await _hide_somebody(fetching)
    await _lead_elsewhere(fetching, say=True)
    during: list[Any] = []

    async def before(n: int) -> None:
        during.append(await _told(fetching, after=MINUTE))

    fetching.there.before = before
    assert await _told(fetching, after=MINUTE) == []
    assert await fetching.read(NOW + MINUTE) == "ready"
    assert during and not any(during)
    assert len(await _told(fetching, after=MINUTE)) == 1
    assert len(sent) == 1


@pytest.mark.parametrize("how", ["failed", "needs_consent"])
async def test_it_does_not_wait_for_ever(fetching: Fetching, admin: uuid.UUID, how: str) -> None:
    fetching.there.people_ = _many(3)
    await fetching.read()
    await _hide_somebody(fetching)
    await _lead_elsewhere(fetching, say=True)
    fetching.there.fail(RuntimeError() if how == "failed" else ScopeMissing())
    assert await fetching.read() == how
    if how == "failed":
        assert await _told(fetching, after=HOUR - MINUTE) == []
        assert len(await _told(fetching, after=HOUR)) == 1
    else:
        # Not read before somebody consents.
        assert len(await _told(fetching, after=MINUTE)) == 1


async def test_nobody_is_told_once_nobody_is_hidden_any_more(
    fetching: Fetching, admin: uuid.UUID
) -> None:
    await _hide_somebody(fetching)
    fetching.there.people_ = _many(3)
    await fetching.read()
    async with fetching.acme.app_session(fetching.acme.tenant) as db:
        await db.execute(delete(m.DirectoryHidden))
    assert await _changed_at(fetching) is not None
    assert await _told(fetching) == [] and await _changed_at(fetching) is None


async def test_what_breaks_off_is_told_the_next_time(
    fetching: Fetching, admin: uuid.UUID, monkeypatch: pytest.MonkeyPatch, sent: list[Any]
) -> None:
    await _hide_somebody(fetching)
    fetching.there.people_ = _many(3)
    await fetching.read()

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError

    with monkeypatch.context() as patched:
        patched.setattr(events, "notify", broken)
        with pytest.raises(RuntimeError):
            await _told(fetching)
    assert await _changed_at(fetching) is not None
    assert len(await _told(fetching)) == len(sent) == 1


async def test_it_changes_again_while_is_looked_who_to_tell(
    fetching: Fetching, admin: uuid.UUID, monkeypatch: pytest.MonkeyPatch, sent: list[Any]
) -> None:
    """Each member is looked at on their own, which takes long with 20,000. Nobody who
    changes the list waits for that."""
    await _hide_somebody(fetching)
    fetching.there.people_ = _many(3)
    await fetching.read()
    holders = events._holders

    async def slow(*asked: Any) -> list[uuid.UUID]:
        async with asyncio.timeout(20):
            await _switch(fetching, False)
        return await holders(*asked)

    with monkeypatch.context() as patched:
        patched.setattr(events, "_holders", slow)
        assert await _told(fetching) == []
    assert await _changed_at(fetching) is not None
    assert len(await _told(fetching)) == len(sent) == 1


async def test_two_who_tell_at_once_tell_once(
    fetching: Fetching, admin: uuid.UUID, sent: list[Any]
) -> None:
    await _hide_somebody(fetching)
    fetching.there.people_ = _many(3)
    await fetching.read()
    changed = await _changed_at(fetching)
    assert changed is not None
    await asyncio.gather(
        *(sync.tell_changed_over(fetching.acme.tenant, now=changed + HOUR) for _ in range(3))
    )
    await _delivered()
    assert len(sent) == 1


async def test_the_runner_tells(
    fetching: Fetching, admin: uuid.UUID, monkeypatch: pytest.MonkeyPatch, sent: list[Any]
) -> None:
    monkeypatch.setattr(sync, "TICK_S", 0.05)
    await _hide_somebody(fetching)
    fetching.there.people_ = _many(2)
    stop = asyncio.Event()

    def ours() -> list[Any]:
        # The runner looks at every organisation there is, those of other tests too.
        return [one for one in sent if one["tenant_id"] == fetching.acme.tenant]

    running = asyncio.create_task(sync.run_directory_sync(stop))
    try:
        async with asyncio.timeout(20):
            while not ours():  # noqa: ASYNC110
                await asyncio.sleep(0.05)
    finally:
        stop.set()
        await running
    assert len(ours()) == 1 and await _changed_at(fetching) is None


async def test_a_reading_that_cannot_begin_keeps_nobody_from_being_told(
    fetching: Fetching, admin: uuid.UUID, monkeypatch: pytest.MonkeyPatch, sent: list[Any]
) -> None:
    await _hide_somebody(fetching)
    fetching.there.people_ = _many(2)
    await fetching.read()

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError

    monkeypatch.setattr(sync, "read_directory", broken)
    await sync._guarded(fetching.acme.tenant, asyncio.Semaphore(1))
    await _delivered()
    assert len(sent) == 1


async def test_a_restore_and_the_telling_do_not_wait_for_one_another(
    fetching: Fetching, admin: uuid.UUID, monkeypatch: pytest.MonkeyPatch, sent: list[Any]
) -> None:
    """A notice needs the rows of the members, which a restore replaces before it notes
    the change."""
    await _hide_somebody(fetching)
    fetching.there.people_ = _many(3)
    await fetching.read()
    data = await _export(fetching.acme.app_session, fetching.acme.tenant)
    changed = await _changed_at(fetching)
    assert changed is not None
    telling: list[asyncio.Task[None]] = []

    async def waiting() -> bool:
        async with fetching.acme.app_session(fetching.acme.tenant) as db:
            found = await db.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
        return bool(found)

    async def members_replaced(*asked: Any) -> None:
        telling.append(
            asyncio.create_task(sync.tell_changed_over(fetching.acme.tenant, now=changed + HOUR))
        )
        async with asyncio.timeout(20):
            while not await waiting():  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        await hiding.settle(*asked)

    monkeypatch.setattr(backup, "settle", members_replaced)
    restored = await asyncio.gather(_restore(fetching, data), return_exceptions=True)
    told = await asyncio.gather(*telling, return_exceptions=True)
    assert [*restored, *told] == [None, None]
    # Of the change that the restore was.
    await _delivered()
    assert sent == [] and len(await _told(fetching)) == len(sent) == 1


async def test_a_restore_takes_nobody_who_was_fetched_from_an_archive(
    fetching: Fetching, admin: uuid.UUID
) -> None:
    """No backup has them. By one that somebody wrote the list does not change over."""
    acme = fetching.acme
    await _hide_somebody(fetching)
    await acme.entry("Carl", there="carl")
    await acme.entry("Dora", there="dora")
    data = _with_rows(
        await _export(acme.app_session, acme.tenant),
        "directory_person",
        lambda row: {**row, "source": "microsoft"} if row["there"] == "dora" else row,
    )
    async with acme.app_session(acme.tenant) as db:
        done = await backup.restore_from_archive(
            db,
            tenant_id=acme.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
    assert (done.tables["directory_person"], done.directory_left_out) == (1, 0)
    assert await _changed_at(fetching) is None


async def test_that_people_are_hidden_is_told_only_in_the_app(
    fetching: Fetching, admin: uuid.UUID, sent: list[dict[str, Any]]
) -> None:
    await _hide_somebody(fetching)
    fetching.there.people_ = _many(3)
    await fetching.read()
    [told] = await _told(fetching)
    assert "hidden" in told.body["en"] and "ausgeblendet" in told.body["de"]
    [out] = sent
    neutral = "In „Wer ist wer“ gibt es etwas zu prüfen."
    assert out["quiet_push"] is True
    assert out["neutral_text"] == out["messenger_text"] == neutral


async def test_each_change_has_a_time_of_its_own(fetching: Fetching) -> None:
    """Not the one its transaction began at: it may have waited for another change."""
    await _hide_somebody(fetching)
    fetching.there.people_ = _many(2)
    await fetching.read()
    async with fetching.acme.app_session(fetching.acme.tenant) as db:
        began = await db.scalar(select(func.now()))
        await source.switch(db, _admin(fetching.acme.tenant), on=False)
    changed = await _changed_at(fetching)
    assert began is not None and changed is not None and changed > began
