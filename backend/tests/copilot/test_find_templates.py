"""Copilot `find_templates`: in Agent mode, before proposing a new agent, the
Copilot looks for an existing agent or a capa template that already fits the
person's need -- their catalog, ranked by embeddings, at most three above the
threshold. No embeddings, no suggestion: the Copilot continues from scratch."""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.control_tools import offered_tools
from oc8.agent.engine import _authorize
from oc8.agents.versioning import publish_version
from oc8.auth.principal import Principal
from oc8.authz.pdp import Effect
from oc8.capas.lifecycle import enable_plugin
from oc8.capas.service import install_plugin
from oc8.chat.modes import AGENT, MODES, mode_refusal
from oc8.copilot import agent_match
from oc8.copilot.builder_tools import execute_builder_tool
from oc8.copilot.template_match import (
    PREFILTER_SIZE,
    TEMPLATE_MATCH_LIMIT,
    TEMPLATE_MATCH_THRESHOLD,
    matching_templates,
)
from oc8.modelrouter import EmbeddingUnavailable, NeutralTool, ToolCall
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import BuilderOffice, builder_office
from tests.guardrails.runtime_helpers import guardrails_for

NEED = "an agent that checks incoming supplier invoices"


def _vector(score: float) -> list[float]:
    """A unit vector whose cosine to the need's `[1, 0]` is `score`."""
    return [score, math.sqrt(max(0.0, 1.0 - score * score))]


class _Router:
    """The need is `[1, 0]`; a text naming a known label gets that label's
    score, anything else is orthogonal."""

    def __init__(self, scores: dict[str, float]) -> None:
        self.scores = scores
        self.calls: list[str] = []

    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        self.calls.append(text)
        if text == NEED:
            return [1.0, 0.0]
        for label, score in self.scores.items():
            if text.startswith(label + "\n"):
                return _vector(score)
        return _vector(0.0)

    async def embed_many(
        self, texts: list[str], model: str | None = None, **_: object
    ) -> list[list[float]]:
        return [await self.embed(text, model) for text in texts]


class _DownRouter:
    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        raise EmbeddingUnavailable("embedding service unreachable")

    async def embed_many(
        self, texts: list[str], model: str | None = None, **_: object
    ) -> list[list[float]]:
        return [await self.embed(text, model) for text in texts]


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    agent_match.clear_embedding_cache()
    yield
    agent_match.clear_embedding_cache()


def _route(monkeypatch: pytest.MonkeyPatch, router: Any) -> None:
    monkeypatch.setattr("oc8.copilot.agent_match.get_model_router", lambda: router)


def _template(name: str, *, label: str, summary: str) -> dict[str, Any]:
    return {
        "name": name,
        "label": label,
        "version": "1.0.0",
        "type": "agent_template",
        "trust": "first_party",
        "summary": summary,
        "agent_template": {"name": label, "mission": summary, "scope": "department"},
    }


async def _agent(
    db: AsyncSession, tenant: uuid.UUID, dept: uuid.UUID, name: str, mission: str, **fields: Any
) -> m.Agent:
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept,
        name=name,
        role_title=fields.pop("role_title", "Clerk"),
        mission=mission,
        **fields,
    )
    db.add(agent)
    await db.flush()
    db.add(m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=agent.id))
    await publish_version(db, agent, origin="system")
    return agent


async def _catalogue(db: AsyncSession, office: BuilderOffice) -> dict[str, Any]:
    """A shared agent the admin does not sit with, an installed capa template,
    two more fitting agents and an unrelated one."""
    tenant = office.tenant
    shared = await _agent(
        db,
        tenant,
        office.other_department_id,
        "Invoice inspector",
        "Checks incoming invoices against orders.",
        shared_as_template=True,
    )
    archivist = await _agent(
        db, tenant, office.department_id, "Invoice archivist", "Files invoices."
    )
    clerk = await _agent(db, tenant, office.department_id, "Invoice clerk", "Types invoices.")
    gardener = await _agent(db, tenant, office.department_id, "Gardener", "Waters the plants.")
    version = await install_plugin(
        db,
        tenant_id=tenant,
        manifest_data=_template(
            "tpl-invoices", label="Invoice checker", summary="Checks supplier invoices."
        ),
    )
    await enable_plugin(db, tenant_id=tenant, capa_id=version.capa_id, granted_permissions=[])
    await db.flush()
    return {
        "shared": shared,
        "archivist": archivist,
        "clerk": clerk,
        "gardener": gardener,
        "capa_id": version.capa_id,
    }


