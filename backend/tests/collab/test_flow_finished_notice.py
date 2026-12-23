"""The `flow.finished` notice a run sends its starter names the stage that
failed it, and quotes that stage's error only when the starter may see the
work of the stage's agent (`agents_whose_work_is_visible`), and the data any
stage of the flow run read (`data_rights.results.flow_hidden`): an error is the
agent's output, like its result."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.authz.permissions import SEAT_VIEWER
from oc8.authz.scope import subject_uuid_for
from oc8.collab import flow_engine
from oc8.collab.flow_context import STARTER_TOKEN_ROLE_KEY, set_stage
from oc8.collab.flow_engine import record_outcome, start_flow_run
from oc8.collab.flow_spec import FlowSpec, Stage, parse_flow_spec
from tests.conftest import AppSessionFactory

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

SECRET = "einkaufspreis-4711"


@pytest.fixture(autouse=True)
def _fired(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(db: Any, run: m.FlowRun, spec: FlowSpec, stage: Stage) -> None:
        return None

    monkeypatch.setitem(flow_engine.FIRERS, "agent", fake)


def _agent_stage(stage_id: str, agent_id: uuid.UUID) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "agent",
        "agent": {
            "agent_id": str(agent_id),
            "instruction": "Work on {{customer}}",
            "result_fields": [{"name": "amount", "type": "number"}],
        },
    }


@pytest.mark.parametrize(
    ("failing", "read_by", "quoted"),
    [
        ("buy", None, False),
        ("ask", None, True),
        ("ask", "ask", False),
        ("ask", "buy", False),
        ("ask", "buy, and ask never ran", True),
    ],
)
async def test_the_notice_quotes_an_error_only_from_an_agent_the_starter_sees(
    app_session: AppSessionFactory, failing: str, read_by: str | None, quoted: bool
) -> None:
    """Anna sits in Vertrieb. `ask` ran Vertrieb's agent, `buy` Einkauf's; the
    run of `read_by` read data nobody released to her. Why a run could not be
    started is in oc8's own words, which quote nothing."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        vertrieb = m.Department(tenant_id=tenant, name="Vertrieb")
        einkauf = m.Department(tenant_id=tenant, name="Einkauf")
        db.add_all([vertrieb, einkauf])
        await db.flush()
        seller = m.Agent(tenant_id=tenant, department_id=vertrieb.id, name="Vera")
        buyer = m.Agent(tenant_id=tenant, department_id=einkauf.id, name="Ede")
        anna = m.OrgMember(tenant_id=tenant, subject="anna", subject_uuid=subject_uuid_for("anna"))
        db.add_all([seller, buyer, anna])
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=anna.id,
                department_id=vertrieb.id,
                seat_role=SEAT_VIEWER,
            )
        )
        spec = {
            "id": "deals",
            "version": "1.0.0",
            "trigger": {"event": "x.happened", "from_department_id": str(vertrieb.id)},
            "stages": [_agent_stage("ask", seller.id), _agent_stage("buy", buyer.id)],
        }
        version = m.FlowVersion(
            tenant_id=tenant,
            flow_id=uuid.uuid4(),
            semver="1.0.0",
            spec=spec,
            artifact_hash=b"\x00" * 32,
            department_id=vertrieb.id,
        )
        db.add(version)
        await db.flush()
        run = await start_flow_run(
            db,
            tenant_id=tenant,
            flow_version=version,
            spec=parse_flow_spec(spec),
            context={STARTER_TOKEN_ROLE_KEY: "member"},
            started_by=anna.id,
        )
        if read_by is not None:
            read_by, _, never_ran = read_by.partition(",")
            if not never_ran:
                own = m.AgentRun(tenant_id=tenant, agent_id=seller.id, state="failed", context={})
                db.add(own)
                await db.flush()
                set_stage(run, "ask", run_id=str(own.id))
            read = m.AgentRun(
                tenant_id=tenant,
                agent_id=seller.id if read_by == "ask" else buyer.id,
                state="failed",
                context={"data_areas": ["odoo_mcp/primary:accounting"]},
            )
            db.add(read)
            await db.flush()
            set_stage(run, "ask", fired_at="2026-12-23T10:00:00+00:00")
            set_stage(run, read_by, run_id=str(read.id))
        await record_outcome(
            db, flow_run_id=run.id, stage_id=failing, outcome="failed", error=f"boom {SECRET}"
        )
        assert run.status == "failed"
        notice = (
            await db.execute(
                select(m.MemberNotification).where(m.MemberNotification.kind == "flow.finished")
            )
        ).scalar_one()
        body = notice.body
        assert f"'{failing}'" in body["en"] and "failed" in body["en"]
        assert f"'{failing}'" in body["de"]
        assert (SECRET in body["en"]) is quoted
        assert (SECRET in body["de"]) is quoted
