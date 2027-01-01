"""What Oscar proposed with words of a system an administrator blocked since: nobody reads it
and it is not applied, at any door; it can be rejected, and is whole when the block ends."""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from oc8 import models as m
from oc8.api.mcp_external import _call_tool
from oc8.auth import Principal
from oc8.copilot.models import CopilotProposal
from oc8.copilot.proposals import create_proposal
from oc8.copilot.solution_triggers import create_draft_triggers
from oc8.copilot.solutions import create_solution_proposal
from oc8.data_rights import results
from tests.api.test_copilot_solutions_api import _payload
from tests.conftest import AppSessionFactory
from tests.connections.closed_words import WORDS, ClosedWords, closed_words

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


async def _mission(one: ClosedWords) -> tuple[uuid.UUID, uuid.UUID]:
    """A change of an agent's mission, and the agent."""
    async with one.app_session(one.tenant) as db:
        agent = m.Agent(
            tenant_id=one.tenant,
            department_id=one.office.department_id,
            name="Ziel",
            mission="alt",
        )
        db.add(agent)
        await db.flush()
        oscar = Principal(
            subject=str(one.office.assistant_id), tenant_id=one.tenant, role="agent", kind="agent"
        )
        change = {"type": "agent.mission.set", "agentId": str(agent.id), "mission": WORDS}
        proposal = await create_proposal(db, oscar, [change], link={"run_id": str(one.run_id)})
        return proposal.id, agent.id


async def _solution(one: ClosedWords) -> uuid.UUID:
    async with one.app_session(one.tenant) as db:
        payload = _payload(one.office)
        payload["agents"][0]["operations"][0]["mission"] = WORDS
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="admin", tenant_id=one.tenant, role="org_admin"),
            member=await db.get_one(m.OrgMember, one.office.admin.member_id),
            session_id=one.office.admin.session_id,
            payload=payload,
            now=dt.datetime.now(tz=dt.UTC),
        )
        (await db.get_one(CopilotProposal, proposal.id)).run_id = one.run_id
        return proposal.id