SCORES = {
    "Invoice inspector": 0.95,
    "Invoice checker": 0.9,
    "Invoice archivist": 0.8,
    "Invoice clerk": 0.7,
    "Gardener": 0.2,
}


def _principal(tenant: uuid.UUID, subject: str, role: str) -> Principal:
    return Principal(subject=subject, tenant_id=tenant, role=role)


async def _member(db: AsyncSession, member_id: uuid.UUID) -> m.OrgMember:
    member = await db.get(m.OrgMember, member_id)
    assert member is not None
    return member


async def _run(db: AsyncSession, office: BuilderOffice, **ctx: Any) -> tuple[m.AgentRun, m.Task]:
    seat = office.admin
    run = m.AgentRun(
        tenant_id=office.tenant,
        agent_id=office.assistant_id,
        source="chat",
        state="running",
        task_id=seat.task_id,
        context={
            "chat_session_id": str(seat.session_id),
            "door": "web",
            "originating_operator": seat.subject,
            "for_member": str(seat.member_id),
            "operator_role": "org_admin",
            "task": "Ich brauche jemanden, der Lieferantenrechnungen prüft",
            "chat_mode": "agent",
            **ctx,
        },
    )
    db.add(run)
    await db.flush()
    task = await db.get(m.Task, seat.task_id)
    assert task is not None
    return run, task


async def _find(db: AsyncSession, office: BuilderOffice, run: m.AgentRun, task: m.Task) -> Any:
    copilot = await db.get(m.Agent, office.assistant_id)
    assert copilot is not None
    return await execute_builder_tool(
        db,
        tenant_id=office.tenant,
        agent=copilot,
        task=task,
        tc=ToolCall(id="t", name="find_templates", arguments={"need": NEED}),
        run_id=run.id,
    )


def test_the_threshold_is_the_agent_match_threshold() -> None:
    assert TEMPLATE_MATCH_THRESHOLD == agent_match.MATCH_THRESHOLD
    assert TEMPLATE_MATCH_LIMIT == 3
    assert PREFILTER_SIZE == 40


@pytest.mark.asyncio
async def test_returns_best_above_threshold(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _Router(SCORES)
    _route(monkeypatch, router)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        world = await _catalogue(db, office)
        copilot = await db.get(m.Agent, office.assistant_id)
        assert copilot is not None
        matches = await matching_templates(
            db,
            principal=_principal(tenant, office.admin.subject, "org_admin"),
            member=await _member(db, office.admin.member_id),
            need=NEED,
            copilot=copilot,
        )
        assert [(t.item.kind, t.item.label) for t in matches] == [
            ("agent", "Invoice inspector"),
            ("capa_installed", "Invoice checker"),
            ("agent", "Invoice archivist"),
        ]
        assert [t.item.id for t in matches][:2] == [world["shared"].id, world["capa_id"]]
        assert all(t.score >= TEMPLATE_MATCH_THRESHOLD for t in matches)
        assert matches[0].score == pytest.approx(0.95)

        # Through the tool: the candidates wait on the run for the card.
        run, task = await _run(db, office)
        outcome = await _find(db, office, run, task)
        assert outcome is not None and not outcome.output.startswith("ERROR"), outcome.output
        assert "Invoice inspector" in outcome.output and "Gardener" not in outcome.output
        await db.refresh(run)
        stored = run.context["template_suggestion"]
        assert [c["label"] for c in stored] == [
            "Invoice inspector",
            "Invoice checker",
            "Invoice archivist",
        ]
        first = stored[0]
        assert first["id"] == str(world["shared"].id)
        assert first["kind"] == "agent"
        assert first["score"] == pytest.approx(0.95)
        assert {"roleTitle", "avatarSeed", "requiresInstall", "canInstall", "sharedBy"} <= set(
            first
        )
        # Agent texts are cached: a second search embeds only the need again.
        before = len(router.calls)
        await matching_templates(
            db,
            principal=_principal(tenant, office.admin.subject, "org_admin"),
            member=await _member(db, office.admin.member_id),
            need=NEED,
            copilot=copilot,
        )
        assert router.calls[before:] == [NEED]


@pytest.mark.asyncio
async def test_a_shared_agent_is_offered_to_a_member_who_cannot_see_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch, _Router(SCORES))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        world = await _catalogue(db, office)
        copilot = await db.get(m.Agent, office.assistant_id)
        assert copilot is not None
        matches = await matching_templates(
            db,
            principal=_principal(tenant, office.employee.subject, "member"),
            member=await _member(db, office.employee.member_id),
            need=NEED,
            copilot=copilot,
        )
        by_id = {t.item.id: t.item for t in matches}
        assert by_id[world["shared"].id].kind == "agent_shared"
        assert world["capa_id"] not in by_id, "installed department templates are admin-only"


