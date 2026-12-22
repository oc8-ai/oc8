"""`agents.hire_copy`: start a new agent from an existing one.

A copy carries the source's PUBLISHED behaviour and its live presentation,
skills, knowledge and triggers -- and never anything private to the source:
its logins, its memory, its runs, its team relations, its sharing flag."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import set_require_hire_approval
from oc8.agents.hire_copy import SourceNotCopyable, copy_plan, hire_copy
from oc8.agents.versioning import publish_version
from oc8.auth.principal import Principal
from oc8.capas.service import HireReport
from oc8.connections.integrations import Integration
from oc8.departments.personal_hire import HireBinding
from oc8.guardrails.model import (
    own_action_id,
    own_action_problems,
    parse_guardrails,
    rule_hash,
)
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.triggers.service import create_trigger
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_POLICY = {"enabled": True, "read": True, "modify": False}
_FRAME = {"tools": {"github_mcp": dict(_POLICY)}}
# Namespaced so no other test's inbound event matches a leftover trigger.
_EVENT_TYPE = "github.issues.opened.test-hire-copy"


@dataclass
class World:
    tenant: uuid.UUID
    dept: m.Department
    hirer: m.OrgMember
    other: m.OrgMember
    source: m.Agent
    principal: Principal


async def _member(db: AsyncSession, tenant: uuid.UUID, name: str) -> m.OrgMember:
    subject = f"{name}-{uuid.uuid4().hex[:8]}"
    member = m.OrgMember(
        tenant_id=tenant, subject=subject, subject_uuid=uuid.uuid4(), display_name=name
    )
    db.add(member)
    await db.flush()
    return member


async def _world(
    db: AsyncSession,
    tenant: uuid.UUID,
    *,
    role: str = "org_admin",
    organisation: bool = True,
    **agent: Any,
) -> World:
    if organisation:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:8]}",
                name="T",
                tier="standard",
                region="eu",
                settings={},
            )
        )
    dept = m.Department(tenant_id=tenant, name="Sales", frame=dict(_FRAME))
    db.add(dept)
    await db.flush()
    hirer = await _member(db, tenant, "hirer")
    other = await _member(db, tenant, "other")
    fields: dict[str, Any] = {
        "name": "Quoter",
        "role_title": "Sales rep",
        "mission": "A",
        "definition": {
            "persona": "friendly",
            "skills": ["quotes"],
            "max_steps": 7,
            "web_search": True,
            "reports_to": "Boss",
        },
        "narrowing": {"tools": {"github_mcp": dict(_POLICY)}},
        "runtime_ref": "oc8-native",
        "presentation": {"prompt_starters": ["Make a quote"], "avatar_color": "teal"},
        "is_team_lead": True,
        "test_gate": "block",
        "shared_as_template": True,
    }
    fields.update(agent)
    source = m.Agent(tenant_id=tenant, department_id=dept.id, **fields)
    db.add(source)
    await db.flush()
    db.add(m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=source.id))
    await db.flush()
    await publish_version(db, source, origin="system")
    principal = Principal(subject=hirer.subject, tenant_id=tenant, role=role)
    return World(tenant, dept, hirer, other, source, principal)


async def _copy(db: AsyncSession, w: World, **kw: Any) -> m.Agent:
    kw.setdefault("department_id", w.dept.id)
    return await hire_copy(
        db, tenant_id=w.tenant, source=w.source, hirer=w.hirer, principal=w.principal, **kw
    )


async def _skill(db: AsyncSession, w: World, name: str, owner: uuid.UUID | None) -> uuid.UUID:
    skill = m.Skill(tenant_id=w.tenant, name=name, owner_user_id=owner)
    db.add(skill)
    await db.flush()
    version = m.SkillVersion(
        tenant_id=w.tenant,
        skill_id=skill.id,
        semver="1.0.0",
        definition={"name": name},
        artifact_hash=b"x",
    )
    db.add(version)
    await db.flush()
    skill.current_version_id = version.id
    db.add(m.SkillAssignment(tenant_id=w.tenant, agent_id=w.source.id, skill_version_id=version.id))
    await db.flush()
    return version.id


async def test_copies_published_not_draft(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        w.source.mission = "B"  # the working copy, never published
        w.source.role_title = "Draft role"
        await db.flush()
        copy = await _copy(db, w)
        assert copy.mission == "A"
        assert copy.role_title == "Sales rep"
        assert copy.current_version_id is not None


async def test_copies_definition_narrowing_runtime_presentation(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        copy = await _copy(db, w)
        for key in ("persona", "skills", "max_steps", "web_search"):
            assert copy.definition[key] == w.source.definition[key]
        assert "reports_to" not in copy.definition  # a team relation
        assert copy.narrowing == w.source.narrowing
        assert copy.runtime_ref == "oc8-native"
        assert copy.presentation["prompt_starters"] == ["Make a quote"]
        assert copy.presentation["avatar_color"] == "teal"
        assert copy.department_id == w.dept.id
        assert copy.id != w.source.id


async def test_overrides_apply(app_session: AppSessionFactory) -> None:
    from oc8.capas.service import HireOverrides

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        copy = await _copy(
            db,
            w,
            name="Mine",
            overrides=HireOverrides(role_title="R", mission="M", avatar_color="red"),
        )
        assert (copy.name, copy.role_title, copy.mission) == ("Mine", "R", "M")
        assert copy.presentation["avatar_color"] == "red"


async def test_never_copies_private_parts(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        db.add(
            m.AgentToolAccess(
                tenant_id=w.tenant, agent_id=w.source.id, tool_key="github_mcp", mode="user"
            )
        )
        await db.flush()
        copy = await _copy(db, w)
        access = await db.scalar(
            select(func.count())
            .select_from(m.AgentToolAccess)
            .where(m.AgentToolAccess.agent_id == copy.id)
        )
        assert access == 0
        stores = (
            (
                await db.execute(
                    select(m.MemoryStore).where(m.MemoryStore.owner_id.in_([copy.id, w.source.id]))
                )
            )
            .scalars()
            .all()
        )
        mine = [s for s in stores if s.owner_id == copy.id]
        assert len(mine) == 1 and mine[0].tier == "agent"
        assert mine[0].id not in {s.id for s in stores if s.owner_id == w.source.id}
        runs = await db.scalar(
            select(func.count()).select_from(m.AgentRun).where(m.AgentRun.agent_id == copy.id)
        )
        assert runs == 0
        versions = await db.scalar(
            select(func.count())
            .select_from(m.AgentVersion)
            .where(m.AgentVersion.agent_id == copy.id)
        )
        assert versions == 1
        assert copy.shared_as_template is False
        assert copy.test_gate == "warn"
        assert copy.is_team_lead is False
        assert copy.confirmed_skills is None


async def test_knowledge_filtered_by_hirer_access(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        shared = m.KnowledgeBase(tenant_id=w.tenant, name="Prices", embedding_model="e")
        # A chat's own base: no person reads it as knowledge (`knowledge:view`
        # covers shared bases only), so it never reaches a copy.
        private = m.KnowledgeBase(
            tenant_id=w.tenant,
            name="Chat",
            embedding_model="e",
            kind="chat",
            chat_session_id=uuid.uuid4(),
        )
        db.add_all([shared, private])
        await db.flush()
        for kb in (shared, private):
            db.add(
                m.KnowledgeGrant(
                    tenant_id=w.tenant, kb_id=kb.id, grantee_type="agent", grantee_id=w.source.id
                )
            )
        await db.flush()
        plan = await copy_plan(db, source=w.source, hirer=w.hirer, principal=w.principal)
        assert (plan.knowledge_total, plan.knowledge_kept) == (2, 1)
        from oc8.capas.service import HireReport

        report = HireReport()
        copy = await _copy(db, w, report=report)
        kb_ids = (
            (
                await db.execute(
                    select(m.KnowledgeGrant.kb_id).where(
                        m.KnowledgeGrant.grantee_type == "agent",
                        m.KnowledgeGrant.grantee_id == copy.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert list(kb_ids) == [shared.id]
        assert report.dropped_knowledge == 1
        version = await db.get(m.AgentVersion, copy.current_version_id)
        assert version is not None
        assert version.payload["knowledge_grants"] == [str(shared.id)]


async def test_knowledge_dropped_without_knowledge_view(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant, role="member")
        kb = m.KnowledgeBase(tenant_id=w.tenant, name="Prices", embedding_model="e")
        db.add(kb)
        await db.flush()
        db.add(
            m.KnowledgeGrant(
                tenant_id=w.tenant, kb_id=kb.id, grantee_type="agent", grantee_id=w.source.id
            )
        )
        await db.flush()
        plan = await copy_plan(db, source=w.source, hirer=w.hirer, principal=w.principal)
        assert (plan.knowledge_total, plan.knowledge_kept) == (1, 0)
        # Without the hirer's own token, nothing is assumed: fails closed.
        plan = await copy_plan(db, source=w.source, hirer=w.hirer)
        assert plan.knowledge_kept == 0


async def test_personal_skill_of_other_dropped(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        org = await _skill(db, w, "quotes", None)
        own = await _skill(db, w, "mine", w.hirer.id)
        # `Skill.owner_user_id` has no writer in core; the hirer's subject
        # uuid names them as well as their member id.
        own_by_subject = await _skill(db, w, "mine too", w.hirer.subject_uuid)
        await _skill(db, w, "theirs", w.other.id)
        await _skill(db, w, "theirs too", w.other.subject_uuid)
        plan = await copy_plan(db, source=w.source, hirer=w.hirer, principal=w.principal)
        assert (plan.skills_total, plan.skills_kept) == (5, 3)
        from oc8.capas.service import HireReport

        report = HireReport()
        copy = await _copy(db, w, report=report)
        assigned = (
            (
                await db.execute(
                    select(m.SkillAssignment.skill_version_id).where(
                        m.SkillAssignment.agent_id == copy.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert set(assigned) == {org, own, own_by_subject}
        assert report.dropped_skills == 2


async def _triggers(db: AsyncSession, w: World) -> None:
    await create_trigger(
        db,
        tenant_id=w.tenant,
        agent_id=w.source.id,
        kind="cron",
        task_text="daily",
        cron_expression="0 9 * * *",
    )
    await create_trigger(
        db,
        tenant_id=w.tenant,
        agent_id=w.source.id,
        kind="event",
        task_text="on issue",
        event_source="github",
        event_type=_EVENT_TYPE,
    )
    await create_trigger(
        db, tenant_id=w.tenant, agent_id=w.source.id, kind="webhook", task_text="on hook"
    )
    db.add(
        m.Trigger(
            tenant_id=w.tenant,
            agent_id=w.source.id,
            kind="once",
            task_text="follow up",
            next_run_at=func.now(),
        )
    )
    await db.flush()


def _github_binding() -> HireBinding:
    integration = Integration(
        name="github",
        label="GitHub",
        summary="",
        tool_key="github",
        connection_key="github",
        kind="credential",
        provider=None,
        credential_type="github_token",
        credential_env_fields={},
    )
    return HireBinding(
        integration=integration, credential_id=None, oauth_connection_id=None, organisation=True
    )


async def _copy_triggers(db: AsyncSession, agent_id: uuid.UUID) -> list[m.Trigger]:
    rows = await db.execute(
        select(m.Trigger).where(m.Trigger.agent_id == agent_id).order_by(m.Trigger.kind)
    )
    return list(rows.scalars())


async def test_a_copied_webhook_still_delivers_messages(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        for carries in (True, False):
            await create_trigger(
                db,
                tenant_id=tenant,
                agent_id=w.source.id,
                kind="webhook",
                task_text=str(carries),
                carries_messages=carries,
            )
        copy = await _copy(db, w)
        rows = await _copy_triggers(db, copy.id)
        assert {t.task_text: t.carries_messages for t in rows} == {"True": True, "False": False}


async def test_a_copy_of_an_agent_under_review_is_a_new_agent(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        w.source.data_rights_review_until = datetime.now(UTC) + timedelta(days=3)
        await db.flush()
        copy = await _copy(db, w)
        assert copy.data_rights_review_until is None


async def test_triggers_cron_event_webhook_once(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await _triggers(db, w)
        source_hook = await db.scalar(
            select(m.Trigger.webhook_token).where(
                m.Trigger.agent_id == w.source.id, m.Trigger.kind == "webhook"
            )
        )
        plan = await copy_plan(db, source=w.source, hirer=w.hirer, principal=w.principal)
        assert [t["kind"] for t in plan.triggers] == ["cron", "event", "webhook"]
        assert plan.triggers[1]["source"] == "github"
        assert all("webhook_token" not in t for t in plan.triggers)

        # No login for github: the event trigger is dropped.
        copy = await _copy(db, w)
        rows = await _copy_triggers(db, copy.id)
        assert [t.kind for t in rows] == ["cron", "webhook"]
        cron = rows[0]
        assert (cron.cron_expression, cron.task_text) == ("0 9 * * *", "daily")
        assert cron.next_run_at is not None
        hook = rows[1]
        assert hook.webhook_token and hook.webhook_token != source_hook

        # The hirer's own login for github: the event trigger is kept, and it
        # never listens on the source's login.
        copy = await _copy(db, w, bindings=[_github_binding()])
        rows = await _copy_triggers(db, copy.id)
        assert [t.kind for t in rows] == ["cron", "event", "webhook"]
        event = rows[1]
        assert (event.event_source, event.event_type) == ("github", _EVENT_TYPE)
        assert event.event_target_credential_id is None
        assert event.event_target_oauth_connection_id is None


async def test_disabled_source_trigger_not_copied(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        trig = await create_trigger(
            db,
            tenant_id=w.tenant,
            agent_id=w.source.id,
            kind="cron",
            task_text="off",
            cron_expression="0 9 * * *",
        )
        trig.enabled = False
        await db.flush()
        plan = await copy_plan(db, source=w.source, hirer=w.hirer, principal=w.principal)
        assert plan.triggers == []


async def test_systems_from_tool_access(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        db.add_all(
            [
                m.AgentToolAccess(
                    tenant_id=w.tenant, agent_id=w.source.id, tool_key="odoo", mode="user"
                ),
                m.AgentToolAccess(
                    tenant_id=w.tenant, agent_id=w.source.id, tool_key="github_mcp", mode="fixed"
                ),
            ]
        )
        await db.flush()
        plan = await copy_plan(db, source=w.source, hirer=w.hirer, principal=w.principal)
        assert plan.systems == ["github_mcp", "odoo"]


@pytest.mark.parametrize("state", ["archived", "unpublished", "awaiting_hire"])
async def test_not_copyable_states(app_session: AppSessionFactory, state: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        if state == "archived":
            w.source.deleted_at = func.now()
        elif state == "unpublished":
            w.source.current_version_id = None
        else:
            w.source.status = "pending_approval"
        await db.flush()
        await db.refresh(w.source)
        with pytest.raises(SourceNotCopyable):
            await _copy(db, w)
        with pytest.raises(SourceNotCopyable):
            await copy_plan(db, source=w.source, hirer=w.hirer, principal=w.principal)


async def test_paused_is_copyable(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant, status="paused")
        copy = await _copy(db, w)
        assert copy.status == "idle"


async def test_hire_gate_applies(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await set_require_hire_approval(db, tenant_id=w.tenant, enabled=True)
        copy = await _copy(db, w)
        assert copy.status == "pending_approval"
        request = await db.scalar(
            select(m.ApprovalRequest).where(
                m.ApprovalRequest.agent_id == copy.id,
                m.ApprovalRequest.action_type == "hire_agent",
            )
        )
        assert request is not None

        personal = m.Department(
            tenant_id=w.tenant,
            name="Mine",
            kind=DEPARTMENT_KIND_PERSONAL,
            owner_member_id=w.hirer.id,
            frame={**_FRAME, "closed": True},
        )
        db.add(personal)
        await db.flush()
        mine = await _copy(db, w, department_id=personal.id, owner_hire=True)
        assert mine.status == "idle"


async def test_personal_department_needs_its_owner(app_session: AppSessionFactory) -> None:
    from oc8.capas.service import PluginError

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        theirs = m.Department(
            tenant_id=w.tenant,
            name="Theirs",
            kind=DEPARTMENT_KIND_PERSONAL,
            owner_member_id=w.other.id,
            frame={**_FRAME, "closed": True},
        )
        db.add(theirs)
        await db.flush()
        with pytest.raises(PluginError):
            await _copy(db, w, department_id=theirs.id, owner_hire=True)
        with pytest.raises(PluginError):
            await _copy(db, w, department_id=theirs.id)


async def test_personal_copy_creates_triggers_as_the_owner(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await _triggers(db, w)
        personal = m.Department(
            tenant_id=w.tenant,
            name="Mine",
            kind=DEPARTMENT_KIND_PERSONAL,
            owner_member_id=w.hirer.id,
            frame={**_FRAME, "closed": True},
        )
        db.add(personal)
        await db.flush()
        copy = await _copy(db, w, department_id=personal.id, owner_hire=True)
        rows = await _copy_triggers(db, copy.id)
        assert [t.kind for t in rows] == ["cron", "webhook"]
        assert {t.created_by_member_id for t in rows} == {w.hirer.id}
        assert next(t for t in rows if t.kind == "webhook").acts_for_creator is False


async def test_polled_event_trigger_listens_on_the_hirers_login_never_the_sources(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review focus 4: the source's event trigger listens on the source's own
    login. A copy's listens on the login the hirer chose, or is dropped."""
    from tests.events.polled import (
        CREDENTIAL_TYPE,
        FakePoller,
        baseline_then,
        login,
        polled_setup,
        register,
        use_kek,
    )

    use_kek(monkeypatch)
    polled = await polled_setup(app_session)
    register(polled, FakePoller(baseline_then(lambda _c: [])))
    hirers_login = await login(app_session, polled.tenant, username="hirer")
    async with app_session(polled.tenant) as db:
        w = await _world(db, polled.tenant, organisation=False)
        db.add(
            m.AgentToolAccess(
                tenant_id=w.tenant,
                agent_id=w.source.id,
                tool_key=polled.tool_key,
                mode="fixed",
                credential_id=polled.credential_id,
            )
        )
        await db.flush()
        source_trigger = await create_trigger(
            db,
            tenant_id=w.tenant,
            agent_id=w.source.id,
            kind="event",
            task_text="on item",
            event_source=polled.source,
            event_type=polled.event_type,
            event_target_credential_id=polled.credential_id,
            event_config={"folder": "Sources-Inbox"},
        )
        assert source_trigger.event_target_credential_id == polled.credential_id

        # No login chosen for the capa: the trigger is dropped, never bound
        # to the source's login.
        dropped = await _copy(db, w)
        assert await _copy_triggers(db, dropped.id) == []

        binding = HireBinding(
            integration=Integration(
                name=polled.source,
                label="Test",
                summary="",
                tool_key=polled.tool_key,
                connection_key="default",
                kind="credential",
                provider=None,
                credential_type=CREDENTIAL_TYPE,
                credential_env_fields={},
            ),
            credential_id=hirers_login,
            oauth_connection_id=None,
            organisation=True,
        )
        copy = await _copy(db, w, bindings=[binding])
        rows = await _copy_triggers(db, copy.id)
        assert len(rows) == 1
        event = rows[0]
        assert event.kind == "event"
        assert event.event_target_credential_id == hirers_login
        assert event.event_target_credential_id != polled.credential_id
        assert event.enabled is True
        access = await db.scalar(
            select(m.AgentToolAccess).where(m.AgentToolAccess.agent_id == copy.id)
        )
        assert access is not None and access.credential_id == hirers_login


