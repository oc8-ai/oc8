"""What Oscar proposed in one person's chat -- a department's goal, a dashboard's title, an
agent's rule -- is as sensitive in everybody's as what that chat had read."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import Principal
from oc8.channels.replies import classification_of
from oc8.copilot import proposals
from oc8.copilot.models import CopilotProposal
from oc8.copilot.proposals import apply_proposal, create_proposal
from oc8.data_rights.results import hidden_among
from oc8.data_rights.touched import (
    AREAS_KEY,
    CONFIDENTIAL_KNOWLEDGE,
    KNOWLEDGE_MARKS,
    OUTSIDE_WORDS,
    PRIVATE_WORDS,
    READ_BY_KEY,
    RESTRICTED_KNOWLEDGE,
    SAYS_KNOWLEDGE_KEY,
    entries_of,
    inherit_areas,
    read_by,
    readers_of,
)
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import BuilderOffice, builder_office, copilot_run
from tests.copilot.helpers import Seat
from tests.copilot.test_agent_guardrails_set import _not_understood
from tests.copilot.test_builder_boards import NOW, SPEC, _apply, _create, _producer

pytestmark = pytest.mark.asyncio

GOAL = "Win Heron back before the 4,200 are due"
#: Nothing of it is left in this one.
OWN = "Answer every customer within a day"


def _rule(text: str) -> dict[str, Any]:
    return {"id": "heron", "text": text, "scope": {"connection": "odoo"}}


def _brought(run: m.AgentRun, kind: str) -> frozenset[str]:
    """What the words brought: any pin of a department brings `PRIVATE_WORDS` itself."""
    return entries_of(run.context) - ({PRIVATE_WORDS} if kind == "goal in a pin" else set())


KINDS = ["goal", "goal in a pin", "title", "rule"]


@dataclass
class Words:
    """The lead's chat words something, and the administrator's asks for it."""

    db: AsyncSession
    office: BuilderOffice
    department: m.Department
    agent: m.Agent

    async def turn(self, seat: Seat, **context: Any) -> m.AgentRun:
        run, _task = await copilot_run(
            self.db, self.office, seat=seat, **{SAYS_KNOWLEDGE_KEY: True, **context}
        )
        return run

    async def proposed(self, kind: str, *entries: str, **context: Any) -> CopilotProposal:
        """Oscar proposes it in the lead's chat, and it is applied."""
        run = await self.turn(self.office.lead, **{AREAS_KEY: list(entries), **context})
        if kind == "title":
            return await self.board(run)
        change: dict[str, Any] = (
            {
                "type": "agent.guardrails.set",
                "agentId": str(self.agent.id),
                "upsert": [_rule(GOAL)],
            }
            if kind == "rule"
            else {
                "type": "department.update",
                "departmentId": str(self.department.id),
                "goal": GOAL,
            }
        )
        return await self.change(change, run)

    async def change(self, change: dict[str, Any], run: m.AgentRun | None) -> CopilotProposal:
        from oc8.audit.tool_calls import run_link

        tenant = self.office.tenant
        oscar = Principal(
            subject=str(self.office.assistant_id), tenant_id=tenant, role="agent", kind="agent"
        )
        # Who confirms it is who the chat belongs to.
        subject = (run.context or {})["originating_operator"] if run is not None else "admin"
        person = Principal(subject=subject, tenant_id=tenant, role="org_admin")
        proposal = await create_proposal(
            self.db,
            oscar if run is not None else person,
            [change],
            link=run_link(run.id, run.context) if run is not None else None,
        )
        assert (await apply_proposal(self.db, proposal.id, person)).status == "applied"
        return proposal

    async def board(self, run: m.AgentRun, title: str = GOAL) -> CopilotProposal:
        from oc8.authz.authority import authority_for_member, tenant_wide_read
        from oc8.authz.permissions import DEPARTMENT, VIEW, perm
        from oc8.authz.scope import scope_for_member
        from oc8.copilot.builder import create_builder_proposal

        lead = await self.db.get_one(m.OrgMember, self.office.lead.member_id)
        authority = await authority_for_member(self.db, lead, token_role="member")
        proposal = await create_builder_proposal(
            self.db,
            tenant_id=self.office.tenant,
            member=lead,
            scope=await scope_for_member(self.db, lead, token_role="member"),
            tenant_wide=tenant_wide_read(authority, perm(DEPARTMENT, VIEW)),
            session_id=self.office.lead.session_id,
            operations=[{**_create(self.agent, SPEC)[0], "title": title}],
            now=NOW,
            run_id=run.id,
        )
        await _apply(self.db, proposal, "lead")
        return proposal

    async def built(self, steps: list[dict[str, Any]], run: m.AgentRun) -> None:
        """A new agent of the administrator's, made with these steps before it."""
        from oc8.authz.scope import scope_for_member
        from oc8.copilot.builder import create_builder_proposal

        admin = await self.db.get_one(m.OrgMember, self.office.admin.member_id)
        agent = {"type": "agent.create", "ref": "$a", "departmentRef": "$dept", "name": "Nora"}
        proposal = await create_builder_proposal(
            self.db,
            tenant_id=self.office.tenant,
            member=admin,
            scope=await scope_for_member(self.db, admin, token_role="org_admin"),
            tenant_wide=True,
            may_create_departments=True,
            session_id=self.office.admin.session_id,
            operations=[*steps, {**agent, "mission": "Look after them"}],
            now=NOW,
            run_id=run.id,
        )
        await _apply(self.db, proposal, "admin")

    async def read(self, kind: str, says: str = "Heron") -> m.AgentRun:
        """The administrator's new chat is told it."""
        if kind == "goal in a pin":
            pin = {"kind": "department", "id": str(self.department.id)}
            run = await self.turn(self.office.admin, context_manifest=[pin])
            await inherit_areas(self.db, run)
            return run
        run = await self.turn(self.office.admin)
        if kind == "goal":
            told = await self.tool(run, "department_status", department_id=str(self.department.id))
        elif kind == "title":
            told = await self.tool(run, "builder_options", section="dashboards")
        else:
            told = await self.tool(run, "agent_status", agent_id=str(self.agent.id))
        assert says in told, told
        return run

    async def tool(self, run: m.AgentRun, name: str, **arguments: Any) -> str:
        from oc8.agent.control_tools import execute_control_tool
        from oc8.authz.pdp import Decision, Effect
        from oc8.copilot.builder_tools import execute_builder_tool
        from oc8.modelrouter import ToolCall

        call = ToolCall(id="1", name=name, arguments=arguments)
        whose: dict[str, Any] = {
            "tenant_id": self.office.tenant,
            "agent": await self.db.get_one(m.Agent, self.office.assistant_id),
            "task": await self.db.get_one(m.Task, run.task_id),
            "tc": call,
            "run_id": run.id,
        }
        out = await execute_builder_tool(self.db, **whose) or await execute_control_tool(
            self.db,
            **whose,
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
        )
        assert out is not None
        return out.output

    async def labelled_knowledge(self) -> None:
        self.db.add(
            m.KnowledgeBase(
                tenant_id=self.office.tenant,
                name="Plans",
                classification="confidential",
                embedding_model="nomic-embed-text",
            )
        )
        await self.db.flush()


