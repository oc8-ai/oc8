"""A change Oscar proposes in somebody's chat is that person's: they alone read it and apply
it. And no proposal carries a credential, nor shows one it was given before."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool
from oc8.auth import Principal, get_identity_provider
from oc8.authz.pdp import Decision, Effect
from oc8.copilot.capabilities import InvalidOperation
from oc8.copilot.models import CopilotOperation, CopilotProposal
from oc8.copilot.proposals import (
    ProposalNotRejectable,
    ProposalRejected,
    apply_proposal,
    create_proposal,
    readable_proposals,
    reject_proposal,
)
from oc8.main import create_app
from oc8.modelrouter import ToolCall
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import BuilderOffice, Seat, builder_office, copilot_run

pytestmark = pytest.mark.asyncio

WORDS = "EIGENE-MAIL Meier hat gekuendigt"


async def _target(db: Any, office: BuilderOffice) -> m.Agent:
    agent = m.Agent(
        tenant_id=office.tenant, department_id=office.department_id, name="Ziel", mission="alt"
    )
    db.add(agent)
    await db.flush()
    return agent


async def _ask(
    db: Any, office: BuilderOffice, seat: Seat, change: dict[str, Any], **ctx: Any
) -> str:
    """What Oscar is told when he proposes `change` in a chat of `seat`'s."""
    role = "org_admin" if seat is office.admin else "member"
    run, task = await copilot_run(
        db, office, seat=seat, **{"role": role, "acting_token_role": role, **ctx}
    )
    assistant = await db.get(m.Agent, office.assistant_id)
    payload = dict(change)
    outcome = await execute_control_tool(
        db,
        tenant_id=office.tenant,
        agent=assistant,
        task=task,
        tc=ToolCall(
            id="c1",
            name="propose_change",
            arguments={"operation_type": payload.pop("type"), "payload": payload},
        ),
        decision=Decision(Effect.ALLOW),
        assigned_skills=[],
        active_skills=[],
        mcp_conn=None,
        originating_operator=seat.subject,
        run_id=run.id,
    )
    assert outcome is not None
    return outcome.output


async def _of_a_run(
    db: Any, office: BuilderOffice, seat: Seat | None, change: dict[str, Any]
) -> CopilotProposal:
    """Oscar's draft from a chat of `seat`'s; None: one from before runs were kept."""
    run = (await copilot_run(db, office, seat=seat))[0] if seat is not None else None
    return await create_proposal(
        db,
        Principal(
            subject=str(office.assistant_id), tenant_id=office.tenant, role="agent", kind="agent"
        ),
        [change],
        link={"run_id": str(run.id)} if run is not None else None,
    )


def _principal(office: BuilderOffice, seat: Seat, role: str = "org_admin") -> Principal:
    return Principal(subject=seat.subject, tenant_id=office.tenant, role=role)


def _mission(agent: m.Agent, words: str = WORDS) -> dict[str, Any]:
    return {"type": "agent.mission.set", "agentId": str(agent.id), "mission": words}


