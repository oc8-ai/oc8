"""The flow trigger API (`/flows/{id}/triggers`, `/flow-triggers/{id}`): who
may read and change a flow's triggers, what each kind is created with, the
webhook URL shown once, the start-data mapping, the refusals (subscription
models, a malformed mapping, a creator without a role, a finished-event that
does not stand), archiving a flow switching its triggers off, and the run
showing which trigger started it."""

from __future__ import annotations

import base64
import datetime as dt
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.authz.permissions import role_kind
from oc8.collab.flow_triggers import start_flow_from_trigger
from oc8.credentials.service import create_credential
from tests.api.test_every_route_is_governed import _api_routes, _normalised
from tests.api.test_flow_agent_stages_api import _agent_stage, _h, _http, _spec, _World, _world
from tests.conftest import AppSessionFactory
from tests.events.polled import FakePoller, polled_setup, register

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8 import config

    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )


async def _assign(
    app_session: AppSessionFactory, tenant: uuid.UUID, member: uuid.UUID, role: str
) -> None:
    """Give `member` the built-in `role` as their assigned role."""
    async with app_session(tenant) as db:
        row = await db.scalar(select(m.Role).where(m.Role.tenant_id == tenant, m.Role.name == role))
        if row is None:
            row = m.Role(tenant_id=tenant, name=role, builtin=True, kind=role_kind(role))
            db.add(row)
            await db.flush()
        member_row = await db.get(m.OrgMember, member)
        assert member_row is not None
        member_row.role_id = row.id


async def _flow(app_session: AppSessionFactory) -> tuple[_World, str]:
    """The world of the flow API tests, `root` holding an assigned org_admin
    role and `anna` an operator one, and a published flow running its agent."""
    world = await _world(app_session)
    await _assign(app_session, world.tenant, world.root, "org_admin")
    await _assign(app_session, world.tenant, world.anna, "operator")
    async with _http() as client:
        pub = await client.post(
            "/api/v1/flows",
            json={"spec": _spec(world, _agent_stage("rate", world.agent))},
            headers=_h(world, "root"),
        )
    assert pub.status_code == 201, pub.text
    return world, str(pub.json()["flowId"])


async def _add(client: AsyncClient, world: _World, flow_id: str, **body: Any) -> Any:
    return await client.post(
        f"/api/v1/flows/{flow_id}/triggers",
        json={"kind": "cron", "cronExpression": "0 7 * * 1-5", **body},
        headers=_h(world, "root"),
    )


async def _row(app_session: AppSessionFactory, tenant: uuid.UUID, trigger_id: str) -> m.Trigger:
    async with app_session(tenant) as db:
        row = await db.get(m.Trigger, uuid.UUID(trigger_id))
        assert row is not None
        return row


# ------------------------------------------------------------------ reading and the shape


async def test_a_schedule_is_added_and_listed_with_its_status(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = await _add(
            client,
            world,
            flow_id,
            name="Weekday mornings",
            timezone="Europe/Berlin",
            startData={"fixed": {"quelle": "plan"}},
        )
        listed = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(world, "anna"))
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["flowId"] == flow_id
    assert body["kind"] == "cron"
    assert body["name"] == "Weekday mornings"
    assert body["enabled"] is True and body["status"] == "active"
    assert body["cronExpression"] == "0 7 * * 1-5" and body["timezone"] == "Europe/Berlin"
    assert body["nextRunAt"] is not None
    assert body["lastRunAt"] is None and body["lastSkipReason"] is None
    assert body["listeningAgentId"] is None and body["source"] is None
    assert body["eventSource"] is None and body["eventType"] is None
    assert body["startData"] == {"map": {}, "fixed": {"quelle": "plan"}}
    assert body["eventConfig"] == {}
    assert body["webhookUrl"] is None
    assert body["createdByName"] == "Root"
    assert body["pollStatus"] is None
    assert listed.status_code == 200, listed.text
    assert [t["id"] for t in listed.json()] == [body["id"]]
    row = await _row(app_session, world.tenant, body["id"])
    assert row.flow_id == uuid.UUID(flow_id) and row.agent_id is None and row.task_text is None
    assert row.created_by_member_id == world.root


async def test_a_paused_trigger_shows_why(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
        async with app_session(world.tenant) as db:
            row = await db.get(m.Trigger, uuid.UUID(made["id"]))
            assert row is not None
            row.enabled = False
            row.last_skip_reason = "creator_reach_lost"
        listed = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(world, "root"))
    [shown] = listed.json()
    assert shown["status"] == "paused" and shown["lastSkipReason"] == "creator_reach_lost"


# ------------------------------------------------------------------ permissions


async def test_an_operator_reads_the_triggers_but_changes_none(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id, kind="webhook", cronExpression=None)).json()
        anna = _h(world, "anna")
        read = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=anna)
        add = await client.post(
            f"/api/v1/flows/{flow_id}/triggers",
            json={"kind": "cron", "cronExpression": "0 * * * *"},
            headers=anna,
        )
        patch = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}", json={"enabled": False}, headers=anna
        )
        rotate = await client.post(
            f"/api/v1/flow-triggers/{made['id']}/webhook-token", headers=anna
        )
        delete = await client.delete(f"/api/v1/flow-triggers/{made['id']}", headers=anna)
        listeners = await client.get(
            f"/api/v1/flows/{flow_id}/trigger-listeners",
            params={"eventSource": "x", "eventType": "y"},
            headers=anna,
        )
        sources = await client.get("/api/v1/flow-trigger-sources/agents", headers=anna)
    assert read.status_code == 200, read.text
    for refused in (add, patch, rotate, delete, listeners, sources):
        assert refused.status_code == 403, refused.text


