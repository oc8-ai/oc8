"""Releases, lost names and what a run read travel with a backup; the review of
existing agents does not."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import Table, delete, select

from oc8 import models as m
from oc8.backup.archive import export_archive
from oc8.backup.service import restore_from_archive
from oc8.backup.tables import exported_tables
from oc8.data_rights.lost_names import System, remember
from tests.backup.test_restore_service import _kek, acme_tenant, actor  # noqa: F401
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_USES = {"tools": {"billing": {"enabled": True, "read": True}}}


async def test_releases_are_restored_and_restored_agents_get_no_review(
    app_session: AppSessionFactory,
    acme_tenant: uuid.UUID,  # noqa: F811
    actor: uuid.UUID,  # noqa: F811
) -> None:
    assert {"data_area_release", "agent_data_release"} <= exported_tables()
    async with app_session(acme_tenant) as db:
        agent = (await db.scalars(select(m.Agent))).one()
        agent.data_rights_review_until = dt.datetime.now(dt.UTC) + dt.timedelta(days=9)
        team = agent.department_id
        db.add(
            m.DataAreaRelease(
                tenant_id=acme_tenant, department_id=team, tool_key="odoo", area="sales"
            )
        )
        for department_id, audience in ((team, "department"), (None, "conversation")):
            db.add(
                m.AgentDataRelease(
                    tenant_id=acme_tenant,
                    agent_id=agent.id,
                    tool_key="odoo",
                    area="all",
                    department_id=department_id,
                    audience=audience,
                )
            )
        await db.flush()
        _, archive = await export_archive(db, tenant_id=acme_tenant, passphrase=None)
    async with app_session(acme_tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=acme_tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="human",
            actor_id=actor,
        )
    async with app_session(acme_tenant) as db:
        restored = (await db.scalars(select(m.Agent))).one()
        assert restored.id == agent.id
        assert restored.data_rights_review_until is None
        release = (await db.scalars(select(m.DataAreaRelease))).one()
        assert (release.department_id, release.area) == (team, "sales")
        rows = await db.scalars(select(m.AgentDataRelease))
        assert {(r.department_id, r.audience) for r in rows} == {
            (team, "department"),
            (None, "conversation"),
        }


@pytest.mark.parametrize("forged", [False, True])
async def test_a_restored_run_says_what_it_read(
    app_session: AppSessionFactory,
    acme_tenant: uuid.UUID,  # noqa: F811
    actor: uuid.UUID,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    forged: bool,
) -> None:
    """By its context, whatever the archive has in `data_mark`."""
    from oc8.backup import service

    read = {"data_areas": ["x:sales"], "for_member": str(actor)}
    async with app_session(acme_tenant) as db:
        agent = (await db.scalars(select(m.Agent))).one()
        run = m.AgentRun(
            tenant_id=acme_tenant, agent_id=agent.id, state="done", context={"task": "x", **read}
        )
        db.add(run)
        await db.flush()
        _, archive = await export_archive(db, tenant_id=acme_tenant, passphrase=None)
    if forged:
        stored = service.deserialize_row

        def without_mark(table: Table, raw: dict[str, Any]) -> dict[str, Any]:
            row = stored(table, raw)
            return {**row, "data_mark": {}} if table.name == "agent_run" else row

        monkeypatch.setattr(service, "deserialize_row", without_mark)
    async with app_session(acme_tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=acme_tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="human",
            actor_id=actor,
        )
    async with app_session(acme_tenant) as db:
        marks = dict(
            (await db.execute(select(m.AgentRun.id, m.AgentRun.data_mark.expression)))
            .tuples()
            .all()
        )
    assert marks.pop(run.id) == read
    assert all(mark == {} for mark in marks.values())


async def test_a_lost_name_stays_lost(
    app_session: AppSessionFactory,
    acme_tenant: uuid.UUID,  # noqa: F811
    actor: uuid.UUID,  # noqa: F811
) -> None:
    """The rules that use it come back with the backup, and so does what keeps
    other systems from the name; one that is there comes back as itself."""
    system = System(capa="", connection_key="", shipped=False, target=frozenset({"digest"}))
    async with app_session(acme_tenant) as db:
        db.add(m.Department(tenant_id=acme_tenant, name="Ops", frame=_USES))
        await db.flush()
        await remember(
            db, tenant_id=acme_tenant, conn_id=uuid.uuid4(), name="billing", system=system
        )
        _, archive = await export_archive(db, tenant_id=acme_tenant, passphrase=None)
        await db.execute(delete(m.LostSystemName))
    async with app_session(acme_tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=acme_tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="human",
            actor_id=actor,
        )
    async with app_session(acme_tenant) as db:
        row = (await db.scalars(select(m.LostSystemName))).one()
        assert (row.name, row.shipped, row.target, row.declared) == (
            "billing",
            False,
            ["digest"],
            [],
        )
