"""The demo seed shows the current product: models, Auto, team, Copilot chats."""

from __future__ import annotations

import base64
import uuid
from itertools import pairwise
from pathlib import Path

import pytest
from sqlalchemy import func, select

from oc8 import models as m
from oc8.config import Settings

CAPAS = Path(__file__).resolve().parents[3] / "capas"


def _demo(monkeypatch: pytest.MonkeyPatch, **extra: str) -> uuid.UUID:
    values: dict[str, str] = {
        "demo_password": "walkthrough1",
        "capas_path": str(CAPAS),
        "secret_kek": base64.b64encode(bytes(range(32))).decode(),
        **extra,
    }
    settings = Settings(demo=True, _env_file=None, **values)
    for target in (
        "oc8.seed.get_settings",
        "oc8.seed.demo_current.get_settings",
        "oc8.capas.discovery.get_settings",
        "oc8.secrets.keyprovider.get_settings",
    ):
        monkeypatch.setattr(target, lambda: settings)
    tid = uuid.uuid4()
    monkeypatch.setattr("oc8.seed.ACME_TENANT_ID", tid)
    return tid


async def _count(session, model, *where) -> int:
    stmt = select(func.count()).select_from(model).where(*where)
    return (await session.execute(stmt)).scalar_one()


@pytest.mark.asyncio
async def test_models_are_current_and_the_copilot_runs_on_auto(
    app_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.seed import _seed_acme, det
    from oc8.seed.demo_current import AUTO_TIERS, auto_model_id, model_id

    tid = _demo(monkeypatch)
    async with app_session(tid) as session:
        await _seed_acme(session)

        sonnet = await session.get(m.ModelConfig, model_id(tid, "Claude 3.5 Sonnet"))
        assert (sonnet.provider, sonnet.model) == ("anthropic", "claude-sonnet-5-5")
        assert sonnet.display_name == "Claude Sonnet 5.5"

        auto = await session.get(m.ModelConfig, auto_model_id(tid))
        assert auto.used_by_copilot is True
        assert auto.params["tiers"] == {
            tier: str(model_id(tid, key)) for tier, key in AUTO_TIERS.items()
        }
        assert await _count(session, m.ModelConfig, m.ModelConfig.used_by_copilot.is_(True)) == 1

        vera = await session.get(m.Agent, det(tid, "agent", "vera"))
        echo = await session.get(m.Agent, det(tid, "agent", "echo"))
        assert vera.model_config_id == sonnet.id
        assert vera.presentation["llm"] == "Claude Sonnet 5.5"
        assert echo.model_config_id == auto.id
        assert echo.presentation["llm"] == "Auto"

        # Without a key nothing is stored and the oc8 AI models stay unbound.
        echo_model = await session.get(m.ModelConfig, model_id(tid, "opaas-echo"))
        assert echo_model.credential_id is None
        assert await _count(session, m.Credential, m.Credential.tenant_id == tid) == 0

        org = await session.get(m.Organization, tid)
        assert org.onboarding_status == "completed"


@pytest.mark.asyncio
async def test_every_model_the_usage_is_billed_on_has_a_price(
    app_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.metering.pricing import active_price_rows, price_as_of
    from oc8.seed import _seed_acme

    tid = _demo(monkeypatch)
    async with app_session(tid) as session:
        await _seed_acme(session)
        used = (
            await session.execute(
                select(m.TokenUsageRecord.provider, m.TokenUsageRecord.model)
                .where(m.TokenUsageRecord.tenant_id == tid)
                .distinct()
            )
        ).all()
        latest = (
            await session.execute(
                select(func.max(m.TokenUsageRecord.ts)).where(m.TokenUsageRecord.tenant_id == tid)
            )
        ).scalar_one()
        rows = await active_price_rows(session, as_of=latest)

    assert len(used) >= 5
    unpriced = [pair for pair in used if price_as_of(rows, pair[0], pair[1], latest) is None]
    assert unpriced == []


@pytest.mark.asyncio
async def test_usage_is_spread_over_people_and_some_of_it_after_hours(
    app_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.seed import _seed_acme
    from oc8.seed.demo_current import TEAM, usage_members

    tid = _demo(monkeypatch)
    async with app_session(tid) as session:
        await _seed_acme(session)
        assert await _count(session, m.OrgMember, m.OrgMember.tenant_id == tid) == len(TEAM)
        people = (
            (
                await session.execute(
                    select(m.TokenUsageRecord.member_id)
                    .where(
                        m.TokenUsageRecord.tenant_id == tid,
                        m.TokenUsageRecord.member_id.is_not(None),
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
        evening = await _count(
            session,
            m.TokenUsageRecord,
            m.TokenUsageRecord.tenant_id == tid,
            func.extract("hour", m.TokenUsageRecord.ts) >= 20,
        )
        nobody = await _count(
            session,
            m.TokenUsageRecord,
            m.TokenUsageRecord.tenant_id == tid,
            m.TokenUsageRecord.member_id.is_(None),
        )

    assert set(people) == set(usage_members(tid))
    assert evening > 0
    assert nobody > 0  # autonomous runs are made for nobody


@pytest.mark.asyncio
async def test_the_demo_admin_finds_example_chats_in_the_copilot(
    app_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.seed import _seed_acme, _seed_demo_admin
    from oc8.seed.demo_current import CHATS, owner_member_id, seed_demo_copilot

    tid = _demo(monkeypatch)
    async with app_session(tid) as session:
        await _seed_acme(session)
        # Before the admin exists there is nobody to own them.
        await seed_demo_copilot(session, tenant_id=tid)
        assert await _count(session, m.ChatSession, m.ChatSession.tenant_id == tid) == 0

        await _seed_demo_admin(session)
        await seed_demo_copilot(session, tenant_id=tid)
        await seed_demo_copilot(session, tenant_id=tid)  # idempotent

        sessions = (
            (await session.execute(select(m.ChatSession).where(m.ChatSession.tenant_id == tid)))
            .scalars()
            .all()
        )
        assert len(sessions) == len(CHATS)
        assert {s.member_id for s in sessions} == {owner_member_id(tid)}
        assert sum(s.pinned for s in sessions) == 1
        assert sum(s.project_id is not None for s in sessions) == 1

        for chat in sessions:
            messages = (
                (
                    await session.execute(
                        select(m.ChatMessage)
                        .where(m.ChatMessage.session_id == chat.id)
                        .order_by(m.ChatMessage.created_at)
                    )
                )
                .scalars()
                .all()
            )
            # One linear path from the first message to the leaf.
            assert messages[0].parent_id is None
            for before, after in pairwise(messages):
                assert after.parent_id == before.id
            assert chat.current_leaf_id == messages[-1].id
            assert messages[-1].role == "assistant"


@pytest.mark.asyncio
async def test_an_oc8_ai_key_makes_auto_answer_live(
    app_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.seed import _seed_acme
    from oc8.seed.demo_current import OPAAS_MODELS, model_id

    tid = _demo(
        monkeypatch, demo_opaas_api_key="sk-demo-test", demo_opaas_base_url="ai.example.com/v1"
    )
    async with app_session(tid) as session:
        await _seed_acme(session)
        credential = (
            await session.execute(select(m.Credential).where(m.Credential.tenant_id == tid))
        ).scalar_one()
        assert credential.credential_type == "opaas_ai_api_key"
        assert "sk-demo-test" not in str(credential.field_values)
        assert credential.field_values["base_url"].startswith("https://ai.example.com")
        for key, *_ in OPAAS_MODELS:
            cfg = await session.get(m.ModelConfig, model_id(tid, key))
            assert cfg.credential_id == credential.id


@pytest.mark.asyncio
async def test_a_key_that_cannot_be_stored_leaves_no_half_credential(
    app_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.seed import _seed_acme
    from oc8.seed.demo_current import model_id

    tid = _demo(monkeypatch, demo_opaas_api_key="sk-demo-test", secret_kek="")
    async with app_session(tid) as session:
        await _seed_acme(session)
        assert await _count(session, m.Credential, m.Credential.tenant_id == tid) == 0
        cfg = await session.get(m.ModelConfig, model_id(tid, "opaas-echo"))
        assert cfg.credential_id is None
