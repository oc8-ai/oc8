"""A person's own skill set for the Copilot (`oc8.copilot.member_skills`).

Organisation skills they switch on for themselves and skills they write reach
the Copilot in their own chats only. What they write is theirs: a colleague
cannot read or change it, and an admin sees the name and the owner.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.agent.harness.caps import ModelCaps
from oc8.agent.preamble import build_run_preamble
from oc8.auth import get_identity_provider
from oc8.copilot import member_skills as ms
from oc8.copilot.skills import set_copilot_skill
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.copilot.helpers import copilot_seat

pytestmark = pytest.mark.asyncio

API = "/api/v1/copilot/skills"


def _headers(tenant: uuid.UUID, subject: str, role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


def _client(app: object) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")  # type: ignore[arg-type]


async def _mode(db: Any, tenant: uuid.UUID, choice: str) -> None:
    """The organisation row with its personal-choice mode."""
    org = await db.get(m.Organization, tenant)
    if org is None:
        org = m.Organization(
            id=tenant,
            slug=f"t{tenant.hex[:6]}",
            name="T",
            tier="standard",
            region="eu",
            settings={},
        )
        db.add(org)
        await db.flush()
    await ms.set_personal_choice(db, tenant_id=tenant, choice=choice)  # type: ignore[arg-type]


async def _org_skill(
    db: Any, tenant: uuid.UUID, name: str, *, tools: list[Any] | None = None
) -> m.Skill:
    skill = m.Skill(
        id=uuid.uuid4(), tenant_id=tenant, name=name, description=f"{name}.", author="t"
    )
    db.add(skill)
    await db.flush()
    version = m.SkillVersion(
        id=uuid.uuid4(),
        tenant_id=tenant,
        skill_id=skill.id,
        semver="1.0.0",
        definition={
            "oc8_skill": 1,
            "id": f"sk-{name.lower()}",
            "version": "1.0.0",
            "instruction": f"{name} procedure.",
            "requires": {"tools": tools or [], "kbs": []},
            "guardrails": [],
        },
        artifact_hash=uuid.uuid4().bytes * 2,
    )
    db.add(version)
    await db.flush()
    skill.current_version_id = version.id
    await db.flush()
    return skill


async def _offered(db: Any, tenant: uuid.UUID, seat: Any) -> list[tuple[str, str]]:
    """What the Copilot offers in `seat`'s own chat: (skill name, instruction)."""
    cop = await get_or_create_assistant(db, tenant_id=tenant)
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=cop.id,
        source="chat",
        state="running",
        task_id=seat.task_id,
        context={
            "chat_session_id": str(seat.session_id),
            "for_member": str(seat.member_id),
            "door": "web",
        },
    )
    db.add(run)
    await db.flush()
    task = await db.get(m.Task, seat.task_id)
    pre = await build_run_preamble(
        db, agent=cop, tenant_id=tenant, task_text="x", frame={},
        model_locality="eu", caps=ModelCaps(), max_steps=10, task=task, run_id=run.id,
    )  # fmt: skip
    assert pre.skill_tool_names == {s.tool_name for s in pre.assigned_skills}
    assert len(pre.skill_tool_names) == len(pre.assigned_skills), "tool names must be unique"
    return [(s.name, s.definition.instruction) for s in pre.assigned_skills]


