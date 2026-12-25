"""The lists over many runs show each person exactly what they showed before
they read `agent_run.data_mark` (migration 0189): the queries of then, kept in
`before_mark`, and those of now give the same rows over the same mixed runs."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text

from oc8 import models as m
from oc8.chat.live import live_timeline
from oc8.data_rights import results, touched
from oc8.data_rights.asker import AUTOMATIC, UNIDENTIFIED, Asker
from oc8.data_rights.touched import AREAS_KEY, READ_BY_KEY, UNASKED_KEY, run_mark
from oc8.runtime.person import _WHOSE_KEYS, whose_run, whose_runs
from tests.connections.helpers import api
from tests.data_rights import before_mark as before
from tests.data_rights.mixed_runs import ROLES, RUNS, Filled, filled

__all__ = ["filled"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


async def test_the_mark_holds_what_the_context_says(filled: Filled) -> None:
    async with filled.world.app_session(filled.world.tenant) as db:
        rows = (await db.execute(select(m.AgentRun.context, run_mark()))).all()
    kept = {AREAS_KEY, READ_BY_KEY, UNASKED_KEY, *_WHOSE_KEYS}
    assert len(rows) == RUNS
    for context, mark in rows:
        expected = {key: context[key] for key in kept if key in context}
        assert mark == (expected if "data_areas" in context else None)


@pytest.mark.parametrize("who", ["ben", "boss", "aud", "eva", None])
async def test_the_same_runs_are_readable(filled: Filled, who: str | None) -> None:
    member_id = filled.people[who] if who else None
    context = m.AgentRun.context.expression
    file, of_file = m.FileAttachment, m.FileAttachment.data_rights.expression
    async with filled.world.app_session(filled.world.tenant) as db:
        for among in ((), (m.AgentRun.agent_id == filled.agents[1].id,)):
            assert await touched.distinct_entries(
                db, run_mark(), *among
            ) == await before.distinct_entries(db, context, *among)
            then = await before.readable_runs(db, *among, member_id=member_id)
            now = await results.readable_runs(db, *among, member_id=member_id)
            assert "agent_run.context" not in str(now)  # which holds the transcript
            shown = set(await db.scalars(select(m.AgentRun.id).where(*among, now)))
            assert shown == set(await db.scalars(select(m.AgentRun.id).where(*among, then)))
            # And the check on loaded runs agrees with both, but for entries
            # that are no list, which the queries alone withhold.
            runs = [
                run
                for run in await db.scalars(select(m.AgentRun).where(*among))
                if isinstance(run.context.get(AREAS_KEY, []), list)
            ]
            hidden = await results.hidden_runs(db, runs, member_id=member_id)
            by_id = await results.hidden_among(db, [run.id for run in runs], member_id=member_id)
            assert hidden == by_id == {run.id for run in runs} - shown
            assert 0 < len(hidden) < len(runs)
        # By the entries of rows joined to their run.
        joined = select(file.id).join(m.AgentRun, m.AgentRun.id == file.owner_id)
        mine = file.owner_id.is_not(None)
        then = await before.readable_runs(db, mine, member_id=member_id, stored=of_file)
        now = await results.readable_runs(db, mine, member_id=member_id, stored=of_file)
        files = set(await db.scalars(joined.where(now)))
        assert files == set(await db.scalars(joined.where(then)))
        assert 0 < len(files) < RUNS


@pytest.mark.parametrize("who", ["ben", "boss", "aud", "eva", None])
async def test_the_same_entries_are_seen(filled: Filled, who: str | None) -> None:
    member_id = filled.people[who] if who else None
    async with filled.world.app_session(filled.world.tenant) as db:
        then = await before.sight(db, member_id=member_id, entries=filled.entries)
        assert await touched.sight(db, member_id=member_id, entries=filled.entries) == then
        for agent in filled.agents:
            old = await before.sight(db, member_id=member_id, entries=filled.entries, agent=agent)
            assert old.seen == await touched.seen_entries(
                db, member_id=member_id, entries=filled.entries, agent=agent
            )
    # The member's team has releases, the administrator none.
    if who == "ben":
        assert len(then.seen) == 5 and then.through
    if who == "boss":
        assert len(then.seen) == 2 and not then.through


async def test_the_same_runs_are_recalled(filled: Filled) -> None:
    context = m.AgentRun.context.expression
    everybody = [Asker("person", person) for person in filled.people.values()]
    async with filled.world.app_session(filled.world.tenant) as db:
        for asker in (*everybody, AUTOMATIC, UNIDENTIFIED):
            for agent in filled.agents:
                found = []
                for stored in (context, run_mark()):
                    may = await results.recallable(db, stored, agent=agent, asker=asker)
                    found.append(set(await db.scalars(select(m.AgentRun.id).where(may))))
                assert found[0] == found[1] and found[0]


async def test_every_run_is_the_same_persons(filled: Filled) -> None:
    async with filled.world.app_session(filled.world.tenant) as db:
        runs = list(await db.scalars(select(m.AgentRun)))
        ids = [run.id for run in runs]
        now = await whose_runs(db, ids)
        assert now == await before.whose_runs(db, ids)
        for run in runs[:60]:
            assert now[run.id] == await whose_run(db, run)
    assert len({whose.member_id for whose in now.values()}) == len(filled.people) + 1


@pytest.mark.parametrize("who", list(ROLES))
async def test_the_feeds_show_the_same_lines(filled: Filled, who: str) -> None:
    member_id, tenant = filled.people[who], filled.world.tenant
    async with api() as c:
        for limit in (7, 100):
            feed = await c.get(f"/api/v1/activity?limit={limit}", headers=filled.headers(who))
            page = await c.get(f"/api/v1/reports?limit={limit}", headers=filled.headers(who))
            seen = await c.get("/api/v1/agents?limit=200", headers=filled.headers(who))
            assert (feed.status_code, page.status_code, seen.status_code) == (200, 200, 200)
            async with filled.world.app_session(tenant) as db:
                lines = await before.activity(db, tenant=tenant, member_id=member_id, limit=limit)
                reports = await before.reports(
                    db,
                    agents=[agent.id for agent in filled.agents],
                    member_id=member_id,
                    limit=limit,
                )
            assert [line["id"] for line in feed.json()] == [str(line) for line in lines]
            assert [one["runId"] for one in page.json()] == [str(run) for run in reports]
            assert len(lines) == limit


@pytest.mark.parametrize("who", ["ben", "boss", "aud", "eva"])
async def test_the_timeline_pages_through_the_same_runs(filled: Filled, who: str) -> None:
    async with filled.world.app_session(filled.world.tenant) as db:
        member = await db.get_one(m.OrgMember, filled.people[who])
        for agent in filled.agents:
            session = m.ChatSession(
                tenant_id=member.tenant_id, agent_id=agent.id, member_id=member.id, kind="live"
            )
            db.add(session)
            await db.flush()
            for all_runs, reaches_runs in ((False, False), (False, True), (True, True)):
                kind = {"all_runs": all_runs, "reaches_runs": reaches_runs}
                paged: list[uuid.UUID] = []
                at, last = None, None
                while page := await live_timeline(
                    db,
                    member=member,
                    agent=agent,
                    session=session,
                    before=at,
                    before_id=last,
                    limit=3,
                    **kind,
                ):
                    paged += [item.id for item in reversed(page)]
                    at, last = page[0].at, page[0].id
                assert paged == await before.timeline(db, agent=agent, member=member, **kind)


async def test_nobody_writes_the_mark_but_the_trigger(filled: Filled) -> None:
    """Forged, removed or left out: it says what the context says."""
    async with filled.world.app_session(filled.world.tenant) as db:
        marked = await db.scalar(select(m.AgentRun.id).where(run_mark().is_not(None)).limit(1))
        clear = await db.scalar(select(m.AgentRun.id).where(run_mark().is_(None)).limit(1))
        read = select(run_mark()).where(m.AgentRun.id == marked)
        stored = await db.scalar(read)
        for forged in ("NULL", "'{}'", """'{"data_areas": []}'"""):
            for run_id in (marked, clear):
                await db.execute(
                    text(f"UPDATE agent_run SET data_mark = {forged} WHERE id = :id"),
                    {"id": run_id},
                )
            assert await db.scalar(read) == stored
            of_clear = select(run_mark()).where(m.AgentRun.id == clear)
            assert await db.scalar(of_clear) is None
        await db.execute(
            text("UPDATE agent_run SET context = '{\"a\": 1}' WHERE id = :id"), {"id": marked}
        )
        kept = await db.scalar(read)
        assert kept["data_areas"] == stored["data_areas"]