async def test_a_member_without_flow_view_reads_nothing(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    from oc8.auth import get_identity_provider

    token = get_identity_provider().mint(tenant_id=world.tenant, subject="bert", role="member")
    async with _http() as client:
        read = await client.get(
            f"/api/v1/flows/{flow_id}/triggers", headers={"Authorization": f"Bearer {token}"}
        )
    assert read.status_code == 403, read.text


async def test_every_write_route_sits_behind_the_flow_doors() -> None:
    """The writes behind `require_flow_write`, the list behind
    `require_flow_read`; each judges the flow's owning department in its
    body (`test_flow_trigger_departments`). No permission string is closed
    over: `flow:manage` and `trigger:manage` never become seat permissions."""
    wanted = {
        ("POST", "/api/v1/flows/{}/triggers"),
        ("PATCH", "/api/v1/flow-triggers/{}"),
        ("DELETE", "/api/v1/flow-triggers/{}"),
        ("POST", "/api/v1/flow-triggers/{}/webhook-token"),
        ("GET", "/api/v1/flows/{}/trigger-listeners"),
        ("GET", "/api/v1/flow-trigger-sources/agents"),
    }
    found: dict[tuple[str, str], set[str]] = {}
    for route in _api_routes():
        for method in route["methods"]:
            key = (method, _normalised(route["path"]))
            if key in wanted or key == ("GET", "/api/v1/flows/{}/triggers"):
                found[key] = {k for k, _d in route["guards"]}
    for key in wanted:
        assert found.get(key) == {"flow_write"}, key
    assert found[("GET", "/api/v1/flows/{}/triggers")] == {"flow_read"}


async def test_another_tenants_trigger_is_not_found(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    other, other_flow = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
        patch = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"enabled": False},
            headers=_h(other, "root"),
        )
        listed = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(other, "root"))
        add = await _add(client, other, flow_id)
    assert patch.status_code == 404, patch.text
    assert listed.status_code == 404, listed.text
    assert add.status_code == 404, add.text
    assert other_flow != flow_id


# ------------------------------------------------------------------ webhook, shown once


async def test_the_webhook_url_is_shown_once_and_rotates(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = await _add(client, world, flow_id, kind="webhook", cronExpression=None)
        listed = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(world, "root"))
        rotated = await client.post(
            f"/api/v1/flow-triggers/{made.json()['id']}/webhook-token", headers=_h(world, "root")
        )
        again = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(world, "root"))
    assert made.status_code == 201, made.text
    first = made.json()["webhookUrl"]
    assert first and "/api/v1/webhooks/" in first
    assert listed.json()[0]["webhookUrl"] is None
    assert rotated.status_code == 200, rotated.text
    second = rotated.json()["webhookUrl"]
    assert second and second != first
    row = await _row(app_session, world.tenant, made.json()["id"])
    assert row.webhook_token and second.endswith(f"/webhooks/{row.webhook_token}")
    assert again.json()[0]["webhookUrl"] is None


async def test_a_flows_webhook_can_be_marked_as_delivering_messages(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    bert = await _bert(app_session, world)
    async with _http() as client:
        hook: dict[str, Any] = {"kind": "webhook", "cronExpression": None}
        plain = await _add(client, world, flow_id, **hook)
        made = await _add(client, world, flow_id, carriesMessages=True, **hook)
        assert plain.json()["carriesMessages"] is False
        assert made.status_code == 201 and made.json()["carriesMessages"] is True
        one = f"/api/v1/flow-triggers/{made.json()['id']}"
        kept = await client.patch(
            one, json={"name": "Mail", "carriesMessages": True}, headers=_h(world, "bert")
        )
        assert kept.json()["carriesMessages"] is True
        # Not a change: it is still root's.
        assert kept.json()["createdByMemberId"] == str(world.root)
        off = await client.patch(one, json={"carriesMessages": False}, headers=_h(world, "bert"))
        assert off.json()["carriesMessages"] is False
        assert off.json()["createdByMemberId"] == str(bert)

        refused = await _add(client, world, flow_id, carriesMessages=True)
        assert refused.status_code == 422, refused.text
        schedule = await _add(client, world, flow_id)
        refused = await client.patch(
            f"/api/v1/flow-triggers/{schedule.json()['id']}",
            json={"carriesMessages": True},
            headers=_h(world, "root"),
        )
        assert refused.status_code == 422, refused.text


async def test_only_a_webhook_has_a_token_to_rotate(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
        rotated = await client.post(
            f"/api/v1/flow-triggers/{made['id']}/webhook-token", headers=_h(world, "root")
        )
    assert rotated.status_code == 409, rotated.text


# ------------------------------------------------------------------ the refusals


async def test_a_malformed_start_data_mapping_is_refused(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        reserved = await _add(client, world, flow_id, startData={"map": {"stages": "$.event.a"}})
        outside = await _add(client, world, flow_id, startData={"map": {"kunde": "$.stages.a"}})
        too_many = await _add(
            client, world, flow_id, startData={"fixed": {f"f{i}": i for i in range(21)}}
        )
        made = (await _add(client, world, flow_id)).json()
        patched = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"startData": {"map": {"kunde": "$.event.from"}, "fixed": {"quelle": "mail"}}},
            headers=_h(world, "root"),
        )
        bad_patch = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"startData": {"map": {"__x": "$.event.a"}}},
            headers=_h(world, "root"),
        )
    for refused in (reserved, outside, too_many, bad_patch):
        assert refused.status_code == 422, refused.text
    assert patched.status_code == 200, patched.text
    assert patched.json()["startData"] == {
        "map": {"kunde": "$.event.from"},
        "fixed": {"quelle": "mail"},
    }


async def test_a_creator_without_an_assigned_role_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with app_session(world.tenant) as db:
        root = await db.get(m.OrgMember, world.root)
        assert root is not None
        root.role_id = None
    async with _http() as client:
        refused = await _add(client, world, flow_id)
    assert refused.status_code == 422, refused.text
    assert "role" in refused.json()["detail"]


