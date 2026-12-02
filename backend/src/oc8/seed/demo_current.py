"""Demo showcase, current product: today's models, the team, the Copilot.

`demo_showcase` fills the pages the first ACME demo had (costs, statistics,
capas, flows, handoffs). This module brings the demo up to what the product
does now, so a walkthrough shows the real thing rather than a 2024 snapshot:

* the model list on current models, an "Auto" model with three tiers and the
  Copilot on it, and price rows for every model the usage below is billed on;
* optional live answers: with `OC8_DEMO_OPAAS_API_KEY` set the seed stores it
  as the tenant's oc8 AI credential, and the Auto tiers (and every agent on
  Auto, the Copilot included) really answer. Without it, the demo shows the
  seeded conversations and every model reads "key missing", as in any fresh
  install;
* a small team of people, so Users, the per-person cost chart and the
  Copilot have someone behind them;
* example Copilot chats (one pinned, one in a project, one with web sources,
  one with a diagram artifact, one with a table and a record card) for the
  demo admin.

Everything here runs only under `OC8_DEMO`, inside `_seed_acme`'s session,
and uses the same deterministic ids, so a reset re-creates the same demo.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.presentation import show_model
from oc8.config import get_settings
from oc8.modelrouter.auto_router import AUTO_MODEL, AUTO_PROVIDER
from oc8.modelrouter.registry import supports_reasoning_for


def _det(tenant_id: uuid.UUID, *parts: Any) -> uuid.UUID:
    # Late import: oc8.seed.__init__ calls into this module.
    from oc8.seed import det

    return det(tenant_id, *parts)


# --- models --------------------------------------------------------------

#: The first demo's model rows (by display name, which is their seed id) and
#: the current model each one shows instead.
MODEL_UPGRADES: dict[str, tuple[str, str, str]] = {
    "Claude 3.5 Sonnet": ("anthropic", "claude-sonnet-5-5", "Claude Sonnet 5.5"),
    "Claude 3.5 Haiku": ("anthropic", "claude-haiku-5-5", "Claude Haiku 5.5"),
    "GPT-4o": ("openai", "gpt-5", "GPT-5"),
    "GPT-4o mini": ("openai", "gpt-5-mini", "GPT-5 mini"),
}

OPAAS_PROVIDER = "opaas_ai"
OPAAS_CREDENTIAL_TYPE = "opaas_ai_api_key"

#: (seed key, model, display name, note) of the two oc8 AI models.
OPAAS_MODELS: tuple[tuple[str, str, str, str], ...] = (
    ("opaas-echo", "opaas-echo", "oc8 AI Echo", "Fast and low-cost. The everyday tier of Auto."),
    ("opaas-sierra", "opaas-sierra", "oc8 AI Sierra", "Stronger reasoning for harder tasks."),
)

#: Auto's tiers: tier -> seed key of the model it routes to.
AUTO_TIERS: dict[str, str] = {
    "fast": "opaas-echo",
    "balanced": "opaas-echo",
    "strong": "opaas-sierra",
}

#: Agents that keep a model of their own; every other agent runs on Auto.
PINNED_AGENT_MODELS: dict[str, str] = {
    "vera": "Claude 3.5 Sonnet",
    "fin": "Claude 3.5 Sonnet",
    "dex": "Claude 3.5 Sonnet",
    "data": "GPT-4o",
    "hera": "Llama 3.1 8B (local)",
    "doku": "Mistral Large",
}

#: USD per 1M tokens (in, out) for the models the demo usage is billed on.
#: Global rows, added only where no row for the pattern exists yet.
DEMO_PRICES: tuple[tuple[str, str, float, float], ...] = (
    ("anthropic", "claude-sonnet-5-5", 2.0, 10.0),
    ("anthropic", "claude-haiku-5-5", 0.10, 0.50),
    ("openai", "gpt-5-mini", 0.25, 2.0),
    ("openai", "gpt-5", 1.25, 10.0),
    # Also shipped by migration 0060; repeated because `oc8 seed --reset`
    # empties the price table along with everything else.
    ("openai_compatible", "mistrallarge", 2.0, 6.0),
    (OPAAS_PROVIDER, "opaas-echo", 0.20, 0.49),
    (OPAAS_PROVIDER, "opaas-sierra", 1.37, 4.30),
)


def _demo_prices() -> list[tuple[str, str, float, float]]:
    """`DEMO_PRICES` plus the local model at no cost, so its usage is not
    reported as unpriced."""
    return [*DEMO_PRICES, ("ollama", get_settings().default_model, 0.0, 0.0)]


def model_id(tenant_id: uuid.UUID, key: str) -> uuid.UUID:
    """A seeded model config's id: the first demo's by display name, the
    newer ones by their seed key."""
    return _det(tenant_id, "model", key)


def auto_model_id(tenant_id: uuid.UUID) -> uuid.UUID:
    return _det(tenant_id, "model", "auto")


async def _demo_credential(session: AsyncSession, *, tenant_id: uuid.UUID) -> uuid.UUID | None:
    """The oc8 AI key from the environment as a tenant credential, or None."""
    settings = get_settings()
    key = (settings.demo_opaas_api_key or "").strip()
    if not key:
        print("demo seed: no oc8 AI key (OC8_DEMO_OPAAS_API_KEY), models stay offline")
        return None
    from oc8.credentials.service import create_credential

    values: dict[str, Any] = {"api_key": key}
    base_url = (settings.demo_opaas_base_url or "").strip()
    if base_url:
        # Written as a host, as people often do: the credential wants a scheme.
        values["base_url"] = base_url if "://" in base_url else f"https://{base_url}"
    try:
        # A savepoint: a key that cannot be stored (no KEK, capa missing) must
        # not leave a credential row behind that has no secret.
        async with session.begin_nested():
            cred = await create_credential(
                session,
                tenant_id=tenant_id,
                name="oc8 AI (demo)",
                credential_type=OPAAS_CREDENTIAL_TYPE,
                field_values=values,
            )
    except Exception as err:  # the demo still works without live answers
        print(f"demo seed: oc8 AI key not stored, models stay offline: {err}")
        return None
    print("demo seed: oc8 AI key stored, Auto and the Copilot answer live")
    return cred.id


async def _add_missing_prices(session: AsyncSession) -> None:
    from oc8.metering.pricing import normalize_model

    existing = {
        (row.provider, normalize_model(row.model_pattern))
        for row in (await session.execute(select(m.ModelPrice))).scalars()
    }
    for provider, pattern, price_in, price_out in _demo_prices():
        if (provider, normalize_model(pattern)) in existing:
            continue
        session.add(
            m.ModelPrice(
                provider=provider,
                model_pattern=pattern,
                price_in_usd_per_1m=price_in,
                price_out_usd_per_1m=price_out,
                # Back-dated so the 30 days of seeded usage are priced too.
                effective_from=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
            )
        )


async def seed_demo_models(session: AsyncSession, *, tenant_id: uuid.UUID) -> None:
    """Current models, Auto with tiers, the Copilot on Auto, agents assigned."""
    if await session.get(m.ModelConfig, auto_model_id(tenant_id)) is not None:
        return

    for old_name, (provider, model, display) in MODEL_UPGRADES.items():
        cfg = await session.get(m.ModelConfig, model_id(tenant_id, old_name))
        if cfg is None:
            continue
        cfg.provider = provider
        cfg.model = model
        cfg.display_name = display
        cfg.supports_reasoning = supports_reasoning_for(provider, model)

    credential_id = await _demo_credential(session, tenant_id=tenant_id)
    health = {"status": "healthy" if credential_id else "unknown", "latency": "0.6s"}
    for key, model, display, note in OPAAS_MODELS:
        session.add(
            m.ModelConfig(
                id=model_id(tenant_id, key),
                tenant_id=tenant_id,
                provider=OPAAS_PROVIDER,
                model=model,
                locality="cloud",
                display_name=display,
                credential_id=credential_id,
                cost_meta={"cost_tier": "$", "note": note},
                health=health,
                supports_reasoning=supports_reasoning_for(OPAAS_PROVIDER, model),
            )
        )
    await session.flush()

    session.add(
        m.ModelConfig(
            id=auto_model_id(tenant_id),
            tenant_id=tenant_id,
            provider=AUTO_PROVIDER,
            model=AUTO_MODEL,
            locality="cloud",
            display_name="Auto",
            cost_meta={"note": "Picks the tier per task: fast for most, strong when it gets hard."},
            params={
                "tiers": {tier: str(model_id(tenant_id, key)) for tier, key in AUTO_TIERS.items()}
            },
            health={"status": "healthy"},
            used_by_copilot=True,
        )
    )
    await session.flush()

    from oc8.seed import AGENTS

    auto = await session.get(m.ModelConfig, auto_model_id(tenant_id))
    for row in AGENTS:
        slug = row[0]
        agent = await session.get(m.Agent, _det(tenant_id, "agent", slug))
        if agent is None:
            continue
        pinned = PINNED_AGENT_MODELS.get(slug)
        cfg = await session.get(m.ModelConfig, model_id(tenant_id, pinned)) if pinned else auto
        agent.model_config_id = cfg.id if cfg is not None else None
        show_model(agent, cfg)

    await _add_missing_prices(session)
    await session.flush()


def answering_model(tenant_id: uuid.UUID, agent_slug: str) -> tuple[str, str]:
    """(provider, model) an agent's usage is recorded on: its pinned model,
    or the Auto tier that answered (mostly the fast one)."""
    pinned = PINNED_AGENT_MODELS.get(agent_slug)
    if pinned in MODEL_UPGRADES:
        provider, model, _ = MODEL_UPGRADES[pinned]
        return provider, model
    if pinned == "Mistral Large":
        return "openai_compatible", "mistral-large"
    if pinned is not None:
        return "ollama", get_settings().default_model
    return OPAAS_PROVIDER, "opaas-echo"


# --- team ----------------------------------------------------------------

#: (key, display name, email, tenant role, department seats).
TEAM: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
    ("lena", "Lena Hoffmann", "lena.hoffmann@acme.example", "dept_manager", ("vertrieb",)),
    ("jonas", "Jonas Weber", "jonas.weber@acme.example", "dept_manager", ("entwicklung",)),
    ("mia", "Mia Schulz", "mia.schulz@acme.example", "operator", ("marketing",)),
    ("tobias", "Tobias Klein", "tobias.klein@acme.example", "operator", ("buchhaltung",)),
    ("sara", "Sara Yilmaz", "sara.yilmaz@acme.example", "operator", ("support", "hr")),
    ("paul", "Paul Fischer", "paul.fischer@acme.example", "auditor", ()),
)


def owner_member_id(tenant_id: uuid.UUID) -> uuid.UUID:
    """The demo admin: who the Copilot chats belong to."""
    return _det(tenant_id, "member", "demo-admin")


def team_member_id(tenant_id: uuid.UUID, key: str) -> uuid.UUID:
    return _det(tenant_id, "member", "team", key)


async def seed_demo_team(session: AsyncSession, *, tenant_id: uuid.UUID) -> None:
    """A few colleagues with seats, so the people pages are not one person."""
    if await session.get(m.OrgMember, team_member_id(tenant_id, TEAM[0][0])) is not None:
        return
    for key, name, email, role, depts in TEAM:
        member_id = team_member_id(tenant_id, key)
        session.add(
            m.OrgMember(
                id=member_id,
                tenant_id=tenant_id,
                subject=email,
                email=email,
                subject_uuid=uuid.uuid5(uuid.NAMESPACE_URL, f"oc8:demo:{email}"),
                display_name=name,
                all_departments=not depts,
                role_id=_det(tenant_id, "role", role),
                onboarding_status="completed",
            )
        )
        for dept in depts:
            session.add(
                m.OrgMemberDepartment(
                    id=_det(tenant_id, "seat", key, dept),
                    tenant_id=tenant_id,
                    member_id=member_id,
                    department_id=_det(tenant_id, "dept", dept),
                    seat_role="dept_approver" if role == "dept_manager" else "dept_viewer",
                )
            )
    await session.flush()


def usage_members(tenant_id: uuid.UUID) -> list[uuid.UUID]:
    """Everyone the per-person usage is spread over."""
    return [owner_member_id(tenant_id)] + [team_member_id(tenant_id, row[0]) for row in TEAM]


def spread(*parts: Any) -> int:
    """A stable pseudo-random number in [0, 1000) for the same inputs."""
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).digest()
    return int.from_bytes(digest[:4], "big") % 1000


# --- Copilot chats -------------------------------------------------------

_PIPELINE_TABLE = {
    "component_key": "data_table",
    "props": {
        "title": "Open deals closing this month",
        "caption": "From HubSpot, as of this morning",
        "columns": [
            {"key": "deal", "label": "Deal"},
            {"key": "stage", "label": "Stage"},
            {"key": "value", "label": "Value"},
            {"key": "owner", "label": "Owner"},
        ],
        "rows": [
            {
                "deal": "Nordwind Logistics",
                "stage": "Negotiation",
                "value": "48,000 EUR",
                "owner": "Lena",
            },
            {
                "deal": "Brauhaus Kessler",
                "stage": "Proposal sent",
                "value": "22,500 EUR",
                "owner": "Vera",
            },
            {
                "deal": "Medicare Süd",
                "stage": "Contract review",
                "value": "61,200 EUR",
                "owner": "Lena",
            },
            {"deal": "Atelier Grün", "stage": "Qualified", "value": "9,800 EUR", "owner": "Nina"},
        ],
    },
}

_APPROVAL_CARD = {
    "component_key": "record_card",
    "props": {
        "title": "Discount for Nordwind Logistics",
        "subtitle": "Vera asks for your approval",
        "fields": [
            {"label": "Discount", "value": "12 % (limit without approval: 10 %)"},
            {"label": "Deal value", "value": "48,000 EUR"},
            {"label": "Why", "value": "Three-year term, signs this week"},
        ],
        "link_url": "/workspace",
        "link_label": "Open in My work",
    },
}

_SOURCES = {
    "type": "sources",
    "items": [
        {
            "n": 1,
            "url": "https://www.example.com/pricing/onboarding",
            "kind": "web",
            "title": "Onboarding packages and prices",
            "favicon": None,
            "snippet": "Guided onboarding from 1,500 EUR, included in the Enterprise plan.",
        },
        {
            "n": 2,
            "url": "https://www.example.org/blog/saas-onboarding-fees-2026",
            "kind": "web",
            "title": "What SaaS vendors charge for onboarding in 2026",
            "favicon": None,
            "snippet": "Most mid-market vendors charge a one-off fee between 1,000 and 5,000 EUR.",
        },
        {
            "n": 3,
            "url": "https://www.example.net/services/implementation",
            "kind": "web",
            "title": "Implementation services",
            "favicon": None,
            "snippet": "Fixed-price implementation in 4 weeks, 3,900 EUR.",
        },
    ],
}

_FLOW_DIAGRAM = """Here is the quote-to-cash flow as it runs today:

