"""An answer is as sensitive as the knowledge it was given: the class of what a run
really read, kept on it and on whatever goes on from it."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import select, text, update

from oc8 import models as m
from oc8.agent.control_tools import (
    READ_CONTEXT,
    SEARCH_KNOWLEDGE,
    ControlOutcome,
    execute_control_tool,
)
from oc8.agent.engine import RunResult
from oc8.agent.harness.caps import ModelCaps
from oc8.agent.preamble import build_run_preamble
from oc8.authz.pdp import Decision, Effect
from oc8.channels.replies import classification_of, classification_of_flow
from oc8.chat.context.base import viewer_for_member
from oc8.chat.context.manifest import build_manifest
from oc8.collab.flow_context import TRIGGER_ID_KEY
from oc8.data_rights.asker import resolve_asker
from oc8.data_rights.touched import (
    CONFIDENTIAL_KNOWLEDGE,
    FLOW_AREAS_KEY,
    SAYS_KNOWLEDGE_KEY,
    Mark,
    entries_of,
    flow_mark,
    run_entries,
    with_colleagues_words,
    with_private_words,
)
from oc8.knowledge.connectors.base import FetchedFile, RawDocument
from oc8.knowledge.ingest import ingest_raw_document
from oc8.knowledge.vector_indexes.base import VectorHit
from oc8.learning.proposals import edit_record
from oc8.memory.router import retrieve_context, write_memory
from oc8.modelrouter.types import ToolCall
from oc8.models.knowledge import EMBED_DIM
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.repository import RunRepository
from tests.conftest import AppSessionFactory
from tests.runtime.test_messenger_reply_follows_the_link import ANSWER, CHANNEL, _Channel, _World

Reads = Callable[[Any, m.Agent, uuid.UUID], Awaitable[object]]


class _Embeds:
    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        return [1.0] * EMBED_DIM


class _Runtime:
    def __init__(self, reads: Reads | None) -> None:
        self.reads = reads

    async def execute(self, db: Any, **kw: Any) -> RunResult:
        if self.reads is not None:
            await self.reads(db, kw["agent"], kw["run_id"])
        return RunResult(
            task_id=uuid.uuid4(),
            agent_id=kw["agent"].id,
            status="done",
            output=ANSWER,
            tool_calls=[],
            steps=1,
        )


async def _searches(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
    run = await db.get_one(m.AgentRun, run_id)
    found = await execute_control_tool(
        db,
        tenant_id=agent.tenant_id,
        agent=agent,
        task=m.Task(id=run.task_id or uuid.uuid4(), tenant_id=agent.tenant_id),
        tc=ToolCall(id="1", name=SEARCH_KNOWLEDGE.name, arguments={"query": "prices"}),
        decision=Decision(Effect.ALLOW),
        assigned_skills=[],
        active_skills=[],
        mcp_conn=None,
        originating_operator=None,
        run_id=run_id,
    )
    assert found is not None and "Carl" in found.output


async def _is_given_it_up_front(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
    built = await build_run_preamble(
        db,
        agent=agent,
        tenant_id=agent.tenant_id,
        task_text="prices",
        frame={},
        model_locality="cloud",
        caps=ModelCaps(),
        max_steps=5,
        run_id=run_id,
    )
    assert any("Carl owes" in str(one.content) for one in built.messages)


class _Known(_World):
    async def knows(
        self,
        *,
        base: str = "internal",
        source: str = "internal",
        chunk: str | None = None,
        remote: str | None = None,
    ) -> None:
        """The agent may read a base that a source feeds the way a sync does; `chunk`: the
        class one of its passages has of its own. `remote`: a hit of another index."""
        async with self.app_session(self.tenant) as db:
            kb = m.KnowledgeBase(
                tenant_id=self.tenant,
                name="Prices",
                embedding_model="m",
                classification=base,
                **({"index_type": "far", "credential_id": uuid.uuid4()} if remote else {}),
            )
            ds = m.DataSource(
                tenant_id=self.tenant,
                name="List",
                connector_type="upload",
                classification=source,
                connected=True,
            )
            db.add_all([kb, ds])
            await db.flush()
            db.add(
                m.KnowledgeGrant(
                    tenant_id=self.tenant, kb_id=kb.id, grantee_type="agent", grantee_id=self.agent
                )
            )
            if remote is None:
                said = "Carl owes 4,200 EUR. Prices."
                await ingest_raw_document(
                    db,
                    tenant_id=self.tenant,
                    data_source=ds,
                    kb_id=kb.id,
                    raw=RawDocument(
                        source_uri="doc://1",
                        title="1",
                        content=said,
                        content_type="text/plain",
                        content_hash=hashlib.sha256(said.encode()).hexdigest(),
                    ),
                )
                # What no sync writes, and nothing here may lean on.
                assert not kb.source_ids
            if chunk is not None:
                await db.execute(update(m.KbChunk).values(classification=chunk))

    async def turn(self, reads: Reads | None = None, run_id: uuid.UUID | None = None) -> None:
        await execute_run(
            RunMessage(
                run_id=str(run_id or self.run),
                tenant_id=str(self.tenant),
                entry_id="0-0",
                redelivered=False,
            ),
            runtime=_Runtime(reads),
        )

    async def next_turn(self) -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            run = await RunRepository(db).create(
                tenant_id=self.tenant,
                agent_id=self.agent,
                source="chat",
                context={
                    "task": "say that again",
                    "chat_session_id": str(self.session),
                    "chat_channel": CHANNEL,
                    "chat_channel_external_id": "old",
                },
            )
            return run.id

    def withheld(self) -> bool:
        _, last = self.said[-1]
        assert last == ANSWER or ("4,200" not in last and self.link in last)
        return last != ANSWER


@pytest.fixture
def world(app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> _Known:
    for module in ("knowledge.ingest", "knowledge.retrieval", "memory.router"):
        monkeypatch.setattr(f"oc8.{module}.get_model_router", lambda: _Embeds())
    return _Known(app_session, monkeypatch)


@pytest.mark.parametrize("reads", [_searches, _is_given_it_up_front])
@pytest.mark.parametrize(
    ("labels", "withheld"),
    [
        pytest.param({}, False, id="internal"),
        pytest.param({"base": "confidential"}, True, id="base"),
        pytest.param({"source": "confidential"}, True, id="source"),
        pytest.param({"chunk": "confidential"}, True, id="chunk"),
    ],
)
async def test_an_answer_is_classed_by_the_passages_it_was_given(
    world: _Known, reads: Reads, labels: dict[str, str], withheld: bool
) -> None:
    await world.open()
    await world.knows(**labels)
    await world.turn(reads)
    assert world.withheld() is withheld


@pytest.mark.parametrize("label", ["internal", "confidential"])
async def test_the_name_of_a_confidential_pin_is_in_the_task(world: _Known, label: str) -> None:
    pin = {"ref_id": "agent:1", "kind": "agent", "id": str(uuid.uuid4()), "classification": label}
    await world.open(context_manifest=[pin])
    await world.turn()
    assert world.withheld() is (label == "confidential")


async def _reads_the_pinned_file(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
    run = await db.get_one(m.AgentRun, run_id)
    [pin] = run.context["context_manifest"]
    got = await execute_control_tool(
        db,
        tenant_id=agent.tenant_id,
        agent=agent,
        task=m.Task(id=uuid.uuid4(), tenant_id=agent.tenant_id),
        tc=ToolCall(id="1", name=READ_CONTEXT.name, arguments={"ref_id": pin["ref_id"]}),
        decision=Decision(Effect.ALLOW),
        assigned_skills=[],
        active_skills=[],
        mcp_conn=None,
        originating_operator="anna",
        run_id=run_id,
    )
    assert got is not None and "4,200" in got.output


@pytest.mark.parametrize(
    ("labels", "withheld"),
    [
        pytest.param({}, False, id="internal"),
        pytest.param({"source": "confidential"}, True, id="source"),
        pytest.param({"base": "confidential"}, True, id="base"),
        pytest.param({"chunk": "confidential"}, True, id="chunk"),
    ],
)
async def test_a_pinned_file_is_as_sensitive_as_what_its_source_feeds(
    world: _Known, monkeypatch: pytest.MonkeyPatch, labels: dict[str, str], withheld: bool
) -> None:
    """Only the connector is made up: which bases the source feeds, the sync says."""

    async def in_scope(*_a: Any, **_kw: Any) -> bool:
        return True

    async def fetched(*_a: Any, **_kw: Any) -> FetchedFile:
        said = "Carl owes 4,200 EUR."
        return FetchedFile(
            name="prices.txt", content_type="text/plain", data=said.encode(), text=said
        )

    monkeypatch.setattr("oc8.knowledge.browse.source_file_in_scope", in_scope)
    monkeypatch.setattr("oc8.knowledge.browse.fetch_source_file", fetched)
    await world.open()
    await world.knows(**labels)
    async with world.app_session(world.tenant) as db:
        source = (await db.scalars(select(m.DataSource))).one()
        anna = await db.get_one(m.OrgMember, world.member)
        role = m.Role(tenant_id=world.tenant, name="knows", kind="human")
        db.add(role)
        await db.flush()
        db.add(
            m.RolePermission(tenant_id=world.tenant, role_id=role.id, permission="knowledge:view")
        )
        anna.role_id = role.id
        session = await db.get_one(m.ChatSession, world.session)
        session.pinned_refs = [{"kind": "source_file", "id": f"{source.id}:prices.txt"}]
        await db.flush()
        viewer = await viewer_for_member(db, anna, token_role="member")
        manifest = await build_manifest(db, viewer=viewer, message_refs=[], session=session)
        run = await db.get_one(m.AgentRun, world.run)
        run.context = {
            **run.context,
            "originating_operator": "anna",
            "for_member": str(anna.id),
            "context_manifest": manifest.entries,
        }
    await world.turn(_reads_the_pinned_file)
    assert world.withheld() is withheld


async def test_a_confidential_base_that_was_not_read_withholds_nothing(world: _Known) -> None:
    await world.open()
    await world.knows(base="confidential")
    await world.turn()
    assert not world.withheld()


async def test_a_channel_for_confidential_is_told_it(world: _Known) -> None:
    world.channel = _Channel("confidential")
    await world.open()
    await world.knows(source="confidential")
    await world.turn(_searches)
    assert not world.withheld()


@pytest.mark.parametrize("label", ["internal", "confidential"])
async def test_a_remote_index_labels_its_own_hits(
    world: _Known, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    class _Index:
        async def search(self, *a: Any, **kw: Any) -> list[VectorHit]:
            return [
                VectorHit(
                    content="Carl owes 4,200 EUR.",
                    source_uri="i://1",
                    score=1,
                    classification=label,
                )
            ]

    async def resolve(*a: Any, **kw: Any) -> _Index:
        return _Index()

    monkeypatch.setattr("oc8.knowledge.retrieval.resolve_vector_index", resolve)
    await world.open()
    await world.knows(remote=label)
    await world.turn(_searches)
    assert world.withheld() is (label == "confidential")


async def test_a_later_turn_that_only_repeats_the_answer_is_classed_as_high(
    world: _Known,
) -> None:
    await world.open()
    await world.knows(source="confidential")
    await world.turn(_searches)
    await world.turn(run_id=await world.next_turn())
    assert len(world.said) == 2 and world.withheld()


async def test_an_answer_out_of_restricted_knowledge_never_leaves_later_either(
    world: _Known, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.data_rights.touched import note_knowledge

    async def reads(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await note_knowledge(db, await db.get_one(m.AgentRun, run_id), "restricted")

    world.channel = _Channel("restricted")
    await world.open()
    await world.turn(reads)
    assert world.withheld()
    await world.turn(run_id=await world.next_turn())
    assert len(world.said) == 2 and world.withheld()


async def test_the_answer_of_a_delegated_run_brings_its_class_along(
    world: _Known, monkeypatch: pytest.MonkeyPatch
) -> None:
    woken: list[uuid.UUID] = []

    class _Queue:
        async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
            woken.append(run_id)

    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _Queue())
    await world.open()
    await world.knows(source="confidential")
    async with world.app_session(world.tenant) as db:
        lead = await db.get_one(m.Agent, world.agent)
        lead.is_team_lead = True
        about = {"tenant_id": world.tenant, "department_id": lead.department_id}
        ada = m.Agent(**about, name="Ada")
        given = m.Task(**about, assigned_agent_id=lead.id, title="big", state="in_progress")
        db.add_all([ada, given])
        await db.flush()
        sub = m.Task(
            **about,
            assigned_agent_id=ada.id,
            title="sub",
            state="in_progress",
            parent_task_id=given.id,
            delegation_depth=1,
        )
        db.add(sub)
        grant = (await db.scalars(select(m.KnowledgeGrant))).one()
        grant.grantee_id = ada.id
        await db.flush()
        run = await RunRepository(db).create(
            tenant_id=world.tenant,
            agent_id=ada.id,
            source="delegation",
            task_id=sub.id,
            context={
                "task": "sub",
                "parent_task_id": str(given.id),
                "parent_run_id": str(world.run),
                "delegation_depth": 1,
                "chat_session_id": str(world.session),
                "chat_channel": CHANNEL,
                "chat_channel_external_id": "old",
            },
        )
        sub_run = run.id
    await world.turn()
    assert not world.withheld(), "nothing was read yet"
    await world.turn(_searches, sub_run)
    [wake] = woken
    await world.turn(run_id=wake)
    assert len(world.said) == 2 and world.withheld()


async def test_a_note_made_of_it_brings_its_class_along(world: _Known) -> None:
    async def notes(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        await _searches(db, agent, run_id)
        await write_memory(
            db,
            agent=agent,
            tenant_id=agent.tenant_id,
            tier="agent",
            content="Carl owes 4,200 EUR.",
            source_run_id=run_id,
        )

    async def recalls(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        run = await db.get_one(m.AgentRun, run_id)
        told = await retrieve_context(
            db,
            agent=agent,
            tenant_id=agent.tenant_id,
            frame={},
            query_text="Carl",
            asker=await resolve_asker(db, run),
            run=run,
        )
        assert "Carl" in told

    await world.open()
    await world.knows(source="confidential")
    await world.turn(notes)
    async with world.app_session(world.tenant) as db:
        for message in await db.scalars(select(m.ChatMessage)):
            await db.delete(message)
    await world.turn(recalls, await world.next_turn())
    assert len(world.said) == 2 and world.withheld()


@pytest.mark.parametrize("there_is_some", [True, False])
async def test_a_turn_from_before_the_upgrade_may_have_read_it(
    world: _Known, there_is_some: bool
) -> None:
    """Its run does not say what it read."""
    await world.open()
    await world.knows(source="confidential" if there_is_some else "internal")
    await world.turn()
    async with world.app_session(world.tenant) as db:
        await _forget_what_was_read(db)
    await world.turn(run_id=await world.next_turn())
    assert len(world.said) == 2 and world.withheld() is there_is_some


async def _forget_what_was_read(db: Any) -> None:
    """The runs so far are from before the upgrade."""
    await db.execute(
        text("UPDATE agent_run SET context = context - :key"), {"key": SAYS_KNOWLEDGE_KEY}
    )


async def test_a_note_that_replaces_an_older_one_keeps_what_that_may_hold(world: _Known) -> None:
    await world.open()
    await world.knows(source="confidential")
    async with world.app_session(world.tenant) as db:
        agent = await db.get_one(m.Agent, world.agent)
        note = {"tenant_id": world.tenant, "agent": agent, "tier": "agent"}
        old = await write_memory(db, **note, content="Carl owes 4,200.", source_run_id=world.run)
        await _forget_what_was_read(db)
        later = await RunRepository(db).create(
            tenant_id=world.tenant, agent_id=agent.id, source="manual", context={"task": "x"}
        )
        new = await write_memory(
            db, **note, content="Carl owes 4,300.", source_run_id=later.id, replaces=old
        )
        alone = await write_memory(db, **note, content="It rains.", source_run_id=later.id)
    assert CONFIDENTIAL_KNOWLEDGE in entries_of(new.record_metadata)
    assert CONFIDENTIAL_KNOWLEDGE not in entries_of(alone.record_metadata)


@pytest.mark.parametrize(
    ("origin", "unknown"), [("agent", True), ("learned", True), ("manual", False)]
)
@pytest.mark.parametrize("replaced", [False, True], ids=["recalled", "replaced"])
async def test_a_note_of_no_known_run_may_hold_it_unless_a_person_wrote_it(
    world: _Known, origin: str, unknown: bool, replaced: bool
) -> None:
    await world.open()
    await world.knows(source="confidential")
    async with world.app_session(world.tenant) as db:
        agent = await db.get_one(m.Agent, world.agent)
        run = await db.get_one(m.AgentRun, world.run)
        note = {"tenant_id": world.tenant, "agent": agent, "tier": "agent"}
        old = await write_memory(db, **note, content="Carl owes 4,200.", origin=origin)
        if replaced:
            new = await write_memory(
                db, **note, content="Carl owes 4,300.", source_run_id=run.id, replaces=old
            )
            held = entries_of(new.record_metadata)
        else:
            await retrieve_context(
                db,
                agent=agent,
                tenant_id=world.tenant,
                frame={},
                query_text="Carl",
                asker=await resolve_asker(db, run),
                run=run,
            )
            held = entries_of(run.context)
    assert (CONFIDENTIAL_KNOWLEDGE in held) is unknown


@pytest.mark.parametrize("origin", ["agent", "learned"])
async def test_a_person_who_rewords_a_note_does_not_say_what_it_held(
    world: _Known, origin: str
) -> None:
    await world.open()
    await world.knows(source="confidential")
    async with world.app_session(world.tenant) as db:
        agent = await db.get_one(m.Agent, world.agent)
        run = await db.get_one(m.AgentRun, world.run)
        note = await write_memory(
            db,
            tenant_id=world.tenant,
            agent=agent,
            tier="agent",
            content="Carl owes 4,200.",
            origin=origin,
        )
        await edit_record(
            db, agent=agent, record=note, content="Carl owes 4,200 EUR.", member_id=world.member
        )
        told = await retrieve_context(
            db,
            agent=agent,
            tenant_id=world.tenant,
            frame={},
            query_text="Carl",
            asker=await resolve_asker(db, run),
            run=run,
        )
        assert "Carl" in told
        assert CONFIDENTIAL_KNOWLEDGE in entries_of(run.context)


async def test_a_flow_an_event_began_before_the_upgrade_may_hold_it(world: _Known) -> None:
    await world.open()
    await world.knows(source="confidential")

    def begun(stored: dict[str, Any]) -> m.FlowRun:
        context = {TRIGGER_ID_KEY: str(uuid.uuid4()), FLOW_AREAS_KEY: stored}
        return m.FlowRun(tenant_id=world.tenant, context=context)

    now = Mark().stored()
    before = {key: value for key, value in now.items() if key != SAYS_KNOWLEDGE_KEY}
    async with world.app_session(world.tenant) as db:
        for stored, unknown in (
            (now, False),
            (before, True),
            # What a person says later does not tell what the event held.
            (with_colleagues_words(before), True),
            (with_private_words(before), True),
            (with_colleagues_words(now), False),
            (with_private_words(now), False),
        ):
            entries = (await flow_mark(db, begun(stored))).entries
            assert (CONFIDENTIAL_KNOWLEDGE in entries) is unknown, stored
        by_hand = m.FlowRun(tenant_id=world.tenant, context={})
        assert not (await flow_mark(db, by_hand)).entries


async def test_a_passage_keeps_its_class_when_its_source_is_labelled_lower(
    world: _Known,
) -> None:
    """The labels are copied into each passage, and stay there."""
    await world.open()
    await world.knows(source="confidential")
    async with world.app_session(world.tenant) as db:
        (await db.scalars(select(m.DataSource))).one().classification = "internal"
        await db.flush()
        await _forget_what_was_read(db)
        assert CONFIDENTIAL_KNOWLEDGE in await run_entries(db, [world.run])


async def test_who_sees_the_run_is_not_changed_by_it(world: _Known) -> None:
    from oc8.data_rights.results import content_audience, hidden_among

    await world.open()
    await world.knows(source="confidential")
    await world.turn(_searches)
    async with world.app_session(world.tenant) as db:
        assert CONFIDENTIAL_KNOWLEDGE in await run_entries(db, [world.run])
        assert not await hidden_among(db, [world.run], member_id=uuid.uuid4())
        assert await content_audience(db, world.run) is None


@pytest.mark.parametrize(
    ("said", "withheld"), [(None, True), ("internal", False), ("confidential", True)]
)
async def test_an_edition_tool_says_the_class_of_what_it_returns(
    world: _Known, said: str | None, withheld: bool
) -> None:

    from oc8.edition.tools import EditionOffer, EditionTool, use_edition_tools
    from oc8.modelrouter.types import NeutralTool

    async def execute(_ctx: Any) -> ControlOutcome:
        return ControlOutcome(output=ANSWER, classification=said)

    tool = EditionTool(
        tool=NeutralTool(name="ask_archive", description="Ask.", parameters={}),
        capability="enterprise.canvas",
        writes=False,
        execute=execute,
    )

    async def calls(db: Any, agent: m.Agent, run_id: uuid.UUID) -> None:
        out = await execute_control_tool(
            db,
            tenant_id=agent.tenant_id,
            agent=agent,
            task=m.Task(id=uuid.uuid4(), tenant_id=agent.tenant_id),
            tc=ToolCall(id="1", name="ask_archive", arguments={}),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run_id,
            edition_offer=EditionOffer(tools=(tool,)),
        )
        assert out is not None and "Carl" in out.output

    class _Everything:
        def has(self, _capability: Any) -> bool:
            return True

    async def entitled(_tenant: uuid.UUID) -> Any:
        return _Everything()

    with use_edition_tools([tool], entitled):
        await world.open()
        await world.turn(calls)
    assert world.withheld() is withheld


@pytest.mark.parametrize("of", ["run", "flow"])
async def test_what_cannot_be_found_out_never_leaves(
    world: _Known, monkeypatch: pytest.MonkeyPatch, of: str
) -> None:
    async def fails(db: Any, *_a: Any) -> None:
        await db.execute(text("SELECT 1 / 0"))

    await world.open()
    async with world.app_session(world.tenant) as db:
        run = await db.get_one(m.AgentRun, world.run)
        flow_run = m.FlowRun(id=uuid.uuid4(), tenant_id=world.tenant, context={})
        assert await classification_of(db, run) == "internal"
        assert await classification_of_flow(db, flow_run) == "internal"
        monkeypatch.setattr("oc8.channels.replies.run_entries", fails)
        monkeypatch.setattr("oc8.channels.replies.flow_mark", fails)
        found = classification_of(db, run) if of == "run" else classification_of_flow(db, flow_run)
        assert await found == "restricted"
        # The transaction goes on: there is still a hint to send.
        assert await db.scalar(text("SELECT 1")) == 1