@pytest.mark.asyncio
async def test_available_capa_only_with_plugin_view(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.api.v1 import capas as capas_api
    from oc8.capas.discovery import DiscoveredPlugin

    on_disk = DiscoveredPlugin(
        plugin_id="tpl-on-disk",
        path="/nowhere",
        manifest=_template("tpl-on-disk", label="Invoice auditor", summary="Audits invoices."),
        name="tpl-on-disk",
        version="1.0.0",
        type="agent_template",
        trust="first_party",
        summary="Audits invoices.",
        valid=True,
        error=None,
    )
    monkeypatch.setattr(capas_api, "discover_plugins", lambda: [on_disk])
    _route(monkeypatch, _Router({"tpl-on-disk": 0.99, "Invoice auditor": 0.99}))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        copilot = await db.get(m.Agent, office.assistant_id)
        assert copilot is not None
        employee = await matching_templates(
            db,
            principal=_principal(tenant, office.employee.subject, "member"),
            member=await _member(db, office.employee.member_id),
            need=NEED,
            copilot=copilot,
        )
        admin = await matching_templates(
            db,
            principal=_principal(tenant, office.admin.subject, "org_admin"),
            member=await _member(db, office.admin.member_id),
            need=NEED,
            copilot=copilot,
        )
    assert "capa_available" not in {t.item.kind for t in employee}
    assert [(t.item.kind, t.item.id) for t in admin] == [("capa_available", "tpl-on-disk")]


@pytest.mark.asyncio
async def test_no_embeddings_returns_empty(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch, _DownRouter())
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _catalogue(db, office)
        copilot = await db.get(m.Agent, office.assistant_id)
        assert copilot is not None
        matches = await matching_templates(
            db,
            principal=_principal(tenant, office.admin.subject, "org_admin"),
            member=await _member(db, office.admin.member_id),
            need=NEED,
            copilot=copilot,
        )
        assert matches == []
        run, task = await _run(db, office)
        outcome = await _find(db, office, run, task)
        assert outcome is not None and not outcome.output.startswith("ERROR"), outcome.output
        assert "from scratch" in outcome.output
        await db.refresh(run)
        assert not run.context.get("template_suggestion")


@pytest.mark.asyncio
async def test_find_templates_works_in_agent_mode_only(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch, _Router(SCORES))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _catalogue(db, office)
        run, task = await _run(db, office, chat_mode=None)
        outcome = await _find(db, office, run, task)
        assert outcome is not None and outcome.output.startswith("ERROR")
        await db.refresh(run)
        assert not run.context.get("template_suggestion")


def _copilot() -> m.Agent:
    return m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="Copilot",
        is_tenant_assistant=True,
        is_team_lead=True,
    )


def _names(tools: list[NeutralTool]) -> set[str]:
    return {t.name for t in tools}


COMMON: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}


