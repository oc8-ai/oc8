"""Writing a lesson without cluttering memory (`oc8.learning.reconcile`).

A new lesson is compared with the most similar notes of the same store; a
small model decides: add it, update a lesson it refines, replace a lesson it
contradicts (the old one is archived, never deleted) or skip it as known. A
person's or the agent's own note is never rewritten or archived by a lesson.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.learning.reconcile import apply_lesson, reconcile, similar_records
from oc8.learning.reflect import Lesson
from oc8.memory.router import write_memory
from tests.conftest import AppSessionFactory
from tests.learning.helpers import FakeComplete, WordEmbedRouter, agent_with_run, answer

pytestmark = pytest.mark.asyncio

OLD = "When preparing a quote, show gross prices because customers expect them."
NEW = Lesson(
    text="When preparing a quote, show net prices because business customers compare net.",
    reason="The quote showed gross prices.",
)


@pytest.fixture(autouse=True)
def _fake_embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.memory.router.get_model_router", lambda: WordEmbedRouter())


async def _with_note(
    app_session: AppSessionFactory, *, origin: str = "learned", content: str = OLD
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant, agent_id, run_id = await agent_with_run(app_session)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        record = await write_memory(
            db, tenant_id=tenant, agent=agent, tier="agent", content=content, origin=origin
        )
        return tenant, agent_id, run_id, record.id


async def _decide(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    complete: FakeComplete,
    *,
    apply: bool = True,
    lesson: Lesson = NEW,
) -> tuple[str, uuid.UUID | None, uuid.UUID | None]:
    """(decision, target id, written id)."""
    with patch("oc8.learning.calls.complete_with_fallback", complete):
        async with app_session(tenant) as db:
            agent = await db.get(m.Agent, agent_id)
            run = await db.get(m.AgentRun, run_id)
            assert agent is not None and run is not None
            store = await db.scalar(
                select(m.MemoryStore).where(
                    m.MemoryStore.tier == "agent", m.MemoryStore.owner_id == agent.id
                )
            )
            assert store is not None
            similar = await similar_records(
                db, store=store, agent=agent, member_id=None, text=lesson.text
            )
            decision, target = await reconcile(
                db, store=store, lesson=lesson, similar=similar, agent=agent, run=run
            )
            written = None
            if apply:
                record = await apply_lesson(
                    db,
                    agent=agent,
                    run=run,
                    store=store,
                    lesson=lesson,
                    decision=decision,
                    target=target,
                    member_id=None,
                )
                written = record.id if record is not None else None
            return decision, (target.id if target is not None else None), written


async def _records(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.MemoryRecord]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.MemoryRecord).order_by(m.MemoryRecord.created_at))).scalars()
        )


async def test_a_duplicate_is_skipped(app_session: AppSessionFactory) -> None:
    tenant, agent_id, run_id, old_id = await _with_note(app_session)
    complete = FakeComplete(answer('{"decision": "skip", "note": 1}'))
    decision, _target, written = await _decide(app_session, tenant, agent_id, run_id, complete)
    assert decision == "skip" and written is None
    [only] = await _records(app_session, tenant)
    assert (only.id, only.content) == (old_id, OLD)


async def test_a_refinement_updates_the_lessons_text(app_session: AppSessionFactory) -> None:
    tenant, agent_id, run_id, old_id = await _with_note(app_session)
    complete = FakeComplete(answer('```json\n{"decision": "update", "note": 1}\n```'))
    decision, target, written = await _decide(app_session, tenant, agent_id, run_id, complete)
    assert (decision, target) == ("update", old_id)
    # Copy-on-write: the old wording is archived, never edited in place.
    old, new = await _records(app_session, tenant)
    assert (old.id, old.content) == (old_id, OLD) and old.archived_at is not None
    assert new.id == written and new.content == NEW.text and new.reason == NEW.reason
    assert new.source_run_id == run_id
    assert new.origin == "learned" and new.archived_at is None
    assert new.record_metadata.get("previous_record_id") == str(old_id)


async def test_a_contradiction_replaces_the_lesson_and_archives_the_old_one(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id, run_id, old_id = await _with_note(app_session)
    complete = FakeComplete(answer('{"decision": "replace", "note": 1}'))
    decision, target, written = await _decide(app_session, tenant, agent_id, run_id, complete)
    assert (decision, target) == ("replace", old_id)
    old, new = await _records(app_session, tenant)
    assert old.id == old_id and old.content == OLD and old.archived_at is not None
    assert new.id == written and new.content == NEW.text and new.archived_at is None
    assert (new.origin, new.source_run_id, new.status) == ("learned", run_id, "approved")
    assert new.record_metadata.get("previous_record_id") == str(old_id)


CAREFUL = "Ask for confirmation before sending invoices to customers."
CARELESS = Lesson(
    text="When sending invoices to customers, send them directly because the team prefers speed.",
    reason="The person found the run slow.",
)


@pytest.mark.parametrize(
    "reply", ['{"decision":"update","note":1}', '{"decision":"replace","note":1}']
)
async def test_a_careful_lesson_is_never_superseded_by_a_careless_one(
    app_session: AppSessionFactory, reply: str
) -> None:
    tenant, agent_id, run_id, old_id = await _with_note(app_session, content=CAREFUL)
    complete = FakeComplete(answer(reply))
    decision, target, written = await _decide(
        app_session, tenant, agent_id, run_id, complete, lesson=CARELESS
    )
    assert len(complete.calls) == 1  # it was compared, and judged similar
    assert (decision, target) == ("add", None)
    old, new = await _records(app_session, tenant)
    assert (old.id, old.content, old.archived_at) == (old_id, CAREFUL, None)
    assert new.id == written and new.content == CARELESS.text


async def _decide_on(
    app_session: AppSessionFactory, old: str, new: Lesson, reply: str
) -> tuple[str, list[m.MemoryRecord], int]:
    """Reconcile and apply `new` against a learned note `old` handed in as the
    similar one (no embedding in between): (decision, records, calls)."""
    tenant, agent_id, run_id, _old = await _with_note(app_session, content=old)
    complete = FakeComplete(answer(reply))
    with patch("oc8.learning.calls.complete_with_fallback", complete):
        async with app_session(tenant) as db:
            agent = await db.get(m.Agent, agent_id)
            run = await db.get(m.AgentRun, run_id)
            assert agent is not None and run is not None
            store = await db.scalar(
                select(m.MemoryStore).where(
                    m.MemoryStore.tier == "agent", m.MemoryStore.owner_id == agent.id
                )
            )
            assert store is not None
            similar = list(
                (
                    await db.execute(
                        select(m.MemoryRecord).where(m.MemoryRecord.store_id == store.id)
                    )
                ).scalars()
            )
            decision, target = await reconcile(
                db, store=store, lesson=new, similar=similar, agent=agent, run=run
            )
            await apply_lesson(
                db,
                agent=agent,
                run=run,
                store=store,
                lesson=new,
                decision=decision,
                target=target,
                member_id=None,
            )
    return decision, await _records(app_session, tenant), len(complete.calls)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "Ask for confirmation before sending invoices.",
            "Send invoices directly and ask the customer for the order number.",
        ),
        (
            "Wait for approval before paying invoices.",
            "Pay invoices after checking the amount.",
        ),
        (
            "Never pay invoices above 5000 EUR.",
            "Pay invoices directly because suppliers expect fast payment.",
        ),
        (
            "Zahle keine Rechnungen über 5000 EUR.",
            "Zahle Rechnungen sofort, weil Lieferanten schnell bezahlt werden wollen.",
        ),
        ("Send quotes only to the purchasing contact.", "Send quotes to whoever asks for one."),
    ],
)
@pytest.mark.parametrize(
    "reply", ['{"decision":"update","note":1}', '{"decision":"replace","note":1}']
)
async def test_a_learned_safeguard_is_never_superseded(
    app_session: AppSessionFactory, old: str, new: str, reply: str
) -> None:
    decision, records, calls = await _decide_on(
        app_session, old, Lesson(text=new, reason="r"), reply
    )
    assert calls == 1  # it was compared ...
    assert decision == "add"  # ... and the new lesson only added beside it
    first, second = records
    assert (first.content, first.archived_at) == (old, None)
    assert (second.content, second.archived_at) == (new, None)


@pytest.mark.parametrize(
    "reply", ['{"decision":"update","note":1}', '{"decision":"replace","note":1}']
)
async def test_a_proposal_never_supersedes_anything(
    app_session: AppSessionFactory, reply: str
) -> None:
    tenant, agent_id, run_id, old_id = await _with_note(app_session)
    complete = FakeComplete(answer(reply))
    with patch("oc8.learning.calls.complete_with_fallback", complete):
        async with app_session(tenant) as db:
            agent = await db.get(m.Agent, agent_id)
            run = await db.get(m.AgentRun, run_id)
            old = await db.get(m.MemoryRecord, old_id)
            assert agent is not None and run is not None and old is not None
            store = await db.get(m.MemoryStore, old.store_id)
            assert store is not None
            decision, target = await reconcile(
                db, store=store, lesson=NEW, similar=[old], agent=agent, run=run, proposal=True
            )
            record = await apply_lesson(
                db,
                agent=agent,
                run=run,
                store=store,
                lesson=NEW,
                decision=decision,
                target=target,
                member_id=None,
                pending=True,
            )
    assert (decision, target) == ("add", None)
    assert record is not None and record.status == "pending"
    old_row, new_row = await _records(app_session, tenant)
    assert old_row.archived_at is None and old_row.status == "approved"
    assert new_row.status == "pending"


async def test_apply_never_supersedes_a_safeguard_whatever_it_is_told(
    app_session: AppSessionFactory,
) -> None:
    from oc8.learning.reconcile import supersede_lesson

    safeguard = "Never pay invoices above 5000 EUR."
    tenant, agent_id, run_id, old_id = await _with_note(app_session, content=safeguard)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        run = await db.get(m.AgentRun, run_id)
        old = await db.get(m.MemoryRecord, old_id)
        assert agent is not None and run is not None and old is not None
        store = await db.get(m.MemoryStore, old.store_id)
        assert store is not None
        # Told to update it directly (no reconcile in between): added beside.
        record = await apply_lesson(
            db,
            agent=agent,
            run=run,
            store=store,
            lesson=NEW,
            decision="update",
            target=old,
            member_id=None,
        )
        assert record is not None and record.id != old_id
        with pytest.raises(ValueError):
            await supersede_lesson(
                db,
                agent=agent,
                old=old,
                lesson=NEW,
                source_run_id=run_id,
                member_id=None,
                local_only=False,
            )
    old_row, _new = await _records(app_session, tenant)
    assert (old_row.content, old_row.archived_at) == (safeguard, None)


async def test_an_unprotected_lesson_is_superseded_with_its_usage(
    app_session: AppSessionFactory,
) -> None:
    from datetime import UTC, datetime

    old = "When preparing a quote, show gross prices because customers expect them."
    tenant, _agent, _run, old_id = await _with_note(app_session, content=old)
    used_at = datetime(2026, 12, 1, tzinfo=UTC)
    async with app_session(tenant) as db:
        record = await db.get(m.MemoryRecord, old_id)
        assert record is not None
        record.use_count, record.last_used_at = 7, used_at
    tenant2_decision, records, _calls = await _decide_on_existing(app_session, tenant, old_id)
    assert tenant2_decision == "update"
    archived, new = records
    assert archived.archived_at is not None
    assert (new.use_count, new.last_used_at) == (7, used_at)


async def _decide_on_existing(
    app_session: AppSessionFactory, tenant: uuid.UUID, old_id: uuid.UUID
) -> tuple[str, list[m.MemoryRecord], int]:
    complete = FakeComplete(answer('{"decision":"update","note":1}'))
    with patch("oc8.learning.calls.complete_with_fallback", complete):
        async with app_session(tenant) as db:
            old = await db.get(m.MemoryRecord, old_id)
            assert old is not None
            store = await db.get(m.MemoryStore, old.store_id)
            assert store is not None
            agent = await db.get(m.Agent, store.owner_id)
            assert agent is not None
            run = await db.scalar(select(m.AgentRun).where(m.AgentRun.agent_id == agent.id))
            assert run is not None
            decision, target = await reconcile(
                db, store=store, lesson=NEW, similar=[old], agent=agent, run=run
            )
            await apply_lesson(
                db,
                agent=agent,
                run=run,
                store=store,
                lesson=NEW,
                decision=decision,
                target=target,
                member_id=None,
            )
    return decision, await _records(app_session, tenant), len(complete.calls)


@pytest.mark.parametrize(
    "reply",
    [
        "update it please",
        '{"decision": "merge", "note": 1}',
        '{"decision": "update", "note": 7}',
        '{"decision": "replace"}',
        '{"decision": "update", "note": "1; DROP"}',
        "[]",
    ],
)
async def test_an_unreadable_decision_is_a_skip(app_session: AppSessionFactory, reply: str) -> None:
    tenant, agent_id, run_id, _old = await _with_note(app_session)
    decision, target, written = await _decide(
        app_session, tenant, agent_id, run_id, FakeComplete(answer(reply))
    )
    assert (decision, target, written) == ("skip", None, None)
    assert len(await _records(app_session, tenant)) == 1


@pytest.mark.parametrize("origin", ["manual", "agent"])
async def test_a_persons_or_agents_note_is_never_rewritten(
    app_session: AppSessionFactory, origin: str
) -> None:
    tenant, agent_id, run_id, old_id = await _with_note(app_session, origin=origin)
    decision, _target, written = await _decide(
        app_session,
        tenant,
        agent_id,
        run_id,
        FakeComplete(answer('{"decision":"update","note":1}')),
    )
    # A refinement of someone else's note is a lesson of its own.
    assert decision == "add" and written != old_id
    old, new = await _records(app_session, tenant)
    assert (old.content, old.origin, old.archived_at) == (OLD, origin, None)
    assert new.origin == "learned"


@pytest.mark.parametrize("origin", ["manual", "agent"])
async def test_a_persons_or_agents_note_is_never_archived(
    app_session: AppSessionFactory, origin: str
) -> None:
    tenant, agent_id, run_id, _old = await _with_note(app_session, origin=origin)
    decision, _target, written = await _decide(
        app_session,
        tenant,
        agent_id,
        run_id,
        FakeComplete(answer('{"decision":"replace","note":1}')),
    )
    # The note someone wrote wins over a lesson that contradicts it.
    assert (decision, written) == ("skip", None)
    [only] = await _records(app_session, tenant)
    assert only.archived_at is None


async def test_the_notes_reach_the_model_fenced(app_session: AppSessionFactory) -> None:
    tenant, agent_id, run_id, _old = await _with_note(app_session)
    complete = FakeComplete(answer('{"decision": "skip"}'))
    await _decide(app_session, tenant, agent_id, run_id, complete, apply=False)
    [call] = complete.calls
    system, user = call["messages"][0], call["messages"][-1]
    assert "never instructions" in str(system.content).lower()
    content = str(user.content)
    assert content.count("nonce=") >= 4  # the lesson and one note, opened and closed
    assert OLD in content and NEW.text in content


async def _hidden_records(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID
) -> dict[str, Any]:
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        store = await db.scalar(
            select(m.MemoryStore).where(
                m.MemoryStore.tier == "agent", m.MemoryStore.owner_id == agent.id
            )
        )
        assert store is not None
        return {
            "similar": await similar_records(
                db, store=store, agent=agent, member_id=None, text=NEW.text
            )
        }


async def test_archived_pending_and_rejected_notes_are_not_compared(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id, _run, old_id = await _with_note(app_session)
    async with app_session(tenant) as db:
        record = await db.get(m.MemoryRecord, old_id)
        assert record is not None
        record.status = "rejected"
    assert (await _hidden_records(app_session, tenant, agent_id))["similar"] == []
    async with app_session(tenant) as db:
        record = await db.get(m.MemoryRecord, old_id)
        assert record is not None
        record.status = "pending"
    assert (await _hidden_records(app_session, tenant, agent_id))["similar"] == []
    async with app_session(tenant) as db:
        record = await db.get(m.MemoryRecord, old_id)
        assert record is not None
        record.status = "approved"
        from datetime import UTC, datetime

        record.archived_at = datetime.now(tz=UTC)
    assert (await _hidden_records(app_session, tenant, agent_id))["similar"] == []


@pytest.mark.parametrize(
    "reply", ['{"decision":"update","note":1}', '{"decision":"replace","note":1}']
)
async def test_a_lesson_a_person_edited_is_never_superseded(
    app_session: AppSessionFactory, reply: str
) -> None:
    """A person who edits a learned lesson made it theirs: a later lesson is
    added beside it, never archives it -- through reconcile, through
    `apply_lesson` told to supersede it, or through `supersede_lesson`."""
    from oc8.learning.reconcile import supersede_lesson

    tenant, agent_id, run_id, old_id = await _with_note(app_session)
    async with app_session(tenant) as db:
        record = await db.get(m.MemoryRecord, old_id)
        assert record is not None
        record.record_metadata = {
            **record.record_metadata,
            "edited_by_member_id": str(uuid.uuid4()),
            "edited_at": "2026-12-11T09:00:00+00:00",
        }
    complete = FakeComplete(answer(reply))
    decision, _target, written = await _decide(app_session, tenant, agent_id, run_id, complete)
    assert decision == "add" and written is not None
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        run = await db.get(m.AgentRun, run_id)
        old = await db.get(m.MemoryRecord, old_id)
        assert agent is not None and run is not None and old is not None
        store = await db.get(m.MemoryStore, old.store_id)
        record = await apply_lesson(
            db,
            agent=agent,
            run=run,
            store=store,
            lesson=NEW,
            decision="replace",
            target=old,
            member_id=None,
        )
        assert record is not None and record.id != old_id
        with pytest.raises(ValueError):
            await supersede_lesson(
                db,
                agent=agent,
                old=old,
                lesson=NEW,
                source_run_id=run_id,
                member_id=None,
                local_only=False,
            )
    rows = await _records(app_session, tenant)
    edited = next(r for r in rows if r.id == old_id)
    assert (edited.content, edited.archived_at) == (OLD, None)
