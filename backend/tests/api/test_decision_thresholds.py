"""Per-purpose decision thresholds (`oc8.decide`): read with `model:view`,
set by whoever may choose the decision model (`model:manage`)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.decide.service import DEFAULT_THRESHOLD, PURPOSES, purpose_threshold
from oc8.events.sources import PRECONDITION_PURPOSE
from oc8.main import create_app
from oc8.modelrouter.auto_router import COMPLEXITY_PURPOSE
from tests.conftest import AppSessionFactory

URL = "/api/v1/settings/decision-thresholds"


def _headers(tenant: uuid.UUID, role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="op", role=role)
    return {"Authorization": f"Bearer {token}"}


async def _org(app_session: AppSessionFactory, settings: dict[str, Any] | None = None) -> uuid.UUID:
    tenant = uuid.uuid4()
    async with app_session(tenant) as s:
        s.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:6]}",
                name="T",
                tier="standard",
                region="eu",
                settings=settings or {},
            )
        )
        await s.flush()
    return tenant


def _rows(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["purpose"]: row for row in body["thresholds"]}


def test_every_caller_purpose_is_known() -> None:
    assert set(PURPOSES) == {PRECONDITION_PURPOSE, COMPLEXITY_PURPOSE}


async def test_defaults_are_listed_per_purpose(app_session: AppSessionFactory) -> None:
    tenant = await _org(app_session)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            got = await c.get(URL, headers=_headers(tenant))
    assert got.status_code == 200
    body = got.json()
    assert body["min"] == 0.5 and body["max"] == 0.99
    assert [row["purpose"] for row in body["thresholds"]] == list(PURPOSES)
    for row in body["thresholds"]:
        assert row == {
            "purpose": row["purpose"],
            "value": DEFAULT_THRESHOLD,
            "default": DEFAULT_THRESHOLD,
            "overridden": False,
        }


async def test_an_admin_sets_and_resets_a_threshold_and_it_is_audited(
    app_session: AppSessionFactory,
) -> None:
    tenant = await _org(app_session, {"decision_model_id": "keep-me"})
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            put = await c.put(
                URL,
                json={"thresholds": {"trigger.precondition": 0.9, "router.complexity": None}},
                headers=_headers(tenant),
            )
            assert put.status_code == 200, put.text
            rows = _rows(put.json())
            assert rows["trigger.precondition"]["value"] == 0.9
            assert rows["trigger.precondition"]["overridden"] is True
            assert rows["router.complexity"]["value"] == DEFAULT_THRESHOLD
            assert rows["router.complexity"]["overridden"] is False
            assert _rows((await c.get(URL, headers=_headers(tenant))).json()) == rows

    async with app_session(tenant) as s:
        org = await s.get(m.Organization, tenant)
        assert org is not None
        assert org.settings["decision_thresholds"] == {"trigger.precondition": 0.9}
        # The rest of the settings are kept.
        assert org.settings["decision_model_id"] == "keep-me"
        assert (await purpose_threshold(s, tenant_id=tenant, purpose="trigger.precondition")) == 0.9
        [event] = (
            await s.scalars(
                select(m.AuditEvent).where(
                    m.AuditEvent.tenant_id == tenant,
                    m.AuditEvent.action == "organization.settings.updated",
                )
            )
        ).all()
        assert event.category == "admin"
        assert event.resource["decision_thresholds"] == {"trigger.precondition": 0.9}

    # A reset: an omitted purpose goes back to its default.
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            put = await c.put(URL, json={"thresholds": {}}, headers=_headers(tenant))
    assert put.status_code == 200
    assert all(row["overridden"] is False for row in put.json()["thresholds"])
    async with app_session(tenant) as s:
        org = await s.get(m.Organization, tenant)
        assert org is not None and org.settings["decision_thresholds"] == {}


@pytest.mark.parametrize(
    "thresholds",
    [
        {"trigger.precondition": 0.49},
        {"trigger.precondition": 1.0},
        {"trigger.precondition": True},
        {"trigger.precondition": "0.9"},
        {"no.such_purpose": 0.9},
    ],
    ids=["too_low", "too_high", "bool", "string", "unknown_purpose"],
)
async def test_invalid_thresholds_are_refused(
    app_session: AppSessionFactory, thresholds: dict[str, Any]
) -> None:
    tenant = await _org(app_session)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            put = await c.put(URL, json={"thresholds": thresholds}, headers=_headers(tenant))
    assert put.status_code == 422
    async with app_session(tenant) as s:
        org = await s.get(m.Organization, tenant)
        assert org is not None and "decision_thresholds" not in (org.settings or {})


async def test_a_member_may_not_set_thresholds(app_session: AppSessionFactory) -> None:
    tenant = await _org(app_session)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            put = await c.put(
                URL,
                json={"thresholds": {"trigger.precondition": 0.9}},
                headers=_headers(tenant, "member"),
            )
    assert put.status_code == 403


async def test_a_stored_invalid_value_reads_as_the_default(app_session: AppSessionFactory) -> None:
    tenant = await _org(
        app_session, {"decision_thresholds": {"trigger.precondition": 3, "router.complexity": 0.7}}
    )
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            rows = _rows((await c.get(URL, headers=_headers(tenant))).json())
    assert rows["trigger.precondition"]["value"] == DEFAULT_THRESHOLD
    assert rows["trigger.precondition"]["overridden"] is False
    assert rows["router.complexity"]["value"] == 0.7


async def test_the_put_locks_the_organization_row(app_session: AppSessionFactory) -> None:
    """Thresholds are written into `Organization.settings` whole: the row is
    locked as it is read, so a concurrent settings change (the decision model, the
    speech models) is never overwritten with what was read before it."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    tenant = await _org(app_session)
    statements: list[str] = []

    def before(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    app = create_app()
    event.listen(Engine, "before_cursor_execute", before)
    try:
        async with LifespanManager(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                put = await c.put(
                    URL,
                    json={"thresholds": {"trigger.precondition": 0.9}},
                    headers=_headers(tenant),
                )
    finally:
        event.remove(Engine, "before_cursor_execute", before)
    assert put.status_code == 200
    assert any(
        "from organization" in s.lower() and "for no key update" in s.lower() for s in statements
    )