```mermaid
flowchart LR
    A[Lead qualified<br/>Nina] --> B[Quote drafted<br/>Vera]
    B --> C{Discount over 10 %?}
    C -- yes --> D[Approval<br/>Head of Sales]
    C -- no --> E[Quote sent]
    D --> E
    E --> F[Order won]
    F --> G[Project kickoff<br/>Engineering]
    F --> H[Invoice created<br/>Fin]
    H --> I[Payment received]
```

The only human step is the discount approval. Everything else hands over
between the agents on its own, and you can follow each handoff under
**Handoffs**."""

_WELCOME_MAIL = """Here is a draft. I kept it short and left the start date as a placeholder:

**Subject:** Welcome to ACME, Jana!

Hi Jana,

we are glad you are joining the Marketing team on **[start date]**. A few
things for your first week:

- **Monday, 9:00**: coffee with Mia, who shows you around
- **Laptop and accounts:** ready at the front desk
- **Onboarding buddy:** Tim, our content editor, answers every question

See you soon!
Mia

Shall I send it from Mia's mailbox once you have the date? It will wait for
her approval before it goes out."""

#: (key, title, pinned, project, hours ago, turns). A turn is
#: (user text, assistant text, parts, rendered components).
CHATS: tuple[tuple[str, str, bool, str | None, int, tuple[tuple[str, str, Any, Any], ...]], ...] = (
    (
        "pipeline",
        "Pipeline review for this week",
        True,
        None,
        3,
        (
            (
                "Give me a quick overview of the sales pipeline for this week.",
                "Four deals are set to close this month, worth **141,500 EUR** together. "
                "Medicare Süd is the largest and is in contract review; Nordwind Logistics "
                "is waiting on a discount decision from you.",
                None,
                [_PIPELINE_TABLE],
            ),
            (
                "What is waiting for me on Nordwind?",
                "Vera asks to give Nordwind a 12 % discount. That is above the 10 % she may "
                "grant on her own, so it needs your approval:",
                [{"type": "suggestions", "options": ["Approve 12 %", "Offer 10 % instead"]}],
                [_APPROVAL_CARD],
            ),
        ),
    ),
    (
        "competitors",
        "What do others charge for onboarding?",
        False,
        None,
        26,
        (
            (
                "What do comparable vendors charge for onboarding? Search the web.",
                "Most vendors charge a one-off fee for guided onboarding:\n\n"
                "- **Packages from 1,500 EUR**, often included in the top plan [1]\n"
                "- **1,000 to 5,000 EUR** is the usual range in the mid-market [2]\n"
                "- **Fixed-price implementation** around 3,900 EUR for four weeks [3]\n\n"
                "Our 2,400 EUR sits in the middle. A fixed price with a clear scope, as the "
                "third vendor offers, could make it easier to sell.",
                [_SOURCES],
                None,
            ),
        ),
    ),
    (
        "flow",
        "Quote-to-cash as a diagram",
        False,
        None,
        50,
        (
            (
                "Draw me how a quote turns into an invoice here.",
                _FLOW_DIAGRAM,
                None,
                None,
            ),
        ),
    ),
    (
        "welcome",
        "Welcome mail for the new hire",
        False,
        "hiring",
        74,
        (
            (
                "Write a short welcome mail for Jana, who starts in Marketing.",
                _WELCOME_MAIL,
                None,
                None,
            ),
        ),
    ),
)

#: (key, name, instructions) of the Copilot projects.
PROJECTS: tuple[tuple[str, str, str], ...] = (
    (
        "hiring",
        "Q1 hiring",
        "Everything about the three hires in Q1. Keep mails short and friendly, "
        "and always leave dates as placeholders until HR confirms them.",
    ),
)


async def seed_demo_copilot(session: AsyncSession, *, tenant_id: uuid.UUID) -> None:
    """Example conversations in the demo admin's Copilot."""
    owner = owner_member_id(tenant_id)
    if await session.get(m.OrgMember, owner) is None:
        return
    first = _det(tenant_id, "chat", CHATS[0][0])
    if await session.get(m.ChatSession, first) is not None:
        return

    from oc8.agent.assistant import get_or_create_assistant
    from oc8.copilot.profile import get_or_create_profile

    assistant = await get_or_create_assistant(session, tenant_id=tenant_id)
    await get_or_create_profile(session, tenant_id=tenant_id, member_id=owner)

    for key, name, instructions in PROJECTS:
        session.add(
            m.ChatProject(
                id=_det(tenant_id, "chat-project", key),
                tenant_id=tenant_id,
                owner_member_id=owner,
                name=name,
                instructions=instructions,
            )
        )
    await session.flush()

    now = dt.datetime.now(tz=dt.UTC)
    for key, title, pinned, project, hours_ago, turns in CHATS:
        session_id = _det(tenant_id, "chat", key)
        started = now - dt.timedelta(hours=hours_ago)
        chat = m.ChatSession(
            id=session_id,
            tenant_id=tenant_id,
            agent_id=assistant.id,
            member_id=owner,
            title=title,
            title_source="auto",
            pinned=pinned,
            project_id=_det(tenant_id, "chat-project", project) if project else None,
            created_at=started,
            updated_at=started,
        )
        session.add(chat)
        parent: uuid.UUID | None = None
        at = started
        for i, (question, answer, parts, components) in enumerate(turns):
            question_id = _det(tenant_id, "chat-msg", key, i, "user")
            answer_id = _det(tenant_id, "chat-msg", key, i, "assistant")
            session.add(
                m.ChatMessage(
                    id=question_id,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    role="user",
                    content=question,
                    author_member_id=owner,
                    parent_id=parent,
                    created_at=at,
                    updated_at=at,
                )
            )
            at += dt.timedelta(seconds=14)
            session.add(
                m.ChatMessage(
                    id=answer_id,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    role="assistant",
                    content=answer,
                    parts=list(parts) if parts else None,
                    rendered_components=list(components or []),
                    reply_to_id=question_id,
                    parent_id=question_id,
                    created_at=at,
                    updated_at=at,
                )
            )
            parent = answer_id
            at += dt.timedelta(minutes=3)
        chat.current_leaf_id = parent
        chat.last_message_at = at
    await session.flush()