async def test_a_subscription_model_in_the_flow_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with app_session(world.tenant) as db:
        cred = await create_credential(
            db,
            tenant_id=world.tenant,
            name=f"cg-{uuid.uuid4().hex[:8]}",
            credential_type="openai_chatgpt_subscription",
            field_values={"oauth_connection_id": str(uuid.uuid4())},
        )
        mc = m.ModelConfig(
            tenant_id=world.tenant, provider="openai_chatgpt", model="gpt-5", credential_id=cred.id
        )
        db.add(mc)
        await db.flush()
        agent = await db.get(m.Agent, world.agent)
        assert agent is not None
        agent.model_config_id = mc.id
    async with _http() as client:
        refused = await _add(client, world, flow_id)
        off = await _add(client, world, flow_id, enabled=False)
        enable = await client.patch(
            f"/api/v1/flow-triggers/{off.json()['id']}",
            json={"enabled": True},
            headers=_h(world, "root"),
        )
    assert refused.status_code == 422, refused.text
    assert "subscription" in refused.json()["detail"]
    assert off.status_code == 201, off.text
    assert enable.status_code == 422, enable.text


async def test_a_flow_without_a_published_version_takes_no_live_trigger(
    app_session: AppSessionFactory,
) -> None:
    world, _flow_id = await _flow(app_session)
    async with app_session(world.tenant) as db:
        bare = m.Flow(tenant_id=world.tenant, name=f"bare-{uuid.uuid4().hex[:6]}")
        db.add(bare)
        await db.flush()
        bare_id = str(bare.id)
    async with _http() as client:
        live = await _add(client, world, bare_id)
        off = await _add(client, world, bare_id, enabled=False)
        enable = await client.patch(
            f"/api/v1/flow-triggers/{off.json()['id']}",
            json={"enabled": True},
            headers=_h(world, "root"),
        )
    assert live.status_code == 422, live.text
    assert off.status_code == 201, off.text
    assert enable.status_code == 422, enable.text


# ------------------------------------------------------------------ archive


async def test_archiving_the_flow_switches_its_triggers_off(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
        archived = await client.post(f"/api/v1/flows/{flow_id}/archive", headers=_h(world, "root"))
        enable = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}", json={"enabled": True}, headers=_h(world, "root")
        )
        add = await _add(client, world, flow_id)
    assert archived.status_code == 200, archived.text
    row = await _row(app_session, world.tenant, made["id"])
    assert row.enabled is False and row.last_skip_reason == "flow_archived"
    # Its triggers can still be read, switched off and removed, not on.
    assert enable.status_code == 422, enable.text
    assert add.status_code == 404, add.text


# ------------------------------------------------------------------ edit and delete


async def test_editing_a_schedule_and_deleting_it(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
        patched = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"cronExpression": "30 8 * * *", "name": "Daily", "enabled": False},
            headers=_h(world, "root"),
        )
        deleted = await client.delete(
            f"/api/v1/flow-triggers/{made['id']}", headers=_h(world, "root")
        )
        listed = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(world, "root"))
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["cronExpression"] == "30 8 * * *" and body["name"] == "Daily"
    assert body["enabled"] is False and body["status"] == "off"
    assert deleted.status_code == 204, deleted.text
    assert listed.json() == []


async def test_the_agent_trigger_routes_never_reach_a_flow_trigger(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
        via_agent = await client.patch(
            f"/api/v1/triggers/{made['id']}", json={"enabled": False}, headers=_h(world, "root")
        )
    assert via_agent.status_code == 404, via_agent.text


# ------------------------------------------------------------------ finished-events


async def test_an_agent_run_finished_trigger_names_its_source(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = await _add(
            client,
            world,
            flow_id,
            kind="event",
            cronExpression=None,
            eventSource="core",
            eventType="agent_run.finished",
            eventConfig={"source_agent_id": str(world.agent), "outcome": "completed"},
            startData={"map": {"ergebnis": "$.event.text"}},
        )
        # The sweep's cursor row is no poll: the trigger is not shown polled.
        async with app_session(world.tenant) as db:
            db.add(
                m.EventSourceCursor(tenant_id=world.tenant, trigger_id=uuid.UUID(made.json()["id"]))
            )
        listed = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(world, "root"))
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["eventSource"] == "core" and body["eventType"] == "agent_run.finished"
    assert body["eventConfig"] == {"source_agent_id": str(world.agent), "outcome": "completed"}
    assert body["startData"] == {"map": {"ergebnis": "$.event.text"}, "fixed": {}}
    assert body["source"] == {"kind": "agent", "id": str(world.agent), "name": "Rater"}
    assert body["listeningAgentId"] is None
    [shown] = listed.json()
    assert shown["pollStatus"] is None
    row = await _row(app_session, world.tenant, body["id"])
    assert row.event_config["startData"] == {"map": {"ergebnis": "$.event.text"}}


async def test_sources_and_listeners_are_named_only_to_who_may_see_them(
    app_session: AppSessionFactory,
) -> None:
    """Stored before the reader lost sight of them (or set up by someone who
    sees more): root cannot reach the runs of an agent in Anna's personal
    department, nor see it, so neither its name as a source nor as a
    listener is shown; another flow is named to who holds flow:view."""
    world, flow_id = await _flow(app_session)
    async with app_session(world.tenant) as db:
        other = m.Flow(tenant_id=world.tenant, name="Quellflow")
        db.add(other)
        await db.flush()
        common = {
            "tenant_id": world.tenant,
            "flow_id": uuid.UUID(flow_id),
            "kind": "event",
            "created_by_member_id": world.root,
            "enabled": False,
        }
        db.add_all(
            [
                m.Trigger(
                    **common,
                    event_source="core",
                    event_type="agent_run.finished",
                    event_config={"source_agent_id": str(world.private_agent)},
                ),
                m.Trigger(
                    **common,
                    event_source="core",
                    event_type="flow_run.finished",
                    event_config={"source_flow_id": str(other.id)},
                ),
                m.Trigger(
                    **common,
                    agent_id=world.private_agent,
                    event_source="acme",
                    event_type="deal.opened",
                    event_config={},
                ),
            ]
        )
    async with _http() as client:
        listed = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(world, "root"))
    assert listed.status_code == 200, listed.text
    by_type = {t["eventType"]: t for t in listed.json()}
    hidden = by_type["agent_run.finished"]["source"]
    assert hidden == {"kind": "agent", "id": str(world.private_agent), "name": None}
    assert by_type["flow_run.finished"]["source"]["name"] == "Quellflow"
    listener = by_type["deal.opened"]
    assert listener["listeningAgentId"] == str(world.private_agent)
    assert listener["listeningAgentName"] is None


