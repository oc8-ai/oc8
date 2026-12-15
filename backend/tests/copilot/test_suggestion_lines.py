"""The Copilot's line for an open domains suggestion
(`guardrail_rules.copilot_suggestion_lines`): it names the proposed domains
and counts only (D1), never an approver or an address."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from oc8 import models as m
from oc8.approvals import decide_approval
from oc8.copilot.guardrail_rules import copilot_suggestion_lines
from oc8.learning import rule_suggestions
from oc8.notifications import delivery, service
from tests.conftest import AppSessionFactory
from tests.learning.helpers import Jobs
from tests.learning.rule_fixtures import (
    actor,
    held_card,
    held_run,
    mail_capa,
    office,
    to_domains,
    warm_listing,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _jobs(monkeypatch: pytest.MonkeyPatch) -> Iterator[Jobs]:
    jobs = Jobs()
    monkeypatch.setattr("oc8.learning.background._spawn", jobs)
    monkeypatch.setattr("oc8.learning.reflect.schedule_reflection", lambda **_: None)
    monkeypatch.setattr("oc8.learning.reflect.schedule_success_check", lambda **_: None)
    yield jobs


@pytest.fixture(autouse=True)
async def _delivered(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    async def _fake(**_: Any) -> None:
        return None

    monkeypatch.setattr(delivery, "deliver", _fake)
    yield
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks), return_exceptions=True)


@pytest.fixture(autouse=True)
def _bus(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Bus:
        async def publish_event(self, *_: Any, **__: Any) -> None:
            return None

    monkeypatch.setattr(rule_suggestions, "get_event_bus", lambda: _Bus())


async def test_the_copilot_line_names_the_proposed_domains_and_counts_only(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_send")
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        o = await office(db, tenant)
        approver = await db.get(m.OrgMember, o.approver)
        assert approver is not None
        approver.display_name = "Anna Approver"
        approver.email = "anna@kunde.de"
    await mail_capa(
        app_session, o, monkeypatch, tool_labels={"mail_send": {"verb": "Send", "object": "mail"}}
    )
    async with app_session(tenant) as db:
        for _ in range(5):
            card = await held_card(
                db,
                o,
                await held_run(db, o),
                tool="mail_send",
                tier="outward",
                **to_domains("partner.de"),
            )
            await decide_approval(
                db, card, decision="approve", tenant_id=tenant, actor=await actor(db, o)
            )
    await _jobs.run_all()
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        lines = await copilot_suggestion_lines(
            db, agent, member_id=o.editor, token_role="org_admin"
        )
        # Someone who may not edit the agent is told nothing.
        assert await copilot_suggestion_lines(db, agent, member_id=o.approver) == []
    assert lines == [
        "- Send mail (Mail, outward): 5 approved, 0 rejected -> "
        "From now on on its own to @partner.de, to everyone else with approval"
    ]
    for leak in ("Anna", "anna@", str(o.approver), str(o.editor)):
        assert leak not in lines[0], leak