@pytest.fixture(autouse=True)
def _goals_from_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """Oscar proposes no change of a goal any more (`OSCARS_KINDS`), but the goals he once
    changed are still there, and as sensitive as they were."""
    monkeypatch.setattr(proposals, "OSCARS_KINDS", proposals.OSCARS_KINDS | {"department.update"})


@pytest.fixture(autouse=True)
def _rules_stay_text() -> Iterator[None]:
    """No model reads a rule out of them."""
    with _not_understood():
        yield


@pytest.fixture
async def words(app_session: AppSessionFactory) -> AsyncIterator[Words]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _producer(db, office)
        department = await db.get_one(m.Department, office.department_id)
        yield Words(db, office, department, agent)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("entry", "answer"),
    [
        (CONFIDENTIAL_KNOWLEDGE, "confidential"),
        (RESTRICTED_KNOWLEDGE, "restricted"),
        ("odoo:sales", "confidential"),
    ],
)
async def test_a_new_chat_holds_what_the_words_came_from(
    words: Words, kind: str, entry: str, answer: str
) -> None:
    await words.proposed(kind, entry)
    run = await words.read(kind)
    assert _brought(run, kind) == {entry}
    assert await classification_of(words.db, run) == answer
    admin = words.office.admin.member_id
    assert not await hidden_among(words.db, [run.id], member_id=admin), "it stays theirs"