async def test_a_flow_finished_trigger_refuses_itself_and_checks_its_condition(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        other = await client.post(
            "/api/v1/flows",
            json={"spec": _spec(world, _agent_stage("rate", world.agent))},
            headers=_h(world, "root"),
        )
        other_id = other.json()["flowId"]
        itself = await _add(
            client,
            world,
            flow_id,
            kind="event",
            cronExpression=None,
            eventSource="core",
            eventType="flow_run.finished",
            eventConfig={"source_flow_id": flow_id},
        )
        made = await _add(
            client,
            world,
            flow_id,
            kind="event",
            cronExpression=None,
            eventSource="core",
            eventType="flow_run.finished",
            eventConfig={"source_flow_id": other_id, "status": "completed"},
        )
        bad_condition = await client.patch(
            f"/api/v1/flow-triggers/{made.json()['id']}",
            json={"eventConfig": {"source_flow_id": other_id, "condition": "nonsense"}},
            headers=_h(world, "root"),
        )
        good_condition = await client.patch(
            f"/api/v1/flow-triggers/{made.json()['id']}",
            json={"eventConfig": {"source_flow_id": other_id, "condition": "$.amount > 5"}},
            headers=_h(world, "root"),
        )
    assert itself.status_code == 422, itself.text
    assert made.status_code == 201, made.text
    assert made.json()["source"]["kind"] == "flow"
    assert made.json()["source"]["id"] == other_id
    assert bad_condition.status_code == 422, bad_condition.text
    assert good_condition.status_code == 200, good_condition.text
    assert good_condition.json()["eventConfig"]["condition"] == "$.amount > 5"


async def test_enabling_a_finished_trigger_checks_it_again_and_listens_from_now(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (
            await _add(
                client,
                world,
                flow_id,
                kind="event",
                cronExpression=None,
                eventSource="core",
                eventType="agent_run.finished",
                eventConfig={"source_agent_id": str(world.agent)},
                enabled=False,
            )
        ).json()
        async with app_session(world.tenant) as db:
            agent = await db.get(m.Agent, world.agent)
            assert agent is not None
            agent.deleted_at = dt.datetime.now(tz=dt.UTC)
        refused = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}", json={"enabled": True}, headers=_h(world, "root")
        )
        async with app_session(world.tenant) as db:
            agent = await db.get(m.Agent, world.agent)
            assert agent is not None
            agent.deleted_at = None
        enabled = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}", json={"enabled": True}, headers=_h(world, "root")
        )
    assert refused.status_code == 422, refused.text
    assert enabled.status_code == 200, enabled.text
    async with app_session(world.tenant) as db:
        cursor = await db.scalar(
            select(m.EventSourceCursor).where(
                m.EventSourceCursor.trigger_id == uuid.UUID(made["id"])
            )
        )
    assert cursor is not None and cursor.cursor is None


async def test_the_core_signal_event_starts_no_flow(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        refused = await _add(
            client,
            world,
            flow_id,
            kind="event",
            cronExpression=None,
            eventSource="core",
            eventType="signal.received",
        )
    assert refused.status_code == 422, refused.text


async def test_the_source_agents_are_those_whose_runs_the_caller_sees(
    app_session: AppSessionFactory,
) -> None:
    world, _flow_id = await _flow(app_session)
    async with _http() as client:
        listed = await client.get("/api/v1/flow-trigger-sources/agents", headers=_h(world, "root"))
    assert listed.status_code == 200, listed.text
    ids = {a["id"] for a in listed.json()}
    assert str(world.agent) in ids
    # Anna's personal department is hers alone.
    assert str(world.private_agent) not in ids


# ------------------------------------------------------------------ capa events


async def _capa_flow(app_session: AppSessionFactory) -> tuple[_World, str, Any]:
    """A flow whose one stage runs an agent fixed to a polled capa's login."""
    world, _ = await _flow(app_session)
    polled = await polled_setup(app_session, tenant=world.tenant)
    register(polled, FakePoller(lambda *_a: (_ for _ in ()).throw(AssertionError("no poll"))))
    async with app_session(world.tenant) as db:
        from oc8.agents.versioning import publish_version

        # A published agent of a real department, as a stage needs.
        listener = await db.get(m.Agent, polled.agent_id)
        assert listener is not None
        listener.department_id = world.department
        await publish_version(db, listener, origin="system")
        flow = m.Flow(tenant_id=world.tenant, name=f"mail-{uuid.uuid4().hex[:6]}")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.0",
            spec=_spec(world, _agent_stage("sort", polled.agent_id)),
            artifact_hash=b"\x00" * 32,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        flow_id = str(flow.id)
    return world, flow_id, polled


async def test_a_capa_event_listens_through_a_stage_agent_with_its_login(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id, polled = await _capa_flow(app_session)
    async with _http() as client:
        listeners = await client.get(
            f"/api/v1/flows/{flow_id}/trigger-listeners",
            params={"eventSource": polled.source, "eventType": polled.event_type},
            headers=_h(world, "root"),
        )
        not_a_stage = await _add(
            client,
            world,
            flow_id,
            kind="event",
            cronExpression=None,
            eventSource=polled.source,
            eventType=polled.event_type,
            agentId=str(world.agent),
        )
        made = await _add(
            client,
            world,
            flow_id,
            kind="event",
            cronExpression=None,
            eventSource=polled.source,
            eventType=polled.event_type,
            agentId=str(polled.agent_id),
            eventConfig={"folder": "Archive"},
            startData={"map": {"betreff": "$.event.subject"}},
        )
        patched = await client.patch(
            f"/api/v1/flow-triggers/{made.json()['id']}",
            json={"eventConfig": {"folder": "Inbox"}},
            headers=_h(world, "root"),
        )
    assert listeners.status_code == 200, listeners.text
    assert [a["id"] for a in listeners.json()] == [str(polled.agent_id)]
    assert not_a_stage.status_code == 422, not_a_stage.text
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["listeningAgentId"] == str(polled.agent_id)
    assert body["listeningAgentName"] == "Listener"
    assert body["eventConfig"] == {"folder": "Archive"}
    assert body["pollStatus"] is not None
    row = await _row(app_session, world.tenant, body["id"])
    assert row.event_target_credential_id == polled.credential_id
    # Stamped as agent event triggers are, so acting for the creator can hold.
    assert row.access_fingerprint is not None
    assert patched.status_code == 200, patched.text
    assert patched.json()["eventConfig"] == {"folder": "Inbox"}
    assert patched.json()["startData"] == {"map": {"betreff": "$.event.subject"}, "fixed": {}}


# ------------------------------------------------------------------ the run's origin


async def test_a_run_shows_the_trigger_that_started_it(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id, name="Morgens")).json()
        async with app_session(world.tenant) as db:
            row = await db.get(m.Trigger, uuid.UUID(made["id"]))
            assert row is not None
            run = await start_flow_from_trigger(db, row, {}, "cron:test:1")
            assert isinstance(run, m.FlowRun), run
            run_id = str(run.id)
        shown = await client.get(f"/api/v1/flow-runs/{run_id}", headers=_h(world, "root"))
        listed = await client.get("/api/v1/flow-runs", headers=_h(world, "root"))
    assert shown.status_code == 200, shown.text
    body = shown.json()
    assert body["startedByTriggerId"] == made["id"]
    assert body["startedByTrigger"] == {
        "id": made["id"],
        "kind": "cron",
        "name": "Morgens",
        "eventSource": None,
        "eventType": None,
    }
    [listed_run] = [r for r in listed.json() if r["id"] == run_id]
    assert listed_run["startedByTrigger"]["name"] == "Morgens"


# ------------------------------------------------------------------ review fixes


async def _bert(app_session: AppSessionFactory, world: _World) -> uuid.UUID:
    """A second member who may manage flows and triggers and start every
    agent (assigned org_admin; his token says operator)."""
    from oc8.authz.scope import subject_uuid_for

    async with app_session(world.tenant) as db:
        bert = m.OrgMember(
            tenant_id=world.tenant,
            subject="bert",
            subject_uuid=subject_uuid_for("bert"),
            display_name="Bert",
        )
        db.add(bert)
        await db.flush()
        bert_id = bert.id
    await _assign(app_session, world.tenant, bert_id, "org_admin")
    return bert_id


async def test_enabling_checks_that_the_creator_may_still_start_the_flow(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
    async with app_session(world.tenant) as db:
        row = await db.get(m.Trigger, uuid.UUID(made["id"]))
        assert row is not None
        row.enabled = False
        row.last_skip_reason = "creator_reach_lost"
        # The published version now runs an agent root may not start: Anna's own.
        flow = await db.get(m.Flow, uuid.UUID(flow_id))
        assert flow is not None
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.1",
            spec=_spec(world, _agent_stage("rate", world.private_agent)),
            artifact_hash=b"\x01" * 32,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
    async with _http() as client:
        enable = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}", json={"enabled": True}, headers=_h(world, "root")
        )
    assert enable.status_code == 422, enable.text
    assert "may no longer start" in enable.json()["detail"]
    row = await _row(app_session, world.tenant, made["id"])
    assert row.enabled is False and row.last_skip_reason == "creator_reach_lost"


