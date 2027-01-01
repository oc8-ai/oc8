"""A restore does not bring back a standing permission that somebody took back since the
backup. On a new installation, where nobody is there yet, all of them come along."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterable

import pytest
from sqlalchemy import delete, select, update

from oc8 import models as m
from oc8.backup import service
from oc8.backup.archive import export_archive
from oc8.backup.reader import parse_archive
from oc8.backup.service import preview_restore, restore_from_archive
from oc8.db.base import Base
from tests.backup.test_restore_service import _kek, other_instance  # noqa: F401
from tests.conftest import AppSessionFactory

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_kek")]

#: Taken back by a mark, and by taking the row away.
_MARKED = (m.ToolAllowRule, m.DirectAccessGrant)
_DELETED = (
    m.ApiKey,
    m.DataBoardShare,
    m.DataAreaRelease,
    m.AgentDataRelease,
    m.WorldNote,
    m.KnowledgeGrant,
    m.ComponentGrant,
    m.CredentialDepartment,
    m.CredentialAgent,
)


async def _set_up(app_session: AppSessionFactory, tenant: uuid.UUID) -> tuple[uuid.UUID, bytes]:
    """Anna, who decides everywhere, with one permission of each kind."""
    anna = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:12]}", name="ACME", region="eu"))
        await db.flush()
        department = m.Department(tenant_id=tenant, name="Vertrieb")
        db.add(department)
        db.add(
            m.OrgMember(
                id=anna,
                tenant_id=tenant,
                subject=f"anna-{tenant}",
                subject_uuid=uuid.uuid4(),
                all_departments=True,
            )
        )
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name="Pia")
        db.add(agent)
        await db.flush()
        chat = m.ChatSession(tenant_id=tenant, agent_id=agent.id, member_id=anna)
        card = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=agent.id,
            action_type="tool_send",
            title="Send",
            payload={},
            status="approved",
        )
        board = m.DataBoard(tenant_id=tenant, department_id=department.id, title="B", spec={})
        kb = m.KnowledgeBase(tenant_id=tenant, name="K", embedding_model="e")
        login = m.Credential(
            tenant_id=tenant, name="Shop", credential_type="shop", all_departments=True
        )
        db.add_all([chat, card, board, kb, login])
        await db.flush()
        db.add_all(
            [
                m.DirectAccessGrant(
                    tenant_id=tenant,
                    chat_session_id=chat.id,
                    member_id=anna,
                    tool_key="mail",
                    approval_id=card.id,
                ),
                m.ApiKey(
                    tenant_id=tenant,
                    member_id=anna,
                    name="script",
                    token_hash=uuid.uuid4().hex,
                    token_prefix="oc8_ak_1",
                ),
                m.DataBoardShare(tenant_id=tenant, board_id=board.id, member_id=anna),
                m.DataAreaRelease(
                    tenant_id=tenant, department_id=department.id, tool_key="erp", area="sales"
                ),
                m.AgentDataRelease(
                    tenant_id=tenant,
                    agent_id=agent.id,
                    tool_key="erp",
                    area="all",
                    department_id=department.id,
                    audience="department",
                ),
                m.WorldNote(
                    tenant_id=tenant,
                    system_key="erp",
                    target="t",
                    entity="customer",
                    record_id="1",
                    text="Wants a new offer",
                    by_agent=False,
                    member_id=anna,
                    shared_from="mail",
                ),
                _rule(tenant, anna, agent.id),
                m.KnowledgeGrant(
                    tenant_id=tenant, kb_id=kb.id, grantee_type="agent", grantee_id=agent.id
                ),
                m.ComponentGrant(
                    tenant_id=tenant,
                    component_key="chart",
                    grantee_type="department",
                    grantee_id=department.id,
                ),
                m.CredentialDepartment(
                    tenant_id=tenant, credential_id=login.id, department_id=department.id
                ),
                m.CredentialAgent(tenant_id=tenant, credential_id=login.id, agent_id=agent.id),
                m.Trigger(
                    tenant_id=tenant,
                    agent_id=agent.id,
                    kind="webhook",
                    task_text="x",
                    webhook_token=uuid.uuid4().hex,
                    created_by_member_id=anna,
                    acts_for_creator=True,
                ),
            ]
        )
    async with app_session(tenant) as db:
        return anna, (await export_archive(db, tenant_id=tenant, passphrase=None))[1]


def _rule(tenant: uuid.UUID, member: uuid.UUID, agent: uuid.UUID) -> m.ToolAllowRule:
    return m.ToolAllowRule(
        tenant_id=tenant, member_id=member, agent_id=agent, tool_key="mail__send"
    )


async def _restore(app_session: AppSessionFactory, tenant: uuid.UUID, archive: bytes) -> int:
    async with app_session(tenant) as db:
        told = await preview_restore(db, tenant_id=tenant, archive_bytes=archive)
    async with app_session(tenant) as db:
        result = await restore_from_archive(
            db,
            tenant_id=tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
    assert told.permissions_left_out == result.permissions_left_out
    return result.permissions_left_out


async def _held(app_session: AppSessionFactory, tenant: uuid.UUID) -> set[str]:
    held: set[str] = set()
    async with app_session(tenant) as db:
        for marked in _MARKED:
            if (await db.scalars(select(marked.id).where(marked.revoked_at.is_(None)))).all():
                held.add(marked.__tablename__)
        for deleted in _DELETED:
            if (await db.scalars(select(deleted.id))).all():
                held.add(deleted.__tablename__)
        if (await db.scalars(select(m.OrgMember.all_departments))).one():
            held.add("everywhere")
        if (await db.scalars(select(m.Credential.all_departments))).one():
            held.add("login everywhere")
        if (await db.scalars(select(m.Trigger.acts_for_creator))).one():
            held.add("acting for its creator")
    return held


def _names(kinds: Iterable[type[Base]]) -> set[str]:
    return {kind.__tablename__ for kind in kinds}


ALL = _names((*_MARKED, *_DELETED)) | {
    "everywhere",
    "login everywhere",
    "acting for its creator",
}


async def _take_all_back(app_session: AppSessionFactory, tenant: uuid.UUID) -> None:
    async with app_session(tenant) as db:
        for marked in _MARKED:
            await db.execute(update(marked).values(revoked_at=dt.datetime.now(dt.UTC)))
        for deleted in _DELETED:
            await db.execute(delete(deleted))
        await db.execute(update(m.OrgMember).values(all_departments=False))
        await db.execute(update(m.Credential).values(all_departments=False))
        await db.execute(update(m.Trigger).values(acts_for_creator=False))


async def test_what_was_taken_back_stays_taken_back(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    await _take_all_back(app_session, tenant)
    assert await _restore(app_session, tenant, archive) == len(ALL)
    assert await _held(app_session, tenant) == set()


async def test_what_still_holds_comes_back(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    assert await _restore(app_session, tenant, archive) == 0
    assert await _held(app_session, tenant) == ALL


async def test_a_rule_given_again_since_holds(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    anna, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        old = (await db.scalars(select(m.ToolAllowRule))).one()
        old.revoked_at = dt.datetime.now(dt.UTC)
        await db.flush()
        db.add(_rule(tenant, anna, old.agent_id))
    assert await _restore(app_session, tenant, archive) == 0
    assert "tool_allow_rule" in await _held(app_session, tenant)


async def test_a_key_switched_off_does_not_open_again(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        await db.execute(update(m.ApiKey).values(enabled=False))
    assert await _restore(app_session, tenant, archive) == 1
    assert "api_key" not in await _held(app_session, tenant)


async def test_all_of_them_come_along_to_a_new_installation(
    app_session: AppSessionFactory,
    other_instance: AppSessionFactory,  # noqa: F811
) -> None:
    tenant, there = uuid.uuid4(), uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    await _take_all_back(app_session, tenant)
    async with other_instance(there) as db:
        db.add(m.Organization(id=there, slug=f"t-{there.hex[:12]}", name="Neu", region="eu"))
    assert await _restore(other_instance, there, archive) == 0
    assert await _held(other_instance, there) == ALL


async def test_the_preview_of_an_older_archive_says_that_it_cannot_be_restored(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its rows lack what this version asks them for."""
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)

    async def newer(_db: object) -> str:
        return "9999"

    read = parse_archive

    def older(data: bytes, *, current_revision: str, strict: bool = True):  # type: ignore[no-untyped-def]
        parsed, problems = read(data, current_revision=current_revision, strict=strict)
        for row in parsed.tables["world_note"]:
            del row["shared_from"]
        return parsed, problems

    monkeypatch.setattr(service, "current_alembic_revision", newer)
    monkeypatch.setattr(service, "parse_archive", older)
    async with app_session(tenant) as db:
        told = await preview_restore(db, tenant_id=tenant, archive_bytes=archive)
    assert any("9999" in problem for problem in told.problems)
    assert told.permissions_left_out == 0