@pytest.mark.parametrize("kind", KINDS)
async def test_words_from_nothing_protected_bring_nothing(words: Words, kind: str) -> None:
    await words.labelled_knowledge()
    await words.proposed(kind)
    assert not _brought(await words.read(kind), kind)


async def test_who_read_it_comes_along(words: Words) -> None:
    said = sorted(read_by(words.agent.id, ["odoo:sales"]))
    await words.proposed("goal", "odoo:sales", **{READ_BY_KEY: said})
    assert readers_of((await words.read("goal")).context) == set(said)


@pytest.mark.parametrize("kind", KINDS)
async def test_somebodys_own_keeps_the_words_from_no_colleague(words: Words, kind: str) -> None:
    """They were made known in oc8. What the run asks is still for its own person, not for
    whoever's mail the words came from; only a messenger does not get them."""
    from oc8.data_rights.results import for_one_alone

    own = f"m365:member:{words.office.lead.member_id}"
    await words.proposed(kind, own, PRIVATE_WORDS)
    run = await words.read(kind)
    assert _brought(run, kind) == {CONFIDENTIAL_KNOWLEDGE}
    assert not await for_one_alone(words.db, [run.id])


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("why", ["before runs were noted", "its run is gone"])
@pytest.mark.parametrize("labelled", [False, True])
async def test_older_words_count_as_of_unknown_origin(
    words: Words, kind: str, why: str, labelled: bool
) -> None:
    if labelled:
        await words.labelled_knowledge()
    proposal = await words.proposed(kind)
    gone = None if why == "before runs were noted" else uuid.uuid4()
    await words.db.execute(
        update(CopilotProposal).where(CopilotProposal.id == proposal.id).values(run_id=gone)
    )
    entries = entries_of((await words.read(kind)).context)
    assert OUTSIDE_WORDS in entries
    assert entries & KNOWLEDGE_MARKS == ({CONFIDENTIAL_KNOWLEDGE} if labelled else set())


@pytest.mark.parametrize("by", ["hand", "the proposal page"])
async def test_a_goal_a_person_wrote_brings_nothing(words: Words, by: str) -> None:
    await words.labelled_knowledge()
    await words.proposed("goal", CONFIDENTIAL_KNOWLEDGE)
    theirs = OWN
    if by == "hand":
        words.department.goal = theirs
        await words.db.flush()
    else:
        change = {
            "type": "department.update",
            "departmentId": str(words.department.id),
            "goal": theirs,
        }
        await words.change(change, None)
    assert not entries_of((await words.read("goal", says="customer")).context)


@pytest.mark.parametrize(
    "edits",
    [
        [GOAL + "."],
        [" " + GOAL.upper().replace(" ", "  ")],
        ["Win Osprey back before the 4,200 are due"],
        ["Settle everything with the customer before the 4.200 are due"],
        ["Win Herons trust in every way we can think of"],
        ["Our first duty is to answer quickly. " + GOAL],
        [GOAL + ".", "Win Heron back, and before New Year"],
        ["", GOAL + "!"],
        ["x" * 60_000],
    ],
    ids=[
        "a full stop",
        "case and spaces",
        "one word",
        "half of it",
        "a name in it",
        "a sentence in front",
        "two edits",
        "emptied, then nearly the same",
        "too long to compare",
    ],
)
async def test_a_goal_a_person_edits_keeps_the_marks(words: Words, edits: list[str]) -> None:
    """Of Oscar's goal something is left in it, or nobody can tell."""
    await words.proposed("goal", "odoo:sales")
    for goal in edits:
        words.department.goal = goal
        await words.db.flush()
    run = await words.read("goal", says=edits[-1][-20:])
    assert entries_of(run.context) == {"odoo:sales"}