@pytest.mark.parametrize("whose", ["colleague", "nobody known"])
async def test_a_colleague_neither_reads_nor_answers_it(
    app_session: AppSessionFactory, whose: str
) -> None:
    """Not an administrator either: to them it does not exist."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _target(db, office)
        seat = office.employee if whose == "colleague" else None
        proposal = await _of_a_run(db, office, seat, _mission(agent))
        with pytest.raises(ProposalRejected) as refused:
            await apply_proposal(db, proposal.id, _principal(office, office.admin))
        assert refused.value.reason is None
        with pytest.raises(ProposalNotRejectable):
            await reject_proposal(db, proposal.id, _principal(office, office.admin))
        assert (proposal.status, agent.mission) == ("draft", "alt")
        proposal_id, admin = proposal.id, office.admin

    token = get_identity_provider().mint(tenant_id=tenant, subject=admin.subject, role="org_admin")
    app = create_app()
    async with (
        LifespanManager(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://t/api/v1/copilot",
            headers={"Authorization": f"Bearer {token}"},
        ) as http,
    ):
        assert (await http.get("/proposals")).json() == []
        for answer in (
            await http.get(f"/proposals/{proposal_id}"),
            await http.post(f"/proposals/{proposal_id}/apply"),
            await http.post(f"/proposals/{proposal_id}/reject"),
        ):
            assert answer.status_code in (404, 409)
            assert "Meier" not in answer.text and "mission" not in answer.text


async def test_its_person_reads_and_applies_it(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _target(db, office)
        proposal = await _of_a_run(db, office, office.admin, _mission(agent))
        proposal_id, agent_id, admin = proposal.id, agent.id, office.admin
    token = get_identity_provider().mint(tenant_id=tenant, subject=admin.subject, role="org_admin")
    app = create_app()
    async with (
        LifespanManager(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://t/api/v1/copilot",
            headers={"Authorization": f"Bearer {token}"},
        ) as http,
    ):
        (listed,) = (await http.get("/proposals")).json()
        assert WORDS in json.dumps(listed["operations"][0]["lines"])
        assert listed["refusal"] is None
        assert (await http.post(f"/proposals/{proposal_id}/apply")).status_code == 200
    async with app_session(tenant) as db:
        assert (await db.get(m.Agent, agent_id)).mission == WORDS


async def test_an_outside_program_of_a_colleague_does_not_find_it(
    app_session: AppSessionFactory,
) -> None:
    from oc8.api.mcp_external import _call_tool as call

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _target(db, office)
        theirs = await _of_a_run(db, office, office.employee, _mission(agent))
        own = await _of_a_run(db, office, office.admin, _mission(agent, "neu"))
        admin = _principal(office, office.admin)
        request: Any = type("Request", (), {"state": type("S", (), {})(), "headers": {}})()

        async def said(name: str, **arguments: Any) -> str:
            answer = await call(request, db, admin, name=name, arguments=arguments)
            return json.dumps(answer)

        listed = await said("copilot_list_proposals")
        assert str(own.id) in listed and str(theirs.id) not in listed
        there = {"proposalId": str(theirs.id)}
        assert "proposal not found" in await said("copilot_review_proposal", **there)
        assert "cannot be applied" in await said("copilot_apply_proposal", **there)
        assert "cannot be rejected" in await said("copilot_reject_proposal", **there)
        assert (theirs.status, agent.mission) == ("draft", "alt")


async def test_who_may_not_change_it_is_told_who_does(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _target(db, office)
        said = await _ask(db, office, office.employee, _mission(agent))
        assert said.startswith("ERROR") and "administration" in said and "new agent" in said
        assert (await db.scalars(select(CopilotProposal))).all() == []
        assert (await _ask(db, office, office.admin, _mission(agent))).startswith(
            "Proposal created"
        )


@pytest.mark.parametrize(
    "config",
    [
        {"password": "hunter2-geheim"},
        {"note": "password=hunter2-geheim"},
        {"note": "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"},
    ],
)
async def test_a_credential_is_refused_and_an_older_one_is_hidden(
    app_session: AppSessionFactory, config: dict[str, str]
) -> None:
    from oc8.api.v1.copilot import _response

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _target(db, office)
        trigger = {
            "type": "trigger.create",
            "agentId": str(agent.id),
            "kind": "event",
            "taskText": "Los",
            "eventSource": "email",
            "eventType": "mail.received",
        }
        with pytest.raises(InvalidOperation) as refused:
            await create_proposal(
                db, _principal(office, office.admin), [{**trigger, "eventConfig": config}]
            )
        assert refused.value.reason == "secret_value"
        said = await _ask(db, office, office.admin, {**trigger, "eventConfig": config})
        assert said.startswith("ERROR") and "credential" in said and "hunter2" not in said

        old = await _of_a_run(db, office, office.admin, {**trigger, "eventConfig": {"a": "b"}})
        operation = await db.scalar(
            select(CopilotOperation).where(CopilotOperation.proposal_id == old.id)
        )
        operation.configuration = {**operation.configuration, "eventConfig": config}
        await db.flush()
        shown = await _response(db, old)
        lines = {line["field"]: line["value"] for line in shown["operations"][0]["lines"]}
        (key, value) = next(iter(config.items()))
        assert lines["event_setting"] == f"{key}: [hidden]"
        assert lines["task"] == "Los"
        assert value not in json.dumps(shown) and shown["refusal"] == "secret_value"
        with pytest.raises(ProposalRejected) as applied:
            await apply_proposal(db, old.id, _principal(office, office.admin))
        assert applied.value.reason == "secret_value" and old.status == "draft"
        await reject_proposal(db, old.id, _principal(office, office.admin))
        assert old.status == "rejected"


async def test_a_credential_in_a_rule_is_hidden_wherever_it_stands(
    app_session: AppSessionFactory,
) -> None:
    from oc8.api.v1._changes import change_dto

    secret = "password=hunter2-geheim"
    rule = {"id": "r", "scope": {"connection": "odoo"}, "state": "approval", "text": secret}
    change = {"type": "agent.guardrails.set", "agentId": str(uuid.uuid4()), "upsert": [rule]}
    result = {"ruleStatuses": {"r": {"check": "pending", "text": secret}}}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dto = await change_dto(db, change, result, tenant_id=tenant)
        assert "hunter2" not in dto.model_dump_json() and dto.rules


def _shipped_rights() -> dict[str, list[str]]:
    from pathlib import Path

    from oc8.capas.discovery import discover_plugins

    shipped = str(Path(__file__).resolve().parents[3] / "capas")
    return {
        found.name: list(found.manifest.get("permissions") or [])
        for found in discover_plugins([shipped])
        if found.manifest is not None
    }


async def test_no_right_a_shipped_capa_asks_for_is_a_credential() -> None:
    from oc8.copilot.redaction import carries_secret, hide_secrets

    asked = _shipped_rights()
    assert sum("secrets:use" in rights for rights in asked.values()) >= 10
    for name, rights in asked.items():
        change = {"type": "plugin.enable", "grantedPermissions": rights}
        assert not carries_secret(change), name
        assert hide_secrets(change) == change
    # Only as a right, and only one oc8 knows.
    for change in (
        {"grantedPermissions": ["secrets:use", "password=hunter2-geheim"]},
        {"grantedPermissions": ["sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"]},
        {"password": "secrets:use"},
    ):
        assert carries_secret(change)


@pytest.mark.parametrize("by", ["person", "oscar", "outside program"])
async def test_a_capa_that_uses_stored_credentials_is_proposed_and_enabled(
    app_session: AppSessionFactory, by: str
) -> None:
    from oc8.api.mcp_external import _call_tool as call
    from tests.copilot.test_capa_configure_operation import _installed_capa

    rights = ["mcp:connect", "secrets:use"]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        manifest = {"name": "reader", "version": "1.0.0", "permissions": rights}
        capa = await _installed_capa(db, tenant, manifest=manifest)
        version = await db.get_one(m.CapaVersion, capa.current_version_id)
        version.permissions = rights
        await db.flush()
        change = {
            "type": "plugin.enable",
            "pluginId": str(capa.id),
            "grantedPermissions": rights,
        }
        admin = _principal(office, office.admin)
        if by == "person":
            await create_proposal(db, admin, [change])
        elif by == "oscar":
            said = await _ask(db, office, office.admin, change)
            assert said.startswith("Proposal created"), said
        else:
            request: Any = type("Request", (), {"state": type("S", (), {})(), "headers": {}})()
            answer = await call(
                request, db, admin, name="copilot_propose", arguments={"operations": [change]}
            )
            assert not answer.get("isError"), answer
        proposal = (await db.scalars(select(CopilotProposal))).one()
        assert (await apply_proposal(db, proposal.id, admin)).status == "applied"
        installed = await db.scalar(
            select(m.CapaInstallation).where(m.CapaInstallation.capa_id == capa.id)
        )
        assert installed is not None and set(installed.granted_permissions) == set(rights)


@pytest.mark.parametrize(
    ("config", "secret"),
    [
        ({"password_reset": "true"}, False),
        ({"password_reset": True}, False),
        ({"token_type": "Bearer"}, False),
        ({"token": "bearer-4f9a8c7d6e5b"}, True),
        ({"password": "hunter2-geheim"}, True),
    ],
)
async def test_a_flag_and_a_kind_of_token_are_no_credentials(
    config: dict[str, Any], secret: bool
) -> None:
    from oc8.copilot.redaction import carries_secret, hide_secrets

    assert carries_secret(config) is secret
    assert (hide_secrets(config) != config) is secret


@pytest.mark.parametrize("author", ["another agent", "a person", "an outside program"])
async def test_only_what_a_person_or_a_program_wrote_is_read_by_others(
    app_session: AppSessionFactory, author: str
) -> None:
    """An agent that is not Oscar wrote one before runs were kept: nobody's, as his are."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _target(db, office)
        subject = {
            "another agent": str(agent.id),
            "a person": office.employee.subject,
            "an outside program": f"mcp:{uuid.uuid4()}",
        }[author]
        proposal = await create_proposal(
            db, Principal(subject=subject, tenant_id=tenant, role="agent"), [_mission(agent)]
        )
        read = await readable_proposals(db, [proposal], _principal(office, office.admin))
        assert read == ([] if author == "another agent" else [proposal])