def test_agent_mode_allows_find_templates() -> None:
    in_mode = _names(
        offered_tools(_copilot(), copilot_door="web", chat_mode=MODES["agent"], **COMMON)
    )
    assert "find_templates" in in_mode
    outside = _names(offered_tools(_copilot(), copilot_door="web", **COMMON))
    assert "find_templates" not in outside
    assert AGENT.permitted_writes == frozenset(
        {"ask_user", "propose_agent", "propose_board", "propose_solution"}
    )
    assert mode_refusal(AGENT, "find_templates", tool_scopes=None) is None
    decision = _authorize(
        _copilot(),
        ToolCall(id="c", name="find_templates", arguments={"need": NEED}),
        frame={"tools": {}},
        guardrails=guardrails_for({}),
        tier="write",
        input_schema=None,
        connection_key=None,
        tool_scopes=None,
        chat_mode=AGENT,
    )
    assert decision.effect is Effect.ALLOW


def test_mode_prompt_mentions_find_templates_before_propose_agent() -> None:
    text = AGENT.instruction
    assert "find_templates" in text
    assert text.index("find_templates") < text.index("propose_agent")


def _item(label: str, summary: str = "", kind: str = "agent") -> Any:
    from oc8.agents.template_catalog import CatalogItem

    return CatalogItem(
        kind=kind,  # type: ignore[arg-type]
        id=uuid.uuid4(),
        label=label,
        role_title="",
        summary=summary,
        avatar_seed=label,
        scope="department",
        department_name=None,
        shared_by=None,
        systems=[],
        has_triggers=False,
        knowledge_dropped=0,
        skills_dropped=0,
        requires_install=False,
        can_install=False,
    )


def test_the_prefilter_keeps_the_items_sharing_the_most_words() -> None:
    from oc8.copilot.template_match import _shortlist

    filler = [
        _item(f"Helper {i}", "Waters plants", kind="capa_available")
        for i in range(PREFILTER_SIZE + 5)
    ]
    fitting = _item("Invoice checker", "Checks incoming supplier invoices", kind="capa_available")
    shortlist = _shortlist([*filler, fitting], NEED)
    assert len(shortlist) == PREFILTER_SIZE
    assert shortlist[0] is fitting
    small = filler[:3]
    assert _shortlist(small, NEED) == small, "a short catalog is embedded whole"


def test_english_keywords_shortlist_an_english_capa_for_a_german_need() -> None:
    """A German need shares no words with an English capa text; the need's
    English key terms the Copilot adds (`keywords_en`) do."""
    from oc8.copilot.template_match import _shortlist

    german = "ein Agent, der eingehende Lieferantenrechnungen prüft"
    filler = [
        _item(f"Helper {i}", "Waters plants", kind="capa_available")
        for i in range(PREFILTER_SIZE + 5)
    ]
    fitting = _item("Invoice checker", "Checks incoming supplier invoices", kind="capa_available")
    catalog = [*filler, fitting]
    assert fitting not in _shortlist(catalog, german), "words alone miss it"
    assert fitting in _shortlist(catalog, german, "supplier invoice check")


def test_agents_are_always_shortlisted_up_to_their_cap() -> None:
    from oc8.copilot.template_match import AGENT_SHORTLIST_SIZE, _shortlist

    capas = [
        _item(f"Invoice helper {i}", "Checks incoming supplier invoices", kind="capa_installed")
        for i in range(PREFILTER_SIZE + 5)
    ]
    agents = [_item(f"Colleague {i}", "Waters plants") for i in range(3)]
    shortlist = _shortlist([*capas, *agents], NEED)
    assert all(agent in shortlist for agent in agents), "word overlap never pushes agents out"
    assert sum(1 for i in shortlist if i.kind == "capa_installed") == PREFILTER_SIZE
    many = [_item(f"Colleague {i}", "Waters plants") for i in range(AGENT_SHORTLIST_SIZE + 5)]
    fitting = _item("Invoice colleague", "Checks incoming supplier invoices")
    capped = _shortlist([*many, fitting], NEED)
    assert len(capped) == AGENT_SHORTLIST_SIZE and fitting in capped
