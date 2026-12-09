"""The Copilot's template suggestion (`find_templates`) reaches the answer as a
core `template_suggestion` part, consumed with the run's other parts; an
edition part cannot pose as one."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.chat.service import record_assistant_reply
from oc8.edition.tools import CORE_PART_TYPES, clean_parts
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _candidate(label: str, score: float = 0.8, **extra: Any) -> dict[str, Any]:
    return {
        "kind": "agent",
        "id": str(uuid.uuid4()),
        "label": label,
        "roleTitle": "Buchhaltung",
        "summary": "Prüft Rechnungen.",
        "avatarSeed": "seed",
        "scope": "department",
        "departmentName": "Ops",
        "sharedBy": None,
        "systems": ["odoo"],
        "hasTriggers": False,
        "knowledgeDropped": 0,
        "skillsDropped": 0,
        "requiresInstall": False,
        "canInstall": False,
        "triggerToken": None,
        "score": score,
        **extra,
    }


async def _reply(
    app_session: AppSessionFactory, context: dict[str, Any], outputs: tuple[str, ...] = ("Hi.",)
) -> tuple[list[m.ChatMessage], dict[str, Any]]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Ops", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="Copilot")
        db.add(agent)
        await db.flush()
        session = m.ChatSession(tenant_id=tenant, agent_id=agent.id, member_id=uuid.uuid4())
        db.add(session)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            source="chat",
            state="done",
            context={"chat_session_id": str(session.id), **context},
        )
        db.add(run)
        await db.flush()
        for output in outputs:
            await record_assistant_reply(db, run=run, output=output)
        replies = (
            (await db.execute(select(m.ChatMessage).where(m.ChatMessage.session_id == session.id)))
            .scalars()
            .all()
        )
        return list(replies), dict(run.context or {})


async def test_suggestion_on_the_run_becomes_the_part_and_is_consumed(
    app_session: AppSessionFactory,
) -> None:
    candidates = [_candidate("Rechnungsprüfer", 0.9), _candidate("Mahnwesen", 0.7)]
    replies, context = await _reply(
        app_session, {"template_suggestion": candidates}, ("Passt eine Vorlage?", "Noch was.")
    )
    by_content = {r.content: r for r in replies}
    assert by_content["Passt eine Vorlage?"].parts == [
        {"type": "template_suggestion", "candidates": candidates}
    ]
    assert not by_content["Noch was."].parts
    assert context.get("template_suggestion") is None, "consumed"


async def test_at_most_three_candidates_and_junk_is_dropped(
    app_session: AppSessionFactory,
) -> None:
    good = [_candidate(f"T{i}") for i in range(4)]
    replies, _ = await _reply(
        app_session, {"template_suggestion": ["junk", {"label": "no kind"}, *good]}
    )
    (reply,) = replies
    assert reply.parts == [{"type": "template_suggestion", "candidates": good[:3]}]


async def test_withdrawn_or_empty_suggestion_shows_no_card(
    app_session: AppSessionFactory,
) -> None:
    for raw in (None, [], "text", [{"no": "kind"}]):
        replies, _ = await _reply(app_session, {"template_suggestion": raw})
        (reply,) = replies
        assert not reply.parts, raw


async def test_a_builder_proposal_in_the_same_turn_wins(
    app_session: AppSessionFactory,
) -> None:
    proposal_id = str(uuid.uuid4())
    replies, context = await _reply(
        app_session,
        {"template_suggestion": [_candidate("T")], "builder_proposal_id": proposal_id},
    )
    (reply,) = replies
    assert reply.parts == [{"type": "agent_builder", "proposalId": proposal_id}]
    assert context.get("template_suggestion") is None, "consumed all the same"


async def test_the_part_type_is_reserved_for_core(app_session: AppSessionFactory) -> None:
    assert "template_suggestion" in CORE_PART_TYPES
    spoof = {"type": "template_suggestion", "candidates": [_candidate("Fake")]}
    assert clean_parts([spoof]) == []
    replies, _ = await _reply(app_session, {"parts": [spoof]})
    (reply,) = replies
    assert not reply.parts