@pytest.mark.parametrize(
    ("his", "edited", "kept"),
    [
        ("Look after IBM first", "Better figures, mostly with IBM", True),
        ("Grow by 12 % with all of them", "We want 12 %", True),
        ("Look after Müller first", "Better figures with Mu\u0308ller", True),
        ("Good IT for everybody", "Write with more wit", False),
    ],
    ids=["a short name", "a short number", "an umlaut as two characters", "part of a word"],
)
async def test_little_of_it_is_left(words: Words, his: str, edited: str, kept: bool) -> None:
    change = {"type": "department.update", "departmentId": str(words.department.id), "goal": his}
    await words.change(change, await words.turn(words.office.admin, **{AREAS_KEY: ["odoo:sales"]}))
    words.department.goal = edited
    await words.db.flush()
    held = entries_of((await words.read("goal", says=edited[-6:])).context)
    assert held == ({"odoo:sales"} if kept else set())


async def test_after_an_emptied_goal_a_new_one_is_the_persons(words: Words) -> None:
    await words.proposed("goal", "odoo:sales")
    for goal, says in (("", "(none)"), (OWN, "customer")):
        words.department.goal = goal
        await words.db.flush()
        assert not entries_of((await words.read("goal", says=says)).context)


async def test_an_edit_goes_back_to_an_earlier_goal_of_oscars(words: Words) -> None:
    await words.proposed("goal", "odoo:sales")
    change = {"type": "department.update", "departmentId": str(words.department.id), "goal": OWN}
    await words.change(change, await words.turn(words.office.lead))
    assert not entries_of((await words.read("goal", says="customer")).context)
    words.department.goal = GOAL + "."
    await words.db.flush()
    assert entries_of((await words.read("goal")).context) == {"odoo:sales"}


async def test_another_departments_goal_only_brings_what_was_taken_over(
    words: Words,
) -> None:
    """Two departments of a company have words in common."""
    await words.proposed("goal", "odoo:sales")
    other = m.Department(tenant_id=words.office.tenant, name="Other", goal=GOAL, frame={})
    words.db.add(other)
    await words.db.flush()
    words.department = other
    assert entries_of((await words.read("goal")).context) == {"odoo:sales"}
    for goal in (GOAL + ".", "Our first duty is to answer quickly. " + GOAL, "x" * 60_000):
        other.goal = goal
        await words.db.flush()
        run = await words.read("goal", says=goal[-20:])
        assert entries_of(run.context) == {"odoo:sales"}
    for goal in ("Win the Heron tender", "Heron"):
        other.goal = goal
        await words.db.flush()
        assert not entries_of((await words.read("goal")).context)


async def test_a_department_older_than_the_proposal_was_not_made_by_it(words: Words) -> None:
    run = await words.turn(words.office.admin, **{AREAS_KEY: ["odoo:sales"]})
    await words.change({"type": "department.create", "name": "New", "goal": GOAL}, run)
    words.department.goal = "Win the Heron tender"
    words.department.created_at = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
    await words.db.flush()
    assert not entries_of((await words.read("goal")).context)


@pytest.mark.parametrize("kind", ["operations", "agent_builder"])
async def test_the_goal_a_department_was_made_with_is_edited(words: Words, kind: str) -> None:
    """Renamed too, so its name tells nothing."""
    from sqlalchemy import select

    run = await words.turn(words.office.admin, **{AREAS_KEY: ["odoo:sales"]})
    made = {"type": "department.create", "name": "Heron", "goal": GOAL}
    if kind == "operations":
        await words.change(made, run)
    else:
        await words.built([{**made, "ref": "$dept"}], run)
    words.department = (
        await words.db.scalars(select(m.Department).where(m.Department.name == "Heron"))
    ).one()
    words.department.name, words.department.goal = "Osprey", GOAL + "."
    await words.db.flush()
    assert entries_of((await words.read("goal")).context) == {"odoo:sales"}