async def test_a_copy_stores_its_departments_rules(app_session: AppSessionFactory) -> None:
    """A copy is a hire like any other: it starts from its department's frame
    and its narrowing, converted to rules before v1 (`start_template_rules`),
    never from `{}` -- which would read the live shared frame instead."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        copy = await _copy(db, w)
        rules = copy.guardrails.get("rules")
        assert copy.guardrails.get("basic") and rules
        assert any(
            r["scope"].get("connection") == "github_mcp"
            and r["scope"].get("kind") == "change"
            and r["state"] == "never"
            for r in rules
        )
        v1 = await db.get(m.AgentVersion, copy.current_version_id)
        assert v1 is not None and v1.payload["guardrails"] == copy.guardrails
        statuses = (
            await db.execute(
                select(m.AgentGuardrailRuleStatus.rule_id).where(
                    m.AgentGuardrailRuleStatus.agent_id == copy.id
                )
            )
        ).scalars()
        assert set(statuses) == {r["id"] for r in rules}


# -- the source's rules (R13) and login pins -----------------------------------


def _rule(rule_id: str, scope: dict[str, Any], state: str, **more: Any) -> dict[str, Any]:
    return {"id": rule_id, "scope": scope, "state": state, "accepted": True, **more}


async def _rules_world(db: AsyncSession, tenant: uuid.UUID, rules: list[dict[str, Any]]) -> World:
    return await _world(
        db,
        tenant,
        guardrails={"schema_version": 1, "basic": "vorsichtig", "rules": rules},
    )


def _by_id(agent: m.Agent) -> dict[str, dict[str, Any]]:
    return {r["id"]: r for r in agent.guardrails["rules"]}


async def test_a_copy_keeps_the_sources_rules_and_basic_setting(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ask = _rule("u-ask-send", {"connection": "github_mcp", "kind": "outward"}, "approval")
        w = await _rules_world(db, tenant, [ask])
        report = HireReport()
        copy = await _copy(db, w, report=report)
        assert copy.guardrails["basic"] == "vorsichtig"
        assert _by_id(copy)["u-ask-send"]["state"] == "approval"
        assert _by_id(copy)["u-ask-send"]["origin"] == "user"
        # The floor stays: the department's settings as for every hire.
        assert any(r["origin"] == "migrated" for r in copy.guardrails["rules"])
        assert report.dropped_rules == 0
        v1 = await db.get(m.AgentVersion, copy.current_version_id)
        assert v1 is not None and v1.payload["guardrails"] == copy.guardrails
        statuses = set(
            (
                await db.execute(
                    select(m.AgentGuardrailRuleStatus.rule_id).where(
                        m.AgentGuardrailRuleStatus.agent_id == copy.id
                    )
                )
            ).scalars()
        )
        assert statuses == {r["id"] for r in copy.guardrails["rules"]}


async def test_a_rule_on_a_connection_the_target_switches_off_is_dropped(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        slack = _rule("u-slack", {"connection": "slack_mcp"}, "auto")
        keep = _rule("u-keep", {"connection": "github_mcp", "kind": "outward"}, "approval")
        w = await _rules_world(db, tenant, [slack, keep])
        target = m.Department(
            tenant_id=tenant,
            name="Ops",
            frame={"tools": {"github_mcp": dict(_POLICY), "slack_mcp": {"enabled": False}}},
        )
        db.add(target)
        await db.flush()
        w.source.narrowing = {"tools": {"github_mcp": dict(_POLICY), "slack_mcp": dict(_POLICY)}}
        await db.flush()
        await publish_version(db, w.source, origin="system")
        report = HireReport()
        copy = await _copy(db, w, department_id=target.id, report=report)
        rules = _by_id(copy)
        assert "u-slack" not in rules and "u-keep" in rules
        assert report.dropped_rules == 1
        # The department's "off" stays a `never` for the copy.
        assert any(
            r["scope"].get("connection") == "slack_mcp" and r["state"] == "never"
            for r in rules.values()
        )


async def test_an_acknowledged_auto_delete_rule_asks_in_the_copy(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        delete = _rule(
            "u-del",
            {"connection": "github_mcp", "kind": "delete"},
            "auto",
            risk_acknowledged=True,
        )
        w = await _rules_world(db, tenant, [delete])
        copy = await _copy(db, w)
        rule = _by_id(copy)["u-del"]
        assert rule["state"] == "approval"
        assert rule.get("risk_acknowledged", False) is False


async def test_migrated_rules_of_the_source_are_not_copied(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        migrated = _rule(
            "m-source-own", {"connection": "github_mcp", "kind": "read"}, "auto", origin="migrated"
        )
        card = _rule(
            "c-card",
            {"connection": "github_mcp", "kind": "outward"},
            "never",
            origin="approval_card",
        )
        w = await _rules_world(db, tenant, [migrated, card])
        report = HireReport()
        copy = await _copy(db, w, report=report)
        rules = _by_id(copy)
        assert "m-source-own" not in rules
        assert rules["c-card"]["origin"] == "approval_card"
        assert report.dropped_rules == 0


async def test_a_copy_keeps_learned_rules(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        learned = _rule(
            "l-1",
            {"connection": "github_mcp", "kind": "outward"},
            "auto",
            origin="learned",
        )
        w = await _rules_world(db, tenant, [learned])
        copy = await _copy(db, w)
        assert "l-1" in _by_id(copy)
        assert _by_id(copy)["l-1"]["origin"] == "learned"


async def test_a_copy_never_keeps_the_sources_login_pins(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    pin = str(uuid.uuid4())
    async with app_session(tenant) as db:
        pinned = {**_POLICY, "connection_id": pin, "default_connection_id": pin}
        w = await _world(db, tenant, narrowing={"tools": {"github_mcp": pinned}})
        copy = await _copy(db, w)
        entry = copy.narrowing["tools"]["github_mcp"]
        assert "connection_id" not in entry and "default_connection_id" not in entry
        v1 = await db.get(m.AgentVersion, copy.current_version_id)
        assert v1 is not None
        assert "connection_id" not in v1.payload["narrowing"]["tools"]["github_mcp"]
        # No login of the source's: the copy binds only what the hire chose.
        access = await db.scalar(
            select(func.count())
            .select_from(m.AgentToolAccess)
            .where(m.AgentToolAccess.agent_id == copy.id)
        )
        assert access == 0


# -- Stage 2: own actions and record rules in a copy ---------------------------

_OWN_MATCH: dict[str, Any] = {"model": "sale.order", "method": "action_confirm"}
_OWN_ID = own_action_id("github_mcp", "call_method", _OWN_MATCH)
_OWN_ACTION = {
    "id": _OWN_ID,
    "label": "Confirm quotes",
    "connection": "github_mcp",
    "tool": "call_method",
    "match": _OWN_MATCH,
}
_CHECK_PATH = {
    "read_tool": "get_record",
    "from_call": {"model": "model", "record_id": "record_id"},
    "id_arg": "record_id",
    "call_guard": {"model": "account.move"},
    "response_id": "record.id",
    "field": "record.amount_total",
}


def _record_rule(rule_id: str) -> dict[str, Any]:
    return _rule(
        rule_id,
        {"connection": "github_mcp", "tool": "update_record"},
        "approval",
        conditions=[
            {
                "field": {"source": "record", "check_path": dict(_CHECK_PATH)},
                "type": "number",
                "op": "gt",
                "value": 1000,
                "then": "never",
            }
        ],
    )


async def test_a_copy_carries_its_own_actions_with_the_rules_on_them(
    app_session: AppSessionFactory,
) -> None:
    """A rule on an own action keeps that own action in the copy: without it
    the rule would dangle and floor every call of its tool."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        on_own = _rule(
            "u-own",
            {"connection": "github_mcp", "tool": "call_method", "own_action": _OWN_ID},
            "never",
        )
        w = await _world(
            db,
            tenant,
            guardrails={
                "schema_version": 1,
                "basic": "vorsichtig",
                "own_actions": [_OWN_ACTION],
                "rules": [on_own],
            },
        )
        report = HireReport()
        copy = await _copy(db, w, report=report)
        assert copy.guardrails.get("own_actions") == [_OWN_ACTION]
        assert _by_id(copy)["u-own"]["scope"]["own_action"] == _OWN_ID
        assert own_action_problems(parse_guardrails(copy.guardrails, strict=True)) == []
        assert report.dropped_rules == 0
        v1 = await db.get(m.AgentVersion, copy.current_version_id)
        assert v1 is not None and v1.payload["guardrails"] == copy.guardrails