async def test_a_person_s_own_and_chosen_skills_reach_only_their_own_copilot_chat(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _mode(db, tenant, "all")
        lisa = await copilot_seat(db, tenant, "lisa@example.com")
        omar = await copilot_seat(db, tenant, "omar@example.com")
        everyone = await _org_skill(db, tenant, "Refunds")
        quotes = await _org_skill(db, tenant, "Quotes", tools=["odoo"])
        await _org_skill(db, tenant, "Unused")
        await set_copilot_skill(db, tenant_id=tenant, skill_id=everyone.id, enabled=True)

        own = await ms.create_own_skill(
            db,
            tenant_id=tenant,
            member_id=lisa.member_id,
            name="My offers",
            description="How I write offers.",
            instructions="Always open with the customer's goal.",
        )
        # Named like an organisation skill: both stay, under tool names of their own.
        await ms.create_own_skill(
            db, tenant_id=tenant, member_id=lisa.member_id,
            name="Quotes", description="", instructions="My own quote notes.",
        )  # fmt: skip
        assert await ms.choose_organisation_skill(
            db, tenant_id=tenant, member_id=lisa.member_id, skill_id=quotes.id, enabled=True
        )
        # Choosing what everyone has already must not offer it twice.
        await ms.choose_organisation_skill(
            db, tenant_id=tenant, member_id=lisa.member_id, skill_id=everyone.id, enabled=True
        )

        mine = await _offered(db, tenant, lisa)
        assert sorted(mine) == [
            ("My offers", "Always open with the customer's goal."),
            ("Quotes", "My own quote notes."),
            ("Quotes", "Quotes procedure."),
            ("Refunds", "Refunds procedure."),
        ]

        # A colleague's chat: only what the Copilot offers everyone.
        assert await _offered(db, tenant, omar) == [("Refunds", "Refunds procedure.")]

        # Switched off, the own skill is gone from the next turn.
        await ms.update_own_skill(db, own, enabled=False)
        assert "My offers" not in [name for name, _ in await _offered(db, tenant, lisa)]


async def test_no_member_behind_the_turn_means_nobody_s_personal_skills(
    app_session: AppSessionFactory,
) -> None:
    """A wake-up after a delegated sub-task runs on a task no chat opened."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        lisa = await copilot_seat(db, tenant, "lisa@example.com")
        await ms.create_own_skill(
            db, tenant_id=tenant, member_id=lisa.member_id,
            name="Mine", description="", instructions="Private.",
        )  # fmt: skip
        cop = await get_or_create_assistant(db, tenant_id=tenant)
        wake_task = m.Task(
            tenant_id=tenant, department_id=cop.department_id, title="wake",
            assigned_agent_id=cop.id,
        )  # fmt: skip
        db.add(wake_task)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant, agent_id=cop.id, source="chat", state="running",
            task_id=wake_task.id, context={"chat_session_id": str(lisa.session_id)},
        )  # fmt: skip
        db.add(run)
        await db.flush()
        pre = await build_run_preamble(
            db, agent=cop, tenant_id=tenant, task_text="x", frame={},
            model_locality="eu", caps=ModelCaps(), max_steps=10, task=wake_task, run_id=run.id,
        )  # fmt: skip
        assert pre.assigned_skills == []


async def test_the_api_serves_and_changes_only_the_caller_s_own_set(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _mode(db, tenant, "all")
        everyone = await _org_skill(db, tenant, "Refunds")
        quotes = await _org_skill(db, tenant, "Quotes", tools=["odoo"])
        await set_copilot_skill(db, tenant_id=tenant, skill_id=everyone.id, enabled=True)
        await db.commit()
    lisa, omar = _headers(tenant, "lisa"), _headers(tenant, "omar")

    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        first = await c.get(API, headers=lisa)
        assert first.status_code == 200, first.text
        assert [(s["name"], s["state"]) for s in first.json()["organisation"]] == [
            ("Quotes", "off"),
            ("Refunds", "everyone"),
        ]
        assert first.json()["own"] == [] and first.json()["maxOwn"] == ms.MAX_OWN_SKILLS

        chosen = await c.put(
            f"{API}/organisation/{quotes.id}", json={"enabled": True}, headers=lisa
        )
        quotes_row = next(s for s in chosen.json()["organisation"] if s["name"] == "Quotes")
        assert (quotes_row["state"], quotes_row["systems"]) == ("mine", ["odoo"])
        unknown = await c.put(
            f"{API}/organisation/{uuid.uuid4()}", json={"enabled": True}, headers=lisa
        )
        assert unknown.status_code == 404

        created = await c.post(
            f"{API}/own",
            json={"name": "  My   offers ", "description": "Offers.", "instructions": " Open. "},
            headers=lisa,
        )
        assert created.status_code == 201, created.text
        own = created.json()
        assert (own["name"], own["instructions"], own["enabled"]) == ("My offers", "Open.", True)

        again = await c.post(
            f"{API}/own", json={"name": "my offers", "instructions": "x"}, headers=lisa
        )
        assert again.status_code == 409 and again.json()["detail"]["error"] == "name_taken"
        for bad in (
            {"name": "", "instructions": "x"},
            {"name": "n" * 81, "instructions": "x"},
            {"name": "ok", "instructions": "   "},
            {"name": "ok", "instructions": "x" * 20_001},
            {"name": "ok", "instructions": "x", "description": "d" * 301},
        ):
            assert (await c.post(f"{API}/own", json=bad, headers=lisa)).status_code == 422

        # A colleague sees none of it, and cannot touch it by its id.
        theirs = (await c.get(API, headers=omar)).json()
        assert theirs["own"] == []
        assert next(s for s in theirs["organisation"] if s["name"] == "Quotes")["state"] == "off"
        url = f"{API}/own/{own['id']}"
        assert (await c.patch(url, json={"name": "Taken"}, headers=omar)).status_code == 404
        assert (await c.delete(url, headers=omar)).status_code == 404

        patched = await c.patch(
            url, json={"instructions": "Open with the goal.", "enabled": False}, headers=lisa
        )
        assert patched.status_code == 200, patched.text
        assert (patched.json()["instructions"], patched.json()["enabled"]) == (
            "Open with the goal.",
            False,
        )
        assert patched.json()["name"] == "My offers"

        # An admin: whose skill and its name, nothing of its text.
        owners = await c.get("/api/v1/settings/copilot/personal-skills", headers=omar)
        assert owners.status_code == 200, owners.text
        (row,) = owners.json()
        assert set(row) == {"memberId", "memberName", "name", "enabled"}
        assert (row["name"], row["enabled"]) == ("My offers", False)
        assert "Open with the goal" not in owners.text
        denied = await c.get(
            "/api/v1/settings/copilot/personal-skills", headers=_headers(tenant, "eve", "employee")
        )
        assert denied.status_code == 403

        assert (await c.delete(url, headers=lisa)).status_code == 204
        assert (await c.get(API, headers=lisa)).json()["own"] == []


async def test_a_person_keeps_a_limited_number_and_takes_them_along_when_they_leave(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.copilot.profile import offboard_member

    monkeypatch.setattr(ms, "MAX_OWN_SKILLS", 2)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _mode(db, tenant, "all")
        lisa = await copilot_seat(db, tenant, "lisa@example.com")
        skill = await _org_skill(db, tenant, "Quotes")
        for name in ("One", "Two"):
            await ms.create_own_skill(
                db, tenant_id=tenant, member_id=lisa.member_id,
                name=name, description="", instructions="x",
            )  # fmt: skip
        with pytest.raises(ms.MemberSkillError) as refused:
            await ms.create_own_skill(
                db, tenant_id=tenant, member_id=lisa.member_id,
                name="Three", description="", instructions="x",
            )  # fmt: skip
        assert refused.value.code == "too_many"
        await ms.choose_organisation_skill(
            db, tenant_id=tenant, member_id=lisa.member_id, skill_id=skill.id, enabled=True
        )

        await offboard_member(db, tenant_id=tenant, member_id=lisa.member_id)
        for model in (m.CopilotMemberSkill, m.CopilotMemberSkillChoice):
            left = (
                (await db.execute(select(model).where(model.tenant_id == tenant))).scalars().all()
            )
            assert left == []


async def test_by_default_a_person_chooses_only_among_the_skills_an_admin_released(
    app_session: AppSessionFactory,
) -> None:
    """Choosing a skill lets its text be read through the Copilot. Unless the
    organisation opens all of them, a skill nobody released is not offered,
    not named, not switched on -- and a release taken back ends the choice."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _mode(db, tenant, "released")
        lisa = await copilot_seat(db, tenant, "lisa@example.com")
        everyone = await _org_skill(db, tenant, "Refunds")
        open_one = await _org_skill(db, tenant, "Quotes")
        closed = await _org_skill(db, tenant, "Pricing rules")
        await set_copilot_skill(db, tenant_id=tenant, skill_id=everyone.id, enabled=True)
        assert await ms.personal_choice(db, tenant_id=tenant) == "released"
        assert await ms.release_skill(db, tenant_id=tenant, skill_id=open_one.id, released=True)

        async def names() -> list[tuple[str, str]]:
            rows = await ms.list_organisation_choices(
                db, tenant_id=tenant, member_id=lisa.member_id
            )
            return [(r.name, r.state) for r in rows]

        async def choose(skill: m.Skill) -> bool:
            return await ms.choose_organisation_skill(
                db, tenant_id=tenant, member_id=lisa.member_id, skill_id=skill.id, enabled=True
            )

        assert await names() == [("Quotes", "off"), ("Refunds", "everyone")]
        assert await choose(closed) is False
        assert await choose(open_one) is True
        assert [n for n, _ in await _offered(db, tenant, lisa)] == ["Refunds", "Quotes"]

        # Taken back: gone from the next turn and from the list.
        await ms.release_skill(db, tenant_id=tenant, skill_id=open_one.id, released=False)
        assert [n for n, _ in await _offered(db, tenant, lisa)] == ["Refunds"]
        assert await names() == [("Refunds", "everyone")]

        # Opened for all: everything may be chosen, and the earlier choice counts again.
        await ms.set_personal_choice(db, tenant_id=tenant, choice="all")
        assert await names() == [
            ("Pricing rules", "off"),
            ("Quotes", "mine"),
            ("Refunds", "everyone"),
        ]
        assert await choose(closed) is True
        # Tightened again: the release list was kept, nothing else leaks.
        await ms.set_personal_choice(db, tenant_id=tenant, choice="released")
        assert [n for n, _ in await _offered(db, tenant, lisa)] == ["Refunds"]
