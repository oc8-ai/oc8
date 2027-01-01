"""Table-set derivation, denylist, and FK dependency order (design doc §2.1,
§5.2.1)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from oc8.backup.given_up import ELSEWHERE, STANDING
from oc8.backup.tables import EXCLUDED_TABLES, dependency_order, exported_tables, table_by_name
from oc8.db.base import Base
from tests.conftest import AppSessionFactory

#: What a backup of a company carries.
EXPORTED = frozenset(
    {
        "activity_event",
        "agent",
        "agent_batch",
        "agent_batch_row",
        "agent_data_release",
        "agent_guardrail_legacy",
        "agent_guardrail_rule_status",
        "agent_rule_signal",
        "agent_rule_suggestion",
        "agent_run",
        "agent_test_case",
        "agent_test_result",
        "agent_test_suite_run",
        "agent_tool_access",
        "agent_version",
        "api_key",
        "approval_channel_binding",
        "approval_request",
        "budget",
        "capa",
        "capa_installation",
        "capa_version",
        "channel_poll_cursor",
        "chat_checkpoint",
        "chat_message",
        "chat_project",
        "chat_session",
        "clarification",
        "component_grant",
        "contract_binding",
        "conversation_messages",
        "copilot_member_skill",
        "copilot_member_skill_choice",
        "copilot_operation",
        "copilot_profile",
        "copilot_proposal",
        "credential",
        "credential_agent",
        "credential_department",
        "dashboard_preset",
        "data_area_release",
        "data_board",
        "data_board_batch",
        "data_board_record",
        "data_board_share",
        "data_board_spec_version",
        "data_source",
        "department",
        "direct_access_grant",
        "directory_hidden",
        "directory_person",
        "file_attachment",
        "flow",
        "flow_run",
        "flow_version",
        "guardrail_modify_legacy",
        "handoff",
        "handoff_type",
        "imported_skill_file",
        "ingestion_job",
        "integration",
        "kb_chunk",
        "kb_document_access",
        "knowledge_base",
        "knowledge_grant",
        "lost_system_name",
        "mcp_connection",
        "member_dashboard_layout",
        "member_notification_setting",
        "memory_record",
        "memory_store",
        "model_config",
        "model_cost_reconciliation",
        "oauth_connection",
        "org_member",
        "org_member_department",
        "permission",
        "provider_budget",
        "record_claim",
        "record_link",
        "responsibility",
        "role",
        "role_permission",
        "run_cancellation",
        "run_input",
        "run_message",
        "run_outcome",
        "run_state_transition",
        "second_factor",
        "skill",
        "skill_assignment",
        "skill_version",
        "task",
        "tool_allow_rule",
        "tool_invocation",
        "totp_credential",
        "trigger",
        "world_correction",
        "world_note",
    }
)
#: The company itself (its archive's manifest says what of it comes along), and prices that are
#: the same for all.
OF_NO_COMPANY = frozenset({"organization", "model_price"})


def test_excluded_tables_all_exist() -> None:
    """A renamed table breaks the build rather than silently re-entering the export."""
    known = set(Base.metadata.tables.keys())
    assert EXCLUDED_TABLES <= known


def test_exported_tables_excludes_the_denylist() -> None:
    exported = exported_tables()
    assert exported.isdisjoint(EXCLUDED_TABLES)
    assert "agent_run" in exported and "run_message" in exported and "task" in exported


def test_every_table_is_put_on_one_side() -> None:
    """The export takes a new table along by itself. Whoever adds one says here that it may:
    whoever makes a backup reads it, and it means something in another installation. Else it
    belongs in `EXCLUDED_TABLES`, with the reason."""
    assert exported_tables() == EXPORTED
    assert EXPORTED | EXCLUDED_TABLES | OF_NO_COMPANY == set(Base.metadata.tables)
    assert not OF_NO_COMPANY & (EXPORTED | EXCLUDED_TABLES)


#: Gives somebody access as well, and comes back as it was in the backup.
AS_IN_THE_BACKUP = {
    "role": "ruling O98: the result names who is back, and the docs say to check the roles",
    "role_permission": "what a role may",
    "permission": "what a role may",
    "org_member_department": "ruling O98: a seat, as the role",
    "agent": "what it may by itself is part of its settings, which a restore is for",
    "agent_version": "the same, as published",
    "agent_tool_access": "ruling O98: the login chosen for an agent",
    "department": "which systems it may use is part of its settings",
    "skill_assignment": "which skills a department has: instructions, no data",
    "contract_binding": "which department hands work to which, and whether somebody confirms it",
    "trigger": "ruling O98: one switched off runs again; what opens it and whether it acts for"
    " who made it are looked after",
    "capa_installation": "what the company has installed",
    "mcp_connection": "a system of the company; a blocked one stays blocked",
    "integration": "a system of the company",
    "model_config": "which models are offered in the chat",
    "kb_document_access": "copied from the connected system, and read again with it",
    "directory_hidden": "hides, and is added to: a restore shows nobody",
    "memory_store": "names whose notes they are",
    "chat_project": "`shared_with` is written by nobody yet; the project is its member's",
    "chat_session": "its member's; who may read it is not kept there",
}
#: Content, history, limits and views: nobody gets in by a row of these.
NO_ACCESS = frozenset(
    {
        "activity_event",
        "agent_batch",
        "agent_batch_row",
        "agent_guardrail_legacy",
        "agent_guardrail_rule_status",
        "agent_rule_signal",
        "agent_rule_suggestion",
        "agent_run",
        "agent_test_case",
        "agent_test_result",
        "agent_test_suite_run",
        "approval_request",
        "budget",
        "capa",
        "capa_version",
        "channel_poll_cursor",
        "chat_checkpoint",
        "chat_message",
        "clarification",
        "conversation_messages",
        "copilot_member_skill",
        "copilot_member_skill_choice",
        "copilot_operation",
        "copilot_profile",
        "copilot_proposal",
        "dashboard_preset",
        "data_board",
        "data_board_batch",
        "data_board_record",
        "data_board_spec_version",
        "data_source",
        "directory_person",
        "file_attachment",
        "flow",
        "flow_run",
        "flow_version",
        "guardrail_modify_legacy",
        "handoff",
        "handoff_type",
        "imported_skill_file",
        "ingestion_job",
        "kb_chunk",
        "knowledge_base",
        "lost_system_name",
        "member_dashboard_layout",
        "member_notification_setting",
        "memory_record",
        "model_cost_reconciliation",
        "provider_budget",
        "record_claim",
        "record_link",
        "responsibility",
        "run_cancellation",
        "run_input",
        "run_message",
        "run_outcome",
        "run_state_transition",
        "skill",
        "skill_version",
        "task",
        "tool_invocation",
        "world_correction",
    }
)


def test_every_table_that_gives_access_says_what_a_restore_does_with_it() -> None:
    """What somebody took back since the backup must not hold again. A new table that gives
    access goes into `STANDING`, or in here with the reason why it may come back."""
    sides = [set(STANDING), set(ELSEWHERE), set(AS_IN_THE_BACKUP), set(NO_ACCESS)]
    assert sorted(name for side in sides for name in side) == sorted(EXPORTED)


def test_board_shares_and_settings_export_but_the_inbox_does_not() -> None:
    exported = exported_tables()
    assert "data_board_share" in exported
    assert "member_notification_setting" in exported
    assert "member_notification" not in exported


def test_table_by_name_returns_a_real_table() -> None:
    table = table_by_name("agent")
    assert "tenant_id" in table.columns


async def test_dependency_order_places_role_before_role_permission_and_org_member(
    app_session: AppSessionFactory,
) -> None:
    tables = exported_tables()
    async with app_session(uuid.uuid4()) as s:
        order = await dependency_order(s, tables)
    assert order.index("role") < order.index("role_permission")
    assert order.index("role") < order.index("org_member")
    # every table exactly once
    assert sorted(order) == sorted(tables)


async def test_dependency_order_deletion_is_the_reverse(
    app_session: AppSessionFactory,
) -> None:
    tables = exported_tables()
    async with app_session(uuid.uuid4()) as s:
        order = await dependency_order(s, tables)
    reverse = list(reversed(order))
    assert reverse.index("role_permission") < reverse.index("role")


async def test_every_table_the_app_may_not_delete_is_excluded_from_the_export(
    app_session: AppSessionFactory,
) -> None:
    """A table the runtime role may not DELETE cannot take part in a restore.

    Restore replaces a company by deleting its rows and inserting the
    archive's. Against an undeletable table the best it could do is merge,
    leaving a company whose history is the union of two -- so
    immutable-by-grant must imply excluded.

    Asks POSTGRES, not the migrations. The first version of this test parsed
    migration 0001's `_IMMUTABLE_TABLES` tuple and was weaker than it claimed:
    migration 0028 had already revoked DELETE on `audit_chain_checkpoint`
    outside that tuple, so the "third immutable table" it promised to catch
    already existed and went unseen. A second version grepped the migrations
    and could not resolve the f-string variables they interpolate. The live
    grant is the only form that no future migration style can outflank.
    """
    async with app_session(uuid.uuid4()) as s:
        rows = (
            (
                await s.execute(
                    text(
                        "SELECT table_name FROM information_schema.table_privileges "
                        "WHERE grantee = 'oc8_app' AND privilege_type = 'DELETE' "
                        "AND table_schema = 'public'"
                    )
                )
            )
            .scalars()
            .all()
        )

    deletable = set(rows)
    assert deletable, "oc8_app may DELETE nothing at all -- the query has rotted"
    exported_but_undeletable = exported_tables() - deletable
    assert not exported_but_undeletable, (
        "tables the app may not DELETE, yet the restore would try to: "
        f"{sorted(exported_but_undeletable)}"
    )


_BOARD_TABLES = {"data_board", "data_board_spec_version", "data_board_batch", "data_board_record"}


def test_board_tables_are_exported() -> None:
    assert _BOARD_TABLES <= exported_tables()


async def test_dependency_order_puts_boards_before_records(
    app_session: AppSessionFactory,
) -> None:
    async with app_session(uuid.uuid4()) as s:
        order = await dependency_order(s, exported_tables())
    assert order.index("data_board") < order.index("data_board_batch")
    assert order.index("data_board_batch") < order.index("data_board_record")
    assert order.index("data_board") < order.index("data_board_spec_version")


async def test_dependency_order_puts_boards_members_and_departments_before_shares(
    app_session: AppSessionFactory,
) -> None:
    async with app_session(uuid.uuid4()) as s:
        order = await dependency_order(s, exported_tables())
    for parent in ("data_board", "org_member", "department"):
        assert order.index(parent) < order.index("data_board_share"), parent


async def test_that_the_directory_changed_over_is_the_organisations_own_and_not_exported(
    app_session: AppSessionFactory,
) -> None:
    """After a restore the list is another one again, and that is said anew."""
    changed = table_by_name("directory_changed_over")
    assert changed.name in EXCLUDED_TABLES
    here, there = uuid.uuid4(), uuid.uuid4()
    async with app_session(here) as s:
        await s.execute(insert(changed).values(tenant_id=here))
        assert (await s.execute(select(changed.c.changed_at))).scalar_one() is not None
    async with app_session(there) as s:
        assert (await s.execute(select(changed))).all() == []
    with pytest.raises(DBAPIError, match="row-level security"):
        async with app_session(there) as s:
            await s.execute(insert(changed).values(tenant_id=here))
    # One mark of an organisation, however often it changed.
    with pytest.raises(IntegrityError):
        async with app_session(here) as s:
            await s.execute(insert(changed).values(tenant_id=here))
