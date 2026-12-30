"""What the audit log keeps for the owner of a personal agent, and for the member whose chat
project it is: what was asked and answered, what their approvals taught, how they named it."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from tests.conftest import AppSessionFactory
from tests.decide.test_service import QUESTIONS, _choice, _FakeLlm, _install, _yes
from tests.guardrails.test_learned_rule_accept import (
    NO_VALUE,
    _accept,
    _approve,
    _bus,  # noqa: F401
    _delivered,  # noqa: F401
    _jobs,  # noqa: F401
    _open_one,
)
from tests.learning.helpers import Jobs
from tests.learning.rule_fixtures import Office, office

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.decide import decide
from oc8.guardrails.learned_rule import decline_suggestion
from oc8.main import create_app

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]
SUBJECT = "Scheidung-Meier"


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://t/api/v1") as http,
    ):
        yield http


def _as(tenant: uuid.UUID, subject: str) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role="org_admin")
    return {"Authorization": f"Bearer {token}"}


async def _read(
    http: AsyncClient, tenant: uuid.UUID, subject: str
) -> tuple[dict[str, dict[str, Any]], str]:
    """The events by action, and the list, both exports and the activity list as text."""
    headers = _as(tenant, subject)
    listed = await http.get("/audit", params={"limit": 200}, headers=headers)
    assert listed.status_code == 200, listed.text
    said = [listed.text]
    for path, params in (
        ("/audit/export", {"format": "csv"}),
        ("/audit/export", {"format": "jsonl"}),
        ("/activity", {}),
    ):
        answer = await http.get(path, params=params, headers=headers)
        assert answer.status_code == 200, answer.text
        said.append(answer.text)
    events = {e["action"]: e["resource"] for e in listed.json()["events"]}
    return events, "\n".join(said)


async def _taught(app_session: AppSessionFactory, jobs: Jobs, *, personal: bool) -> Office:
    """An agent whose approvals made a suggestion: `ed`'s own, or a department's."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        made = await office(db, tenant)
    await _approve(app_session, made, jobs, 5, compared=NO_VALUE)
    async with app_session(tenant) as db:
        if personal:
            department = await db.get_one(m.Department, made.dept)
            department.kind, department.owner_member_id = "personal", made.editor
            department.frame = {**department.frame, "closed": True}
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=made.editor,
                department_id=made.dept,
                seat_role="dept_approver",
                agent_manage=True,
            )
        )
    return made


@pytest.mark.parametrize("personal", [True, False], ids=["personal", "department"])
async def test_what_a_decision_call_answered_and_was_about(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    _jobs: Jobs,  # noqa: F811
    personal: bool,
) -> None:
    made = await _taught(app_session, _jobs, personal=personal)
    _install(monkeypatch, None, _FakeLlm({"q1": _yes(0.9), "q2": _choice("OPT-sales", 0.9)}))
    async with app_session(made.tenant) as db:
        await decide(
            db,
            tenant_id=made.tenant,
            purpose="trigger.precondition",
            context="x",
            questions=QUESTIONS,
            agent=await db.get_one(m.Agent, made.agent.id),
            subject={"about": SUBJECT},
        )
    async with _http() as http:
        owners, _ = await _read(http, made.tenant, "ed")
        others, said = await _read(http, made.tenant, "chef")
    full = owners["trigger.precondition"]
    assert full["subject"] == {"about": SUBJECT}
    assert full["answers"]["q2"]["value"] == "OPT-sales"
    if personal:
        assert SUBJECT not in said and "OPT-sales" not in said
        kept = {k: v for k, v in full.items() if k not in ("answers", "subject")}
        assert others["trigger.precondition"] == kept
    else:
        assert others["trigger.precondition"] == full


@pytest.mark.parametrize("decision", ["declined", "accepted"])
@pytest.mark.parametrize("personal", [True, False], ids=["personal", "department"])
async def test_what_their_approvals_taught(
    app_session: AppSessionFactory,
    _jobs: Jobs,  # noqa: F811
    decision: str,
    personal: bool,
) -> None:
    made = await _taught(app_session, _jobs, personal=personal)
    row = await _open_one(app_session, made)
    if decision == "accepted":
        await _accept(app_session, made, row)
    else:
        async with app_session(made.tenant) as db:
            await decline_suggestion(
                db,
                suggestion_id=row.id,
                agent=await db.get_one(m.Agent, made.agent.id),
                member_id=made.editor,
                token_role="org_admin",
            )
    async with _http() as http:
        owners, _ = await _read(http, made.tenant, "ed")
        others, said = await _read(http, made.tenant, "chef")
    for what in ("created", decision):
        action = f"agent.guardrails.suggestion_{what}"
        full = owners[action]
        assert full["pattern"] == row.pattern
        words = {"pattern", "bound", "domains"} if personal else set()
        assert others[action] == {k: v for k, v in full.items() if k not in words}
    assert (f'"pattern": "{row.pattern}"' in said.replace('":"', '": "')) is not personal


async def test_how_a_member_named_their_chat_project(
    app_session: AppSessionFactory,
    _jobs: Jobs,  # noqa: F811
) -> None:
    made = await _taught(app_session, _jobs, personal=False)
    async with _http() as http:
        headers = _as(made.tenant, "ed")
        created = await http.post(
            "/chat/projects", json={"name": SUBJECT, "instructions": ""}, headers=headers
        )
        path = f"/chat/projects/{created.json()['id']}"
        await http.patch(path, json={"name": f"{SUBJECT} 2"}, headers=headers)
        await http.delete(path, headers=headers)
        owners, _ = await _read(http, made.tenant, "ed")
        others, said = await _read(http, made.tenant, "chef")
    actions = {f"chat.project.{what}" for what in ("created", "updated", "deleted")}
    assert actions <= owners.keys() and actions <= others.keys()
    assert all(SUBJECT in owners[action]["name"] for action in actions)
    assert SUBJECT not in said
    assert all(json.dumps(created.json()["id"]) in json.dumps(others[a]) for a in actions)