async def test_switching_off_clears_the_last_skip(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
        async with app_session(world.tenant) as db:
            row = await db.get(m.Trigger, uuid.UUID(made["id"]))
            assert row is not None
            row.last_skip_reason = "too_many_open_runs"
        off = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"enabled": False},
            headers=_h(world, "root"),
        )
    assert off.status_code == 200, off.text
    assert off.json()["lastSkipReason"] is None and off.json()["status"] == "off"


async def test_rotating_someone_elses_webhook_takes_it_over(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    bert = await _bert(app_session, world)
    async with _http() as client:
        made = (await _add(client, world, flow_id, kind="webhook", cronExpression=None)).json()
        rotated = await client.post(
            f"/api/v1/flow-triggers/{made['id']}/webhook-token", headers=_h(world, "bert")
        )
    assert rotated.status_code == 200, rotated.text
    row = await _row(app_session, world.tenant, made["id"])
    assert row.created_by_member_id == bert and row.acts_for_creator is False


async def test_taking_over_a_trigger_that_is_on_checks_the_new_creator_s_reach(
    app_session: AppSessionFactory,
) -> None:
    """Bert edits root's schedule, which is on: it would start the flow as
    him, who may not start the agent its published version now runs (Anna's
    own). Refused, and the trigger stays root's, as it was."""
    world, flow_id = await _flow(app_session)
    await _bert(app_session, world)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
    async with app_session(world.tenant) as db:
        row = await db.get(m.Trigger, uuid.UUID(made["id"]))
        assert row is not None
        row.enabled = True
        flow = await db.get(m.Flow, uuid.UUID(flow_id))
        assert flow is not None
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.1",
            spec=_spec(world, _agent_stage("rate", world.private_agent)),
            artifact_hash=b"\x03" * 32,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
    async with _http() as client:
        edit = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"cronExpression": "0 8 * * *"},
            headers=_h(world, "bert"),
        )
    assert edit.status_code == 422, edit.text
    assert "may no longer start" in edit.json()["detail"]
    row = await _row(app_session, world.tenant, made["id"])
    assert row.created_by_member_id == world.root
    assert row.cron_expression == "0 7 * * 1-5" and row.enabled is True


