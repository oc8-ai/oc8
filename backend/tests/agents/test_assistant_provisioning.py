# backend/tests/agents/test_assistant_provisioning.py
from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


async def test_first_call_creates_a_tenant_wide_team_lead(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        assert agent.is_team_lead is True
        assert agent.is_tenant_assistant is True
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        assert dept.tenant_id == tenant
        assert dept.team_lead_agent_id == agent.id


async def test_second_call_returns_the_same_row(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        first = await get_or_create_assistant(db, tenant_id=tenant)
        second = await get_or_create_assistant(db, tenant_id=tenant)
        assert first.id == second.id


async def test_each_tenant_gets_its_own_assistant(app_session: AppSessionFactory) -> None:
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant_a) as db:
        assistant_a = await get_or_create_assistant(db, tenant_id=tenant_a)
    async with app_session(tenant_b) as db:
        assistant_b = await get_or_create_assistant(db, tenant_id=tenant_b)
    assert assistant_a.id != assistant_b.id
    assert assistant_a.department_id != assistant_b.department_id


async def test_two_concurrent_first_calls_agree_on_one_assistant(
    app_session: AppSessionFactory,
) -> None:
    """Two tabs, two transactions, a tenant that has never had an Assistant.

    There are five concurrent first-call entrypoints for
    `get_or_create_assistant` (GET /assistant, the three /chat/sessions...
    routes via `_assistant_visible`, and Telegram's `bind_from_free_text`), and
    until migration 0082 this was a bare check-then-insert: both callers saw
    nothing, both created an Assistant AND a department, and every later lookup
    answered with whichever row the planner returned first.

    Shaped after `tests/authz/test_scope_resolution.py`'s own two-first-requests
    test: the second transaction is made to arrive while the first is still
    open, which is the only ordering that exercises the conflict at all.
    """
    tenant = uuid.uuid4()
    first_is_in = asyncio.Event()

    async def _first() -> uuid.UUID:
        async with app_session(tenant) as db:
            agent = await get_or_create_assistant(db, tenant_id=tenant)
            first_is_in.set()
            # Still uncommitted while the second call runs into it.
            await asyncio.sleep(0.2)
            return agent.id

    async def _second() -> uuid.UUID:
        await first_is_in.wait()
        async with app_session(tenant) as db:
            agent = await get_or_create_assistant(db, tenant_id=tenant)
            return agent.id

    one, two = await asyncio.wait_for(asyncio.gather(_first(), _second()), timeout=30)
    assert one == two, "two tabs provisioned two Assistants for one tenant"

    async with app_session(tenant) as db:
        agents = (
            (
                await db.execute(
                    select(m.Agent).where(
                        m.Agent.tenant_id == tenant,
                        m.Agent.is_tenant_assistant.is_(True),
                        m.Agent.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(agents) == 1
        # The loser's half-built Department went down with its savepoint.
        departments = (
            (
                await db.execute(
                    select(m.Department).where(
                        m.Department.tenant_id == tenant,
                        m.Department.kind == "assistant",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(departments) == 1


async def _model_config(db: AsyncSession, tenant: uuid.UUID, *, copilot: bool) -> m.ModelConfig:
    row = m.ModelConfig(
        tenant_id=tenant,
        provider="anthropic",
        model="claude-sonnet-4",
        used_by_copilot=copilot,
    )
    db.add(row)
    await db.flush()
    return row


async def test_the_assistant_follows_the_used_by_copilot_flag_after_creation(
    app_session: AppSessionFactory,
) -> None:
    """Settings -> Models moving the `used_by_copilot` flag must move the
    Assistant's model too.

    `_select_model_config` only ever ran on the creation path, and
    `get_or_create_assistant`'s early return skipped it for every later call --
    so an Assistant stayed pinned to whatever was flagged the moment it was
    first lazily provisioned, for ever, with no UI anywhere that could change
    it.
    """
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        first = await _model_config(db, tenant, copilot=True)
        second = await _model_config(db, tenant, copilot=False)
        first_id, second_id = first.id, second.id

        agent = await get_or_create_assistant(db, tenant_id=tenant)
        assert agent.model_config_id == first_id

        # The operator re-flags the other config in Settings -> Models.
        first.used_by_copilot = False
        second.used_by_copilot = True
        await db.flush()

        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.id == agent.id, "still the same Assistant, not a new one"
        assert again.model_config_id == second_id


async def test_an_existing_assistant_keeps_its_model_when_nothing_is_configured(
    app_session: AppSessionFactory,
) -> None:
    """A tenant with no usable ModelConfig at all must not have its Assistant's
    working pin cleared by the re-resolve -- `None` there means "no answer
    right now", not "unset it"."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        cfg = await _model_config(db, tenant, copilot=True)
        cfg_id = cfg.id
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        assert agent.model_config_id == cfg_id

        # Blank out the provider/model, which is what `_select_model_config`
        # filters on -- there is now no selectable config in the tenant.
        cfg.provider = ""
        cfg.model = ""
        await db.flush()

        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.model_config_id == cfg_id


async def test_existing_assistant_gets_the_current_mission(
    app_session: AppSessionFactory,
) -> None:
    from oc8.agent.assistant import _LEGACY_MISSIONS, _MISSION

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        # A pre-provenance Assistant: legacy text, no stored sha.
        agent.mission = _LEGACY_MISSIONS[0]
        agent.definition = {}
        await db.flush()
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.mission == _MISSION
        assert "responsibility_open" in _MISSION and "schedule_followup" in _MISSION


async def test_copilot_mission_suggests_a_dashboard_for_recurring_overviews() -> None:
    """The Copilot offers a dashboard on its own when someone wants the same
    figures again and again -- in one sentence outside Agent mode, as a
    proposal inside it."""
    from oc8.agent.assistant import _MISSION

    assert "dashboard" in _MISSION
    assert "recurring overview" in _MISSION
    assert "the same figures again" in _MISSION
    assert "over time" in _MISSION
    assert "offer the dashboard in one sentence and build nothing unasked" in _MISSION
    assert "propose_board" in _MISSION and "propose_agent" in _MISSION


async def test_copilot_mission_offers_a_dashboard_before_a_schedule() -> None:
    """Asked for a recurring overview outside Agent mode, the Copilot offered a
    trigger for an existing agent instead of a dashboard."""
    from oc8.agent.assistant import _MISSION

    assert "propose a dashboard FIRST" in _MISSION
    assert "simply create a schedule" in _MISSION
    assert "only if the person declines the dashboard" in _MISSION
    assert "/agent" in _MISSION and "enter_agent_mode" in _MISSION


async def test_an_assistant_on_the_first_dashboard_mission_gets_the_sharper_paragraph(
    app_session: AppSessionFactory,
) -> None:
    from oc8.agent.assistant import _LEGACY_MISSION_D70CC8C, _LEGACY_MISSIONS, _MISSION

    assert _LEGACY_MISSION_D70CC8C in _LEGACY_MISSIONS
    assert "propose_board" in _LEGACY_MISSION_D70CC8C and "ZUERST" not in _LEGACY_MISSION_D70CC8C
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        agent.mission = _LEGACY_MISSION_D70CC8C
        agent.definition = {}
        await db.flush()
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.mission == _MISSION


async def test_an_assistant_on_the_previous_mission_gets_the_dashboard_paragraph(
    app_session: AppSessionFactory,
) -> None:
    from oc8.agent.assistant import _LEGACY_MISSION_5CA1257, _MISSION

    previous = _LEGACY_MISSION_5CA1257
    assert "propose_board" not in previous
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        agent.mission = previous
        agent.definition = {}
        await db.flush()
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.mission == _MISSION


async def test_a_manual_mission_edit_survives_later_calls(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        agent.mission = "Custom admin mission"
        await db.flush()
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.mission == "Custom admin mission"


async def test_an_unedited_mission_follows_a_new_shipped_text(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agent import assistant as mod

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        version_before = agent.current_version_id
        monkeypatch.setattr(mod, "_MISSION", "A newer shipped mission")
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert again.mission == "A newer shipped mission"
        assert again.current_version_id != version_before
        # Now an admin edit is kept even though the shipped text moves again.
        again.mission = "Admin text"
        await db.flush()
        monkeypatch.setattr(mod, "_MISSION", "An even newer mission")
        kept = await get_or_create_assistant(db, tenant_id=tenant)
        assert kept.mission == "Admin text"


async def test_the_mission_sha_does_not_make_the_draft_dirty(
    app_session: AppSessionFactory,
) -> None:
    from oc8.agents.versioning import draft_status

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await get_or_create_assistant(db, tenant_id=tenant)
        assert "builtin_mission_sha" in (agent.definition or {})
        again = await get_or_create_assistant(db, tenant_id=tenant)
        assert not (await draft_status(db, again)).dirty


def test_mission_guides_the_rich_answer_components() -> None:
    """Agent-control spec §7: the Copilot reaches for the rich layouts when
    they help and stays prose otherwise, and uses what was attached with @."""
    from oc8.agent.assistant import _MISSION

    for key in ("render_component", "document", "status_cards", "stat_tiles", "tree", "callout"):
        assert key in _MISSION
    assert "a short answer stays a sentence" in _MISSION
    assert "points at something with @" in _MISSION