async def test_a_rule_on_an_own_action_the_source_lacks_is_left_out(
    app_session: AppSessionFactory,
) -> None:
    """A source rule that already dangles is one a save would refuse
    (`unknown_own_action`): the copy leaves it out and counts it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dangling = _rule(
            "u-dangling",
            {"connection": "github_mcp", "tool": "call_method", "own_action": "oa_missing"},
            "auto",
        )
        keep = _rule("u-keep", {"connection": "github_mcp", "kind": "outward"}, "approval")
        w = await _rules_world(db, tenant, [dangling, keep])
        report = HireReport()
        copy = await _copy(db, w, report=report)
        rules = _by_id(copy)
        assert "u-dangling" not in rules and "u-keep" in rules
        assert not copy.guardrails.get("own_actions")
        assert report.dropped_rules == 1


async def test_a_copied_record_rule_keeps_its_check_path_and_starts_untested(
    app_session: AppSessionFactory,
) -> None:
    """The check path travels unchanged (it names a connection and tools, no
    login); the source's passing test does not: it was run with the source's
    login, so the copy's record rule needs its own."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        record = _record_rule("u-record")
        w = await _rules_world(db, tenant, [record])
        source_rule = parse_guardrails(w.source.guardrails, strict=False).rules[0]
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=w.source.id,
                rule_id="u-record",
                rule_hash=rule_hash(source_rule),
                check="checkable",
                detail={"how": "tested"},
            )
        )
        await db.flush()
        copy = await _copy(db, w)
        copied = _by_id(copy)["u-record"]
        assert copied["conditions"][0]["field"]["check_path"] == {**_CHECK_PATH, "fixed": {}}
        row = await db.scalar(
            select(m.AgentGuardrailRuleStatus).where(
                m.AgentGuardrailRuleStatus.agent_id == copy.id,
                m.AgentGuardrailRuleStatus.rule_id == "u-record",
            )
        )
        assert row is not None and row.check == "pending"
        assert row.effective_since is None