@pytest.mark.parametrize(
    "change",
    [
        {"startData": {"fixed": {"quelle": "neu"}}},
        {"eventConfig": {"folder": "Inbox"}},
        {"enabled": True},
    ],
)
async def test_another_member_changing_what_runs_takes_the_trigger_over(
    app_session: AppSessionFactory, change: dict[str, Any]
) -> None:
    world, flow_id, polled = await _capa_flow(app_session)
    bert = await _bert(app_session, world)
    async with _http() as client:
        made = (
            await _add(
                client,
                world,
                flow_id,
                kind="event",
                cronExpression=None,
                eventSource=polled.source,
                eventType=polled.event_type,
                agentId=str(polled.agent_id),
                enabled="enabled" not in change,
            )
        ).json()
        async with app_session(world.tenant) as db:
            row = await db.get(m.Trigger, uuid.UUID(made["id"]))
            assert row is not None
            row.acts_for_creator = True
        renamed = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}", json={"name": "Post"}, headers=_h(world, "bert")
        )
        assert renamed.status_code == 200, renamed.text
        # A rename alone takes nothing over.
        kept = await _row(app_session, world.tenant, made["id"])
        assert kept.created_by_member_id == world.root and kept.acts_for_creator is True
        changed = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}", json=change, headers=_h(world, "bert")
        )
    assert changed.status_code == 200, changed.text
    row = await _row(app_session, world.tenant, made["id"])
    assert row.created_by_member_id == bert and row.acts_for_creator is False


async def test_only_the_creator_lets_a_capa_trigger_act_for_them(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id, polled = await _capa_flow(app_session)
    await _bert(app_session, world)
    async with _http() as client:
        capa = (
            await _add(
                client,
                world,
                flow_id,
                kind="event",
                cronExpression=None,
                eventSource=polled.source,
                eventType=polled.event_type,
                agentId=str(polled.agent_id),
            )
        ).json()
        schedule = (await _add(client, world, flow_id)).json()
        foreign = await client.patch(
            f"/api/v1/flow-triggers/{capa['id']}",
            json={"actsForCreator": True},
            headers=_h(world, "bert"),
        )
        not_capa = await client.patch(
            f"/api/v1/flow-triggers/{schedule['id']}",
            json={"actsForCreator": True},
            headers=_h(world, "root"),
        )
        own = await client.patch(
            f"/api/v1/flow-triggers/{capa['id']}",
            json={"actsForCreator": True},
            headers=_h(world, "root"),
        )
    assert foreign.status_code == 403, foreign.text
    assert not_capa.status_code == 422, not_capa.text
    assert own.status_code == 200, own.text and own.json()["actsForCreator"] is True


async def test_an_agent_trigger_is_no_flow_trigger(app_session: AppSessionFactory) -> None:
    world, _flow_id = await _flow(app_session)
    async with _http() as client:
        agent_trigger = await client.post(
            f"/api/v1/agents/{world.agent}/triggers",
            json={"kind": "cron", "taskText": "Go", "cronExpression": "0 * * * *"},
            headers=_h(world, "root"),
        )
        assert agent_trigger.status_code == 201, agent_trigger.text
        tid = agent_trigger.json()["id"]
        patch = await client.patch(
            f"/api/v1/flow-triggers/{tid}", json={"enabled": False}, headers=_h(world, "root")
        )
        delete = await client.delete(f"/api/v1/flow-triggers/{tid}", headers=_h(world, "root"))
    assert patch.status_code == 404, patch.text
    assert delete.status_code == 404, delete.text


async def test_a_rename_leaves_the_schedule_as_it_is(app_session: AppSessionFactory) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        made = (await _add(client, world, flow_id)).json()
        renamed = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"name": "Morgens", "cronExpression": "0 7 * * 1-5"},
            headers=_h(world, "root"),
        )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["nextRunAt"] == made["nextRunAt"]


async def test_listeners_of_an_unknown_event_are_none(app_session: AppSessionFactory) -> None:
    world, flow_id, polled = await _capa_flow(app_session)
    async with _http() as client:
        unknown = await client.get(
            f"/api/v1/flows/{flow_id}/trigger-listeners",
            params={"eventSource": polled.source, "eventType": "no.such"},
            headers=_h(world, "root"),
        )
        core = await client.get(
            f"/api/v1/flows/{flow_id}/trigger-listeners",
            params={"eventSource": "core", "eventType": "agent_run.finished"},
            headers=_h(world, "root"),
        )
    assert unknown.status_code == 200 and unknown.json() == []
    assert core.status_code == 200 and core.json() == []


async def test_a_listener_no_longer_in_the_flow_pauses_its_trigger_once(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id, polled = await _capa_flow(app_session)
    async with _http() as client:
        made = (
            await _add(
                client,
                world,
                flow_id,
                kind="event",
                cronExpression=None,
                eventSource=polled.source,
                eventType=polled.event_type,
                agentId=str(polled.agent_id),
            )
        ).json()
    async with app_session(world.tenant) as db:
        flow = await db.get(m.Flow, uuid.UUID(flow_id))
        assert flow is not None
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.1",
            spec=_spec(world, _agent_stage("rate", world.agent)),
            artifact_hash=b"\x02" * 32,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
    from oc8.collab.flow_triggers import LISTENER_NOT_IN_FLOW, TRIGGER_DISABLED, Skip

    async with app_session(world.tenant) as db:
        row = await db.get(m.Trigger, uuid.UUID(made["id"]))
        assert row is not None
        first = await start_flow_from_trigger(db, row, {}, "poll:1")
    async with app_session(world.tenant) as db:
        row = await db.get(m.Trigger, uuid.UUID(made["id"]))
        assert row is not None
        second = await start_flow_from_trigger(db, row, {}, "poll:2")
        told = list(
            (
                await db.execute(
                    select(m.MemberNotification.member_id).where(
                        m.MemberNotification.kind == "trigger.paused",
                        m.MemberNotification.subject_id == row.id,
                    )
                )
            ).scalars()
        )
    assert first == Skip(LISTENER_NOT_IN_FLOW)
    assert second == Skip(TRIGGER_DISABLED)
    # Told once, the creator first.
    assert told and told.count(world.root) == 1
    row = await _row(app_session, world.tenant, made["id"])
    assert row.enabled is False and row.last_skip_reason == LISTENER_NOT_IN_FLOW
    async with _http() as client:
        enable = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}", json={"enabled": True}, headers=_h(world, "root")
        )
    assert enable.status_code == 422, enable.text
    assert "no longer part of the flow" in enable.json()["detail"]