async def test_a_key_that_has_run_out_since_does_not_open_again(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        await db.execute(
            update(m.ApiKey).values(expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=1))
        )
    assert await _restore(app_session, tenant, archive) == 1
    assert "api_key" not in await _held(app_session, tenant)


async def test_a_key_keeps_its_end_and_a_webhook_its_address_of_today(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    end = dt.datetime.now(dt.UTC) + dt.timedelta(days=1)
    origins = ["https://shop.example"]
    async with app_session(tenant) as db:
        await db.execute(update(m.ApiKey).values(expires_at=end, allowed_origins=origins))
        await db.execute(update(m.Trigger).values(webhook_token=f"new-{tenant}"))
    assert await _restore(app_session, tenant, archive) == 0
    async with app_session(tenant) as db:
        key = (await db.scalars(select(m.ApiKey))).one()
        assert (key.expires_at, key.allowed_origins) == (end, origins)
        assert (await db.scalars(select(m.Trigger.webhook_token))).one() == f"new-{tenant}"


async def test_a_trigger_somebody_took_over_does_not_act_for_either(
    app_session: AppSessionFactory,
) -> None:
    """Whoever it acts for now said so of what it does today, not of what it did then."""
    tenant = uuid.uuid4()
    anna, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        ben = m.OrgMember(tenant_id=tenant, subject="ben", subject_uuid=uuid.uuid4())
        db.add(ben)
        await db.flush()
        await db.execute(update(m.Trigger).values(created_by_member_id=ben.id))
    assert await _restore(app_session, tenant, archive) == 1
    async with app_session(tenant) as db:
        trigger = (await db.scalars(select(m.Trigger))).one()
        assert (trigger.created_by_member_id, trigger.acts_for_creator) == (anna, False)


@pytest.mark.parametrize("then", [False, True])
async def test_a_webhook_carries_messages_if_it_did_then_or_does_today(
    app_session: AppSessionFactory, then: bool
) -> None:
    tenant = uuid.uuid4()
    await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        await db.execute(update(m.Trigger).values(carries_messages=then))
    async with app_session(tenant) as db:
        _, archive = await export_archive(db, tenant_id=tenant, passphrase=None)
    async with app_session(tenant) as db:
        await db.execute(update(m.Trigger).values(carries_messages=not then))
    assert await _restore(app_session, tenant, archive) == 0
    async with app_session(tenant) as db:
        assert (await db.scalars(select(m.Trigger.carries_messages))).one()


async def test_a_deleted_knowledge_base_comes_back_with_who_may_read_it(
    app_session: AppSessionFactory,
) -> None:
    """Deleting one takes its grants along: nobody took them back."""
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        await db.execute(update(m.KnowledgeBase).values(deleted_at=dt.datetime.now(dt.UTC)))
        await db.execute(delete(m.KnowledgeGrant))
    assert await _restore(app_session, tenant, archive) == 0
    assert "knowledge_grant" in await _held(app_session, tenant)


@pytest.mark.parametrize("gone", [m.Agent, m.Department])
async def test_whoever_was_deleted_comes_back_with_their_logins_and_knowledge(
    app_session: AppSessionFactory, gone: type[m.Agent] | type[m.Department]
) -> None:
    """Their grants went with them: nobody took them back."""
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    grants = (m.CredentialAgent, m.KnowledgeGrant) if gone is m.Agent else (m.CredentialDepartment,)
    async with app_session(tenant) as db:
        for grant in grants:
            await db.execute(delete(grant))
        await db.execute(delete(gone))
    await _restore(app_session, tenant, archive)
    assert _names(grants) <= await _held(app_session, tenant)


@pytest.mark.parametrize("gone", [m.Agent, m.Department])
async def test_what_was_taken_from_one_archived_since_stays_taken_away(
    app_session: AppSessionFactory, gone: type[m.Agent] | type[m.Department]
) -> None:
    """Archiving leaves the grants where they are, so somebody took these back."""
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    grants = (m.CredentialAgent, m.KnowledgeGrant) if gone is m.Agent else (m.CredentialDepartment,)
    async with app_session(tenant) as db:
        for grant in grants:
            await db.execute(delete(grant))
        await db.execute(update(gone).values(deleted_at=dt.datetime.now(dt.UTC)))
    assert await _restore(app_session, tenant, archive) == len(grants)
    assert not _names(grants) & await _held(app_session, tenant)


async def test_a_login_and_knowledge_taken_from_an_agent_stay_taken_away(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _, archive = await _set_up(app_session, tenant)
    grants = (m.CredentialAgent, m.KnowledgeGrant, m.CredentialDepartment)
    async with app_session(tenant) as db:
        for grant in grants:
            await db.execute(delete(grant))
    assert await _restore(app_session, tenant, archive) == len(grants)
    assert not _names(grants) & await _held(app_session, tenant)