async def test_a_dashboard_that_was_renamed_keeps_the_marks(words: Words) -> None:
    """Nobody but Oscar names one, so nobody knows where the new title is from."""
    from sqlalchemy import select

    await words.proposed("title", "odoo:sales")
    board = (await words.db.scalars(select(m.DataBoard))).one()
    board.title = GOAL + "."
    await words.db.flush()
    assert entries_of((await words.read("title")).context) == {"odoo:sales", OUTSIDE_WORDS}


async def test_a_rule_a_person_edited_keeps_the_marks(words: Words) -> None:
    await words.proposed("rule", "odoo:sales")
    held = dict(words.agent.guardrails or {})
    held["rules"] = [
        {**rule, "text": GOAL + "."} if rule["id"] == "heron" else rule for rule in held["rules"]
    ]
    words.agent.guardrails = held
    await words.db.flush()
    assert entries_of((await words.read("rule")).context) == {"odoo:sales"}


async def test_only_what_was_applied_counts(words: Words) -> None:
    await words.labelled_knowledge()
    proposal = await words.proposed("goal", CONFIDENTIAL_KNOWLEDGE)
    proposal.status = "rejected"
    await words.db.flush()
    assert not entries_of((await words.read("goal")).context)


async def test_a_rule_of_another_agents_with_the_same_name_brings_nothing(words: Words) -> None:
    other = await _producer(words.db, words.office)
    marked = await words.turn(words.office.lead, **{AREAS_KEY: [CONFIDENTIAL_KNOWLEDGE]})
    change = {"type": "agent.guardrails.set", "agentId": str(other.id)}
    await words.change({**change, "upsert": [_rule("Never call Carl")]}, marked)
    await words.proposed("rule")
    assert not entries_of((await words.read("rule")).context)


async def test_the_rules_an_agent_was_made_with_count_too(words: Words) -> None:
    run = await words.turn(words.office.lead, **{AREAS_KEY: [CONFIDENTIAL_KNOWLEDGE]})
    await words.change(
        {
            "type": "agent.create",
            "departmentId": str(words.department.id),
            "name": "Nora",
            "guardrails": {"rules": [_rule(GOAL)]},
        },
        run,
    )
    from sqlalchemy import select

    words.agent = (await words.db.scalars(select(m.Agent).where(m.Agent.name == "Nora"))).one()
    assert entries_of((await words.read("rule")).context) == {CONFIDENTIAL_KNOWLEDGE}


async def test_a_dashboard_that_is_not_listed_brings_nothing(words: Words) -> None:
    run = await words.turn(words.office.lead, **{AREAS_KEY: [CONFIDENTIAL_KNOWLEDGE]})
    await words.board(run)
    await words.board(await words.turn(words.office.lead), title="Turnover")
    reading = await words.turn(words.office.admin)
    told = await words.tool(reading, "builder_options", section="dashboards", query="Turnover")
    assert "Turnover" in told and "Heron" not in told
    assert not entries_of(reading.context)


async def test_a_new_department_of_a_solution(words: Words) -> None:
    from tests.copilot import test_solutions as solutions

    run = await words.turn(
        words.office.admin, chat_mode="agent", **{AREAS_KEY: [CONFIDENTIAL_KNOWLEDGE]}
    )
    told = await words.tool(
        run,
        "propose_solution",
        summary="A department for Heron",
        departments=[{"key": "heron", "name": "Heron", "goal": GOAL}],
    )
    assert "ERROR" not in told, told
    from sqlalchemy import select

    proposal = (await words.db.scalars(select(CopilotProposal))).one()
    await solutions._apply(words.db, words.office, proposal.id, now=dt.datetime.now(dt.UTC))
    words.department = (
        await words.db.scalars(select(m.Department).where(m.Department.name == "Heron"))
    ).one()
    assert entries_of((await words.read("goal")).context) == {CONFIDENTIAL_KNOWLEDGE}