async def test_start_data_inside_event_config_counts_as_a_change(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    bert = await _bert(app_session, world)
    async with _http() as client:
        made = (await _add(client, world, flow_id, kind="webhook", cronExpression=None)).json()
        changed = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"eventConfig": {"startData": {"fixed": {"quelle": "web"}}}},
            headers=_h(world, "bert"),
        )
    assert changed.status_code == 200, changed.text
    assert changed.json()["startData"] == {"map": {}, "fixed": {"quelle": "web"}}
    row = await _row(app_session, world.tenant, made["id"])
    assert row.created_by_member_id == bert


# ------------------------------------------------------------------ editing what it listens on


async def _two_listeners(app_session: AppSessionFactory) -> tuple[_World, str, Any, uuid.UUID]:
    """`_capa_flow` whose published version runs a second agent fixed to the
    same login: either may listen."""
    from tests.events.polled import agent as fixed_agent

    world, flow_id, polled = await _capa_flow(app_session)
    second = await fixed_agent(
        app_session, world.tenant, tool_key=polled.tool_key, credential_id=polled.credential_id
    )
    async with app_session(world.tenant) as db:
        from oc8.agents.versioning import publish_version

        row = await db.get(m.Agent, second)
        assert row is not None
        row.department_id = world.department
        row.name = "Second"
        await publish_version(db, row, origin="system")
        flow = await db.get(m.Flow, uuid.UUID(flow_id))
        assert flow is not None
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.1",
            spec=_spec(world, _agent_stage("sort", polled.agent_id), _agent_stage("file", second)),
            artifact_hash=b"\x04" * 32,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
    return world, flow_id, polled, second


async def _capa_trigger(
    client: AsyncClient, world: _World, flow_id: str, polled: Any, **body: Any
) -> dict[str, Any]:
    made = await _add(
        client,
        world,
        flow_id,
        kind="event",
        cronExpression=None,
        eventSource=polled.source,
        eventType=polled.event_type,
        agentId=str(polled.agent_id),
        **body,
    )
    assert made.status_code == 201, made.text
    return dict(made.json())


async def _cursor(app_session: AppSessionFactory, world: _World, trigger_id: str) -> Any:
    async with app_session(world.tenant) as db:
        return await db.scalar(
            select(m.EventSourceCursor).where(
                m.EventSourceCursor.trigger_id == uuid.UUID(trigger_id)
            )
        )


async def test_a_capa_trigger_gets_another_listener_checked_as_on_create(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id, polled, second = await _two_listeners(app_session)
    async with _http() as client:
        made = await _capa_trigger(
            client, world, flow_id, polled, eventConfig={"folder": "Archive"}
        )
        async with app_session(world.tenant) as db:
            cursor = await db.scalar(
                select(m.EventSourceCursor).where(
                    m.EventSourceCursor.trigger_id == uuid.UUID(made["id"])
                )
            )
            assert cursor is not None
            cursor.cursor = {"pos": 7}
            row = await db.get(m.Trigger, uuid.UUID(made["id"]))
            assert row is not None
            row.access_fingerprint = None
        not_in_flow = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"agentId": str(world.agent)},
            headers=_h(world, "root"),
        )
        moved = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"agentId": str(second)},
            headers=_h(world, "root"),
        )
    assert not_in_flow.status_code == 422, not_in_flow.text
    assert "agents the published flow runs" in not_in_flow.json()["detail"]
    assert moved.status_code == 200, moved.text
    body = moved.json()
    assert body["listeningAgentId"] == str(second)
    assert body["listeningAgentName"] == "Second"
    assert body["eventConfig"] == {"folder": "Archive"}
    assert body["eventTargetCredentialId"] == str(polled.credential_id)
    assert body["eventSource"] == polled.source and body["eventType"] == polled.event_type
    row = await _row(app_session, world.tenant, made["id"])
    assert row.agent_id == second
    # Stamped again, for the new listener as it is.
    assert row.access_fingerprint is not None
    # It listens from a fresh baseline.
    cursor = await _cursor(app_session, world, made["id"])
    assert cursor is not None and cursor.cursor is None


async def test_another_listener_without_a_login_for_the_capa_is_refused(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id, polled, second = await _two_listeners(app_session)
    async with app_session(world.tenant) as db:
        access = await db.scalar(
            select(m.AgentToolAccess).where(m.AgentToolAccess.agent_id == second)
        )
        assert access is not None
        await db.delete(access)
    async with _http() as client:
        made = await _capa_trigger(client, world, flow_id, polled)
        refused = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"agentId": str(second)},
            headers=_h(world, "root"),
        )
    assert refused.status_code == 422, refused.text
    row = await _row(app_session, world.tenant, made["id"])
    assert row.agent_id == polled.agent_id


async def test_a_capa_trigger_moves_to_its_listener_s_new_login(
    app_session: AppSessionFactory,
) -> None:
    from tests.events.polled import login

    world, flow_id, polled = await _capa_flow(app_session)
    async with _http() as client:
        made = await _capa_trigger(client, world, flow_id, polled)
        other = await login(app_session, world.tenant, username="bea")
        not_fixed = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"eventTargetCredentialId": str(other)},
            headers=_h(world, "root"),
        )
        async with app_session(world.tenant) as db:
            access = await db.scalar(
                select(m.AgentToolAccess).where(m.AgentToolAccess.agent_id == polled.agent_id)
            )
            assert access is not None
            access.credential_id = other
            cursor = await db.scalar(
                select(m.EventSourceCursor).where(
                    m.EventSourceCursor.trigger_id == uuid.UUID(made["id"])
                )
            )
            assert cursor is not None
            cursor.cursor = {"pos": 3}
        moved = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"eventTargetCredentialId": str(other)},
            headers=_h(world, "root"),
        )
    assert not_fixed.status_code == 422, not_fixed.text
    assert moved.status_code == 200, moved.text
    assert moved.json()["eventTargetCredentialId"] == str(other)
    row = await _row(app_session, world.tenant, made["id"])
    assert row.event_target_credential_id == other
    cursor = await _cursor(app_session, world, made["id"])
    assert cursor is not None and cursor.cursor is None