async def test_a_change_is_neither_shown_nor_applied(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    pid, agent_id = await _mission(one)
    async with one.client() as http:
        assert WORDS in (await http.get("/copilot/proposals")).text
        await one.block()
        [listed] = (await http.get("/copilot/proposals")).json()
        alone = (await http.get(f"/copilot/proposals/{pid}")).json()
        assert listed == alone
        assert listed == {
            "id": str(pid),
            "status": "draft",
            "revision": 1,
            "refusal": "system_blocked",
            "awaitingPublish": [],
            "operations": [],
            "hiddenBecause": "blocked",
        }
        yes = await http.post(f"/copilot/proposals/{pid}/apply")
        assert yes.status_code == 409
        assert yes.json()["detail"].endswith(": system_blocked")
        async with app_session(one.tenant) as db:
            assert (await db.get_one(m.Agent, agent_id)).mission == "alt"
        await one.unblock()
        assert WORDS in (await http.get(f"/copilot/proposals/{pid}")).text
        assert (await http.post(f"/copilot/proposals/{pid}/apply")).status_code == 200


async def test_an_outside_program_is_told_no_more(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    pid, _ = await _mission(one)
    asked = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    admin = Principal(subject="admin", tenant_id=one.tenant, role="org_admin")

    async def ask(tool: str, **arguments: str) -> tuple[bool, Any]:
        async with app_session(one.tenant) as db:
            said = await _call_tool(asked, db, admin, name=tool, arguments=arguments)
        text = said["content"][0]["text"]
        return said["isError"], text if said["isError"] else json.loads(text)

    _, [open_] = await ask("copilot_list_proposals")
    assert open_["operations"] and open_["hiddenBecause"] is None
    await one.block()
    closed = {
        "id": str(pid),
        "status": "draft",
        "revision": 1,
        "operations": [],
        "hiddenBecause": "blocked",
    }
    assert await ask("copilot_list_proposals") == (False, [closed])
    assert await ask("copilot_review_proposal", proposalId=str(pid)) == (False, closed)
    refused, why = await ask("copilot_apply_proposal", proposalId=str(pid))
    assert refused and why.endswith(": system_blocked")
    _, no = await ask("copilot_reject_proposal", proposalId=str(pid))
    assert no == {**closed, "status": "rejected", "revision": 2}


async def test_the_list_asks_once(app_session: AppSessionFactory) -> None:
    """Whether it is blocked, for the list and not for each row."""
    one = await closed_words(app_session)
    await _mission(one)
    async with one.client() as http:
        with _asked_for_blocks() as first:
            await http.get("/copilot/proposals")
        await _mission(one)
        await _mission(one)
        with _asked_for_blocks() as more:
            assert len((await http.get("/copilot/proposals")).json()) == 3
    assert (len(first), len(more)) == (1, 1)


@contextmanager
def _asked_for_blocks() -> Iterator[list[int]]:
    asked: list[int] = []
    real = results.closed_runs

    async def counted(db: AsyncSession, run_ids: Any, *, tenant_id: uuid.UUID) -> Any:
        asked.append(1)
        return await real(db, run_ids, tenant_id=tenant_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(results, "closed_runs", counted)
        yield asked


async def test_a_change_can_be_rejected(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    pid, _ = await _mission(one)
    await one.block()
    async with one.client() as http:
        no = await http.post(f"/copilot/proposals/{pid}/reject")
    assert no.status_code == 200
    assert (no.json()["status"], no.json()["hiddenBecause"]) == ("rejected", "blocked")
    assert WORDS not in no.text and no.json()["operations"] == []


async def test_a_solution_is_neither_shown_nor_applied(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    pid = await _solution(one)
    async with one.client() as http:
        assert WORDS in (await http.get(f"/copilot/solutions/{pid}")).text
        await one.block()
        card = (await http.get(f"/copilot/solutions/{pid}")).json()
        assert WORDS not in json.dumps(card, ensure_ascii=False)
        assert card["hiddenBecause"] == "blocked"
        assert (card["parts"], card["summary"], card["mayApply"]) == ([], "", False)
        yes = await http.post(f"/copilot/solutions/{pid}/apply", json={})
        assert (yes.status_code, yes.json()["detail"]["error"]) == (409, "solution:system_blocked")
        async with app_session(one.tenant) as db:
            assert not list(await db.scalars(select(m.Agent).where(m.Agent.mission == WORDS)))
        await one.unblock()
        assert WORDS in (await http.get(f"/copilot/solutions/{pid}")).text


async def test_the_draft_of_an_applied_solution_waits_too(app_session: AppSessionFactory) -> None:
    """The flow it left for the editor, and the triggers its first publish creates."""
    one = await closed_words(app_session)
    pid = await _solution(one)
    async with app_session(one.tenant) as db:
        flow = m.Flow(tenant_id=one.tenant, name="F")
        db.add(flow)
        proposal = await db.get_one(CopilotProposal, pid)
        proposal.status = "applied"
        trigger = {"index": 0, "kind": "cron", "name": WORDS, "cronExpression": "0 7 * * *"}
        spec = {"id": "f", "stages": [{"id": "s", "title": WORDS}]}
        proposal.result = {
            **proposal.result,
            "flowDraft": {"spec": spec, "triggers": [trigger]},
        }
        await db.flush()
        flow_id = flow.id
    await one.block()
    async with one.client() as http:
        draft = await http.get(f"/copilot/flow-drafts/{pid}")
        assert (draft.status_code, WORDS in draft.text) == (409, False)
    async with app_session(one.tenant) as db:
        [said] = await create_draft_triggers(
            db,
            principal=Principal(subject="admin", tenant_id=one.tenant, role="org_admin"),
            member=await db.get_one(m.OrgMember, one.office.admin.member_id),
            proposal_id=pid,
            flow=await db.get_one(m.Flow, flow_id),
            now=dt.datetime.now(tz=dt.UTC),
        )
        assert (said["status"], WORDS in json.dumps(said, ensure_ascii=False)) == ("skipped", False)
        assert not list(await db.scalars(select(m.Trigger).where(m.Trigger.flow_id == flow_id)))
