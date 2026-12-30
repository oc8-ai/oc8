"""The bell keeps a notice as it was written; what a run said that read a system an
administrator blocks is left out when it is listed, and is there again afterwards."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import notify_owner
from oc8.data_rights import results
from oc8.notifications.events import BLOCKED, MAYBE_BLOCKED, on_clarification_created
from oc8.notifications.service import notify
from tests.conftest import AppSessionFactory
from tests.connections.closed_words import WORDS, ClosedWords, closed_words

pytestmark = pytest.mark.usefixtures("redis_url")

BLOCKED_TEXT = {"en": BLOCKED[0], "de": BLOCKED[1]}


async def _bell(one: ClosedWords) -> list[dict[str, Any]]:
    async with one.client() as http:
        page = (await http.get("/notifications")).json()
        assert (await http.get("/notifications/unread-count")).json()["count"] == len(page["items"])
        items: list[dict[str, Any]] = page["items"]
        return items


def _words(items: list[dict[str, Any]]) -> bool:
    return WORDS in json.dumps(items, ensure_ascii=False)


async def test_a_question(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    async with app_session(one.tenant) as db:
        asked = m.Clarification(
            tenant_id=one.tenant,
            run_id=one.run_id,
            agent_id=one.office.assistant_id,
            question=WORDS,
        )
        db.add(asked)
        await db.flush()
        await on_clarification_created(db, await db.get_one(m.AgentRun, one.run_id), asked)
    before = await _bell(one)
    assert _words(before)
    await one.block()
    [row] = await _bell(one)
    assert (row["body"], row["title"], row["link"]) == (
        BLOCKED_TEXT,
        before[0]["title"],
        before[0]["link"],
    )
    await one.unblock()
    assert await _bell(one) == before


async def _agent_writes(one: ClosedWords) -> uuid.UUID:
    """An agent Oscar handed work to: its run took over what his had read."""
    async with one.app_session(one.tenant) as db:
        agent = m.Agent(tenant_id=one.tenant, department_id=one.office.department_id, name="Bilanz")
        db.add(agent)
        await db.flush()
        run = m.AgentRun(
            tenant_id=one.tenant,
            agent_id=agent.id,
            source="chat",
            state="running",
            context={
                "data_areas": [one.entry],
                "chat_session_id": str(one.office.admin.session_id),
                "for_member": str(one.office.admin.member_id),
                "originating_operator": one.office.admin.subject,
            },
        )
        db.add(run)
        await db.flush()
        said = {"title": WORDS, "text": WORDS, "link": "/knowledge?q=Meier"}
        await notify_owner.send(
            db,
            tenant_id=one.tenant,
            agent=agent,
            run=run,
            arguments=said,
            originating_operator=None,
            frame={},
            narrowing={},
        )
        return agent.id


async def test_a_message_of_an_agent(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    agent_id = await _agent_writes(one)
    before = await _bell(one)
    assert _words(before)
    await one.block()
    [row] = await _bell(one)
    assert not _words([row])
    assert (row["body"], row["link"]) == (BLOCKED_TEXT, f"/agents/{agent_id}?tab=live")
    await one.unblock()
    assert await _bell(one) == before


async def test_a_message_nobody_can_tell_the_run_of(app_session: AppSessionFactory) -> None:
    """From before a notice named its run."""
    one = await closed_words(app_session)
    await _agent_writes(one)
    async with app_session(one.tenant) as db:
        (await db.scalars(select(m.MemberNotification))).one().run_id = None
    assert _words(await _bell(one))
    await one.block()
    [row] = await _bell(one)
    assert not _words([row])
    assert row["body"] == {"en": MAYBE_BLOCKED[0], "de": MAYBE_BLOCKED[1]}


async def test_the_failure_of_a_flow(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    async with app_session(one.tenant) as db:
        flow = m.Flow(tenant_id=one.tenant, name="Angebote")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=one.tenant, flow_id=flow.id, semver="1.0.0", spec={}, artifact_hash=b"x"
        )
        db.add(version)
        await db.flush()
        run = m.FlowRun(
            tenant_id=one.tenant,
            flow_version_id=version.id,
            status="failed",
            context={"stages": {"s": {"run_id": str(one.run_id)}}},
        )
        db.add(run)
        await db.flush()
        await notify(
            db,
            tenant_id=one.tenant,
            member_ids=[one.office.admin.member_id],
            kind="flow.finished",
            subject_id=run.id,
            title=("Flow 'Angebote' failed", "Flow 'Angebote' fehlgeschlagen"),
            body=(WORDS, WORDS),
            link=f"/flows?runId={run.id}",
        )
    before = await _bell(one)
    await one.block()
    [row] = await _bell(one)
    assert (row["body"], row["title"]) == (BLOCKED_TEXT, before[0]["title"])


async def test_the_page_asks_once(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    asked: list[int] = []
    real = results.closed_runs

    async def counted(db: AsyncSession, run_ids: Any, *, tenant_id: uuid.UUID) -> Any:
        asked.append(1)
        return await real(db, run_ids, tenant_id=tenant_id)

    for _ in range(3):
        await _agent_writes(one)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(results, "closed_runs", counted)
        async with one.client() as http:
            assert len((await http.get("/notifications")).json()["items"]) == 3
    assert len(asked) <= 1