async def test_a_finished_trigger_gets_another_source_and_filter(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id = await _flow(app_session)
    async with _http() as client:
        other = await client.post(
            "/api/v1/flows",
            json={"spec": _spec(world, _agent_stage("rate", world.agent))},
            headers=_h(world, "root"),
        )
        other_id = other.json()["flowId"]
        made = (
            await _add(
                client,
                world,
                flow_id,
                kind="event",
                cronExpression=None,
                eventSource="core",
                eventType="agent_run.finished",
                eventConfig={"source_agent_id": str(world.agent), "outcome": "any"},
            )
        ).json()
        async with app_session(world.tenant) as db:
            db.add(
                m.EventSourceCursor(
                    tenant_id=world.tenant,
                    trigger_id=uuid.UUID(made["id"]),
                    cursor={"after": "x"},
                )
            )
        hidden = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"eventConfig": {"source_agent_id": str(world.private_agent)}},
            headers=_h(world, "root"),
        )
        changed = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"eventConfig": {"source_agent_id": str(world.agent), "outcome": "failed"}},
            headers=_h(world, "root"),
        )
        flow_run = (
            await _add(
                client,
                world,
                flow_id,
                kind="event",
                cronExpression=None,
                eventSource="core",
                eventType="flow_run.finished",
                eventConfig={"source_flow_id": other_id},
            )
        ).json()
        itself = await client.patch(
            f"/api/v1/flow-triggers/{flow_run['id']}",
            json={"eventConfig": {"source_flow_id": flow_id, "status": "failed"}},
            headers=_h(world, "root"),
        )
        refiltered = await client.patch(
            f"/api/v1/flow-triggers/{flow_run['id']}",
            json={
                "eventConfig": {
                    "source_flow_id": other_id,
                    "status": "rejected",
                    "condition": "$.amount > 5",
                }
            },
            headers=_h(world, "root"),
        )
        no_listener = await client.patch(
            f"/api/v1/flow-triggers/{flow_run['id']}",
            json={"agentId": str(world.agent)},
            headers=_h(world, "root"),
        )
    assert hidden.status_code == 422, hidden.text
    assert changed.status_code == 200, changed.text
    assert changed.json()["eventConfig"]["outcome"] == "failed"
    # Another filter listens from now.
    cursor = await _cursor(app_session, world, made["id"])
    assert cursor is not None and cursor.cursor is None
    assert itself.status_code == 422, itself.text
    assert refiltered.status_code == 200, refiltered.text
    assert refiltered.json()["eventConfig"] == {
        "source_flow_id": other_id,
        "status": "rejected",
        "condition": "$.amount > 5",
    }
    assert no_listener.status_code == 422, no_listener.text


async def test_another_member_changing_the_listener_takes_the_trigger_over(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id, polled, second = await _two_listeners(app_session)
    bert = await _bert(app_session, world)
    async with _http() as client:
        made = await _capa_trigger(client, world, flow_id, polled)
        async with app_session(world.tenant) as db:
            row = await db.get(m.Trigger, uuid.UUID(made["id"]))
            assert row is not None
            row.acts_for_creator = True
        moved = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"agentId": str(second)},
            headers=_h(world, "bert"),
        )
    assert moved.status_code == 200, moved.text
    row = await _row(app_session, world.tenant, made["id"])
    assert row.agent_id == second
    assert row.created_by_member_id == bert and row.acts_for_creator is False


async def test_a_listener_change_that_could_not_start_the_flow_is_refused(
    app_session: AppSessionFactory,
) -> None:
    """The trigger is on, and the new listener's flow version would not
    start as its creator: refused, and it stays as it was."""
    world, flow_id, polled, second = await _two_listeners(app_session)
    async with _http() as client:
        made = await _capa_trigger(client, world, flow_id, polled)
        async with app_session(world.tenant) as db:
            member = await db.get(m.OrgMember, world.root)
            assert member is not None
            member.role_id = None
        refused = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"agentId": str(second)},
            headers=_h(world, "root"),
        )
    assert refused.status_code == 422, refused.text
    row = await _row(app_session, world.tenant, made["id"])
    assert row.agent_id == polled.agent_id


async def test_the_login_a_capa_trigger_listens_on_is_shown_only_to_who_may_change_it(
    app_session: AppSessionFactory,
) -> None:
    world, flow_id, polled = await _capa_flow(app_session)
    async with _http() as client:
        await _capa_trigger(client, world, flow_id, polled)
        by_root = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(world, "root"))
        by_anna = await client.get(f"/api/v1/flows/{flow_id}/triggers", headers=_h(world, "anna"))
    assert by_root.status_code == 200 and by_anna.status_code == 200, by_anna.text
    [writer] = by_root.json()
    [reader] = by_anna.json()
    assert writer["eventTargetCredentialId"] == str(polled.credential_id)
    assert reader["eventTargetCredentialId"] is None
    assert reader["eventTargetOauthConnectionId"] is None


async def test_a_listener_its_settings_are_not_enough_for_takes_it_switched_off(
    app_session: AppSessionFactory,
) -> None:
    """As an agent's trigger created with incomplete settings: the listener
    moves, the trigger is switched off until they are complete, no 422."""
    from oc8.events.sources import register_poller
    from oc8.triggers.service import SETTINGS_INCOMPLETE
    from tests.events.polled import CREDENTIAL_TYPE

    world, flow_id, polled, second = await _two_listeners(app_session)
    async with _http() as client:
        made = await _capa_trigger(
            client, world, flow_id, polled, eventConfig={"folder": "Archive"}
        )
        # The capa now judges these settings as watching nothing.
        register_poller(
            polled.source,
            polled.event_type,
            FakePoller(lambda *_a: (_ for _ in ()).throw(AssertionError("no poll"))),
            credential_type=CREDENTIAL_TYPE,
            check=lambda config: "pick a folder" if config.get("folder") == "Archive" else None,
        )
        moved = await client.patch(
            f"/api/v1/flow-triggers/{made['id']}",
            json={"agentId": str(second)},
            headers=_h(world, "root"),
        )
    assert moved.status_code == 200, moved.text
    body = moved.json()
    assert body["listeningAgentId"] == str(second)
    assert body["enabled"] is False and body["lastSkipReason"] == SETTINGS_INCOMPLETE
    assert body["eventConfig"] == {"folder": "Archive"}
