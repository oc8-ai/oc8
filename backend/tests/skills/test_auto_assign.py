"""A capa skill marked `auto_assign` reaches every agent that can use it,
without an assignment: the capa is enabled in the tenant, the agent holds the
tools the skill requires, and the agent's runtime offers a shell. It is
computed whenever skills are loaded, never stored -- taking the tools away or
moving the agent in-process drops it on the next run -- and it is not held for
an owner's confirmation: it adds instructions, never rights. An explicit
assignment of the same skill with `enabled = false` keeps it off."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

# Loaded first: importing `oc8.skills.runtime` on its own runs into the
# `oc8.agent` package's import cycle.
import oc8.agent  # noqa: F401
from oc8 import models as m
from oc8.capas.claude_adapter import skill_from_md
from oc8.capas.manifest import ManifestError
from oc8.runtime.registry import (
    BUILTIN_IN_PROCESS_RUNTIME_REF,
    BUILTIN_ISOLATED_RUNTIME_REF,
)
from oc8.skills.runtime import auto_assigned_skills, load_assigned_skills
from tests.conftest import AppSessionFactory
from tests.departments.owned import owned_world

pytestmark = pytest.mark.asyncio

TOOL = "office_suite"
CAPA = "office_capa"
_RW: dict[str, Any] = {"enabled": True, "read": True, "modify": True}


def _definition(*, auto: bool, slug: str = "docx") -> dict[str, Any]:
    definition: dict[str, Any] = {
        "schema_version": 1,
        "slug": slug,
        "version": "1.0.0",
        "instruction": "Make the document.",
        "requires": {"tools": [TOOL], "kbs": []},
        "guardrails": [],
        "presentation": {},
        "reference_root": f"{CAPA}/skills/{slug}",
    }
    if auto:
        definition["auto_assign"] = True
    return definition


@dataclass(frozen=True)
class World:
    tenant: uuid.UUID
    department_id: uuid.UUID
    agent_id: uuid.UUID
    skill_id: uuid.UUID
    version_id: uuid.UUID


async def _capa_and_skill(
    db: Any,
    tenant: uuid.UUID,
    *,
    auto: bool = True,
    capa_status: str = "enabled",
    name: str = "Word documents",
    slug: str = "docx",
) -> tuple[uuid.UUID, uuid.UUID]:
    capa = await db.scalar(select(m.Capa).where(m.Capa.tenant_id == tenant, m.Capa.name == CAPA))
    if capa is None:
        row = m.Capa(tenant_id=tenant, name=CAPA, type="tool_pack", trust_level="first_party")
        db.add(row)
        await db.flush()
        db.add(m.CapaInstallation(tenant_id=tenant, capa_id=row.id, status=capa_status))
        await db.flush()
    skill = m.Skill(
        tenant_id=tenant,
        name=name,
        description="Word work.",
        origin="store",
        author=CAPA,
        trust_level="first_party",
    )
    db.add(skill)
    await db.flush()
    version = m.SkillVersion(
        tenant_id=tenant,
        skill_id=skill.id,
        semver="1.4.0",
        definition=_definition(auto=auto, slug=slug),
        artifact_hash=b"x" * 32,
    )
    db.add(version)
    await db.flush()
    skill.current_version_id = version.id
    skill.shipped_version_id = version.id
    await db.flush()
    return skill.id, version.id


async def _world(
    app_session: AppSessionFactory,
    *,
    tools: dict[str, Any] | None = None,
    runtime_ref: str | None = None,
    assistant: bool = False,
    auto: bool = True,
    capa_status: str = "enabled",
) -> World:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(
            tenant_id=tenant,
            name="Office",
            frame={"tools": {TOOL: _RW} if tools is None else tools},
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Writer",
            status="idle",
            narrowing={},
            definition={},
            presentation={},
            runtime_ref=runtime_ref,
            is_tenant_assistant=assistant,
        )
        db.add(agent)
        await db.flush()
        skill_id, version_id = await _capa_and_skill(db, tenant, auto=auto, capa_status=capa_status)
        return World(tenant, dept.id, agent.id, skill_id, version_id)


async def _loaded(app_session: AppSessionFactory, w: World) -> list[Any]:
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        return await load_assigned_skills(db, agent=agent, tenant_id=w.tenant)


async def _assign(
    app_session: AppSessionFactory,
    w: World,
    *,
    enabled: bool,
    scope: str = "agent",
) -> None:
    async with app_session(w.tenant) as db:
        db.add(
            m.SkillAssignment(
                tenant_id=w.tenant,
                agent_id=w.agent_id if scope == "agent" else None,
                department_id=w.department_id if scope == "department" else None,
                skill_version_id=w.version_id,
                enabled=enabled,
                overrides={},
            )
        )
        await db.flush()


@pytest.fixture(autouse=True)
def _isolation_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "agent_isolation", True, raising=False)


async def test_an_isolated_agent_holding_the_tools_gets_the_auto_skill(
    app_session: AppSessionFactory,
) -> None:
    for ref in (None, BUILTIN_ISOLATED_RUNTIME_REF):
        w = await _world(app_session, runtime_ref=ref)
        loaded = await _loaded(app_session, w)
        assert [(s.name, s.skill_version_id) for s in loaded] == [
            ("Word documents", w.version_id)
        ], ref
        async with app_session(w.tenant) as db:
            agent = await db.get(m.Agent, w.agent_id)
            assert agent is not None
            assert [s.skill_id for s in await auto_assigned_skills(db, agent=agent)] == [w.skill_id]


async def test_an_in_process_agent_does_not(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world(app_session, runtime_ref=BUILTIN_IN_PROCESS_RUNTIME_REF)
    assert await _loaded(app_session, w) == []

    # No runtime of its own, on a deployment that runs agents in-process.
    from oc8.config import get_settings

    w = await _world(app_session)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)
    assert await _loaded(app_session, w) == []


async def test_a_plugin_runtime_does_not(app_session: AppSessionFactory) -> None:
    """A runtime plugin brings its own tools; run_shell is the builtin
    isolated shell's, so the skill's scripts would have nothing to run in."""
    w = await _world(app_session, runtime_ref=str(uuid.uuid4()))
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        assert await auto_assigned_skills(db, agent=agent) == []


async def test_the_tenant_assistant_does_not(app_session: AppSessionFactory) -> None:
    for ref in (None, BUILTIN_ISOLATED_RUNTIME_REF):
        w = await _world(app_session, assistant=True, runtime_ref=ref)
        assert await _loaded(app_session, w) == [], ref


async def test_an_agent_without_the_tools_does_not(app_session: AppSessionFactory) -> None:
    w = await _world(app_session, tools={})
    assert await _loaded(app_session, w) == []

    # The tool is there but switched off for the agent.
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        agent.narrowing = {"tools": {TOOL: {"enabled": False}}}
    assert await _loaded(app_session, w) == []


async def test_a_disabled_capa_does_not_apply(app_session: AppSessionFactory) -> None:
    for status in ("installed", "disabled"):
        w = await _world(app_session, capa_status=status)
        assert await _loaded(app_session, w) == [], status


async def test_a_disabled_assignment_keeps_it_off(app_session: AppSessionFactory) -> None:
    for scope in ("agent", "department", "tenant"):
        w = await _world(app_session)
        await _assign(app_session, w, enabled=False, scope=scope)
        assert await _loaded(app_session, w) == [], scope


async def test_an_explicit_assignment_is_not_duplicated(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    await _assign(app_session, w, enabled=True)
    loaded = await _loaded(app_session, w)
    assert [s.tool_name for s in loaded] == ["skill_word_documents"]


async def test_a_skill_without_auto_assign_is_never_added(app_session: AppSessionFactory) -> None:
    w = await _world(app_session, auto=False)
    assert await _loaded(app_session, w) == []


async def test_auto_skills_skip_the_owner_hold(app_session: AppSessionFactory) -> None:
    """A department with an owner who never confirmed this skill: an
    assignment would wait for them, the auto skill does not."""
    w = await owned_world(app_session, tools={TOOL: _RW}, tool_key=TOOL)
    assert w.agent_id is not None
    async with app_session(w.tenant) as db:
        _skill_id, version_id = await _capa_and_skill(db, w.tenant)
        # A second, ordinary skill assigned to the agent: held, as before.
        _other, other_version = await _capa_and_skill(
            db, w.tenant, auto=False, name="Plain", slug="plain"
        )
        db.add(
            m.SkillAssignment(
                tenant_id=w.tenant,
                agent_id=w.agent_id,
                skill_version_id=other_version,
                enabled=True,
                overrides={},
            )
        )
        await db.flush()
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        loaded = await load_assigned_skills(db, agent=agent, tenant_id=w.tenant)
    assert [(s.name, s.skill_version_id) for s in loaded] == [("Word documents", version_id)]


async def test_the_isolated_run_seeds_the_auto_skills_files(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import types

    from oc8.runtime.isolated import _skill_tree

    folder = tmp_path / CAPA
    scripts = folder / "skills" / "docx" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "make.py").write_bytes(b"print('docx')\n")
    plugin = types.SimpleNamespace(valid=True, path=str(folder))
    monkeypatch.setattr("oc8.skills.files.find_plugin", lambda name: plugin)

    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.agent_id)
        assert agent is not None
        tree, paths = await _skill_tree(db, agent=agent, tenant_id=w.tenant)
    assert tree == {"docx/scripts/make.py": b"print('docx')\n"}
    assert paths == {str(w.version_id): "/skills/docx"}


def _skill_md(tmp_path: Path, value: str) -> Path:
    path = tmp_path / "SKILL.md"
    path.write_text(
        "---\nname: Word documents\ndescription: Word work.\n"
        f"auto_assign: {value}\n---\n\nMake the document.\n"
    )
    return path


def test_auto_assign_frontmatter_accepts_only_booleans(tmp_path: Path) -> None:
    assert skill_from_md(_skill_md(tmp_path, "true")).auto_assign is True
    assert skill_from_md(_skill_md(tmp_path, "false")).auto_assign is False
    for bad in ("yes", "1", "True!", "[true]"):
        with pytest.raises(ManifestError, match="auto_assign"):
            skill_from_md(_skill_md(tmp_path, bad))
    plain = tmp_path / "plain.md"
    plain.write_text("---\nname: Plain\ndescription: d\n---\n\nBody.\n")
    assert skill_from_md(plain).auto_assign is False


async def test_the_agent_skills_list_shows_and_switches_the_auto_skill(
    app_session: AppSessionFactory,
) -> None:
    """The agent's Skills tab: the auto skill is listed with its capa and no
    assignment; switching it off is an agent-scope assignment with
    `enabled = false` (audited), switching it on deletes that assignment."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.auth import get_identity_provider
    from oc8.main import create_app

    w = await _world(app_session)
    token = get_identity_provider().mint(tenant_id=w.tenant, subject="admin", role="org_admin")
    headers = {"Authorization": f"Bearer {token}"}
    url = f"/api/v1/agents/{w.agent_id}/skills"
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            listed = (await c.get(url, headers=headers)).json()
            assert [(r["id"], r["auto"], r["capa"], r["enabled"]) for r in listed] == [
                (None, True, CAPA, True)
            ]
            assert listed[0]["skillVersionId"] == str(w.version_id)

            off = await c.post(
                url, json={"skillVersionId": str(w.version_id), "enabled": False}, headers=headers
            )
            assert off.status_code == 201, off.text
            assert off.json() == {"status": "disabled"}
            assert await _loaded(app_session, w) == []
            listed = (await c.get(url, headers=headers)).json()
            assert [(r["auto"], r["capa"], r["enabled"]) for r in listed] == [(True, CAPA, False)]
            assignment_id = listed[0]["id"]
            assert assignment_id is not None

            on = await c.delete(f"{url}/{assignment_id}", headers=headers)
            assert on.status_code == 204, on.text
            assert [s.skill_id for s in await _loaded(app_session, w)] == [w.skill_id]
            listed = (await c.get(url, headers=headers)).json()
            assert [(r["id"], r["auto"], r["enabled"]) for r in listed] == [(None, True, True)]

    async with app_session(w.tenant) as db:
        actions = (
            (
                await db.execute(
                    select(m.AuditEvent.action).where(m.AuditEvent.tenant_id == w.tenant)
                )
            )
            .scalars()
            .all()
        )
    assert "skill.disabled" in actions
    assert "skill.unassigned" in actions
