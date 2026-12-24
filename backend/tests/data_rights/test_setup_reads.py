"""Setting a record rule up shows a person only what they may see: the value of
an example record, and whether a test on one worked."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.guardrails.setup_read import NO_DATA_ACCESS, SetupReadRefused, setup_read
from tests.api.test_agent_guardrails_api import _h, _http
from tests.api.test_agent_guardrails_stage2_api import (
    LISTING,
    _base,
    _from_call_rule,
    _read_body,
    _record_rule,
    _stored,
)
from tests.conftest import AppSessionFactory
from tests.connections.helpers import credential_row, enable_plugin_row
from tests.data_rights.rights import World, in_days, odoo

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

#: What a call of the check path under test sends.
READ = {"model": "account.move", "record_id": 412, "fields": ["amount_total"]}


@dataclass
class Setup:
    """Nora's rules, edited by two administrators of her team."""

    world: World
    team: uuid.UUID
    agent: m.Agent
    ada: uuid.UUID
    ben: uuid.UUID
    jobs: list[Callable[[], Awaitable[None]]]
    reads: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    record: dict[str, Any] = field(default_factory=lambda: {"id": 412, "amount_total": 3240.0})

    async def post(self, path: str, body: dict[str, Any], who: str = "ada") -> Any:
        async with _http() as c:
            return await c.post(
                f"{_base(self.agent.id)}/{path}", json=body, headers=_h(self.world.tenant, who)
            )

    async def save_rule(self, who: str = "ada") -> None:
        body = {"schemaVersion": 1, "basic": "ausgewogen", "rules": [_record_rule()]}
        async with _http() as c:
            r = await c.put(_base(self.agent.id), json=body, headers=_h(self.world.tenant, who))
        assert r.status_code == 200, r.text

    async def status(self, who: str = "ada") -> dict[str, Any]:
        async with _http() as c:
            r = await c.get(_base(self.agent.id), headers=_h(self.world.tenant, who))
        assert r.status_code == 200, r.text
        found: dict[str, Any] = r.json()["rules"][0]["status"]
        return found

    async def run_checks(self) -> None:
        """What a save, a retest or a page view starts in the background."""
        assert self.jobs
        jobs = list(self.jobs)
        self.jobs.clear()
        for job in jobs:
            await job()


@pytest.fixture
async def setup(app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> Any:
    from oc8.guardrails import setup_audit

    world = World(app_session)
    odoo_on = {"enabled": True, "read": True, "modify": True}
    team = await world.team(frame={"tools": {"odoo": odoo_on}})
    agent = await world.agent(
        team,
        narrowing={"tools": {"odoo": odoo_on}},
        definition={},
        guardrails=_stored(own_actions=False),
    )
    await world.system(odoo(world.tenant))
    await enable_plugin_row(app_session, world.tenant, "odoo_mcp")
    await credential_row(app_session, world.tenant, owner=None)
    made = Setup(
        world,
        team,
        agent,
        ada=await world.person("ada", team),
        ben=await world.person("ben", team),
        jobs=[],
    )

    async def call(_conn: uuid.UUID, *, tool: str, arguments: dict[str, Any], **_: Any) -> str:
        made.reads.append((tool, dict(arguments)))
        if tool == "search_records":
            return json.dumps({"records": [{"id": 412}]})
        return json.dumps({"record": made.record})

    async def no_env(*_a: Any, **_kw: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(mcp_pool, "call", call)
    monkeypatch.setattr(mcp_pool, "warm_tools", lambda *_a, **_k: list(LISTING))
    monkeypatch.setattr("oc8.connections.runtime_env.resolve_mcp_env", no_env)
    monkeypatch.setattr("oc8.guardrails.status._spawn", made.jobs.append)
    setup_audit._setup_reads.clear()
    yield made
    setup_audit._setup_reads.clear()


@pytest.mark.parametrize("released", [set(), {"contacts"}], ids=["nothing", "another-area"])
async def test_a_value_is_not_shown_without_a_release(setup: Setup, released: set[str]) -> None:
    await setup.world.release(setup.team, "odoo", released)
    r = await setup.post("record-value", _read_body())
    assert r.status_code == 422, r.text
    # Neither the entity nor anything of the record.
    assert r.json() == {"detail": {"error": NO_DATA_ACCESS}}
    assert setup.reads == []
    async with setup.world.app_session(setup.world.tenant) as db:
        [event] = await db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.action == "agent.guardrail_setup_read")
        )
        assert event.resource["outcome"] == NO_DATA_ACCESS
        assert "3240" not in json.dumps(event.resource)


async def test_a_value_is_shown_with_a_release(setup: Setup) -> None:
    await setup.world.release(setup.team, "odoo", {"accounting"})
    r = await setup.post("record-value", _read_body())
    assert r.status_code == 200, r.text
    assert r.json()["value"] == 3240.0
    assert setup.reads == [("get_record", READ)]


@pytest.mark.parametrize("days", [1, -1])
async def test_an_agent_in_review_is_set_up_as_before(setup: Setup, days: int) -> None:
    await setup.world.change(m.Agent, setup.agent.id, data_rights_review_until=in_days(days))
    r = await setup.post("record-value", _read_body())
    assert r.status_code == (200 if days > 0 else 422), r.text


async def test_an_own_login_does_not_lift_a_read_with_the_organisations(setup: Setup) -> None:
    await credential_row(setup.world.app_session, setup.world.tenant, owner=setup.ada, name="Mine")
    r = await setup.post("record-value", _read_body())
    assert r.json()["detail"] == {"error": NO_DATA_ACCESS}
    assert setup.reads == []


async def test_nobody_known_reads_nothing(setup: Setup) -> None:
    """Not even while the agent's review runs: a run is somebody's, a setup
    read without a person is not."""
    await setup.world.change(m.Agent, setup.agent.id, data_rights_review_until=in_days(1))
    gone = await setup.world.person("gone", setup.team)
    await setup.world.change(m.OrgMember, gone, deleted_at=in_days(-1))
    for member_id in (None, uuid.uuid4(), gone):
        async with setup.world.app_session(setup.world.tenant) as db:
            agent = await db.get(m.Agent, setup.agent.id)
            assert agent is not None
            with pytest.raises(SetupReadRefused) as caught:
                await setup_read(
                    db,
                    agent,
                    member_id=member_id,
                    connection="odoo",
                    tool="get_record",
                    arguments=READ,
                )
        assert caught.value.reason == NO_DATA_ACCESS
    assert setup.reads == []


@pytest.mark.parametrize("path", ["record-sample", "record-value"])
async def test_no_record_is_read_without_the_right_to_it(setup: Setup, path: str) -> None:
    """Whatever is stored, and whichever record is named, the answer is the
    same: one that differs would say what the record holds."""
    records: list[dict[str, Any]] = [
        {"id": 412, "partner_id": [7, "Deco"], "line_ids": [1, 2]},
        {"id": 412, "partner_id": False, "line_ids": []},
        {"id": 5},
        {},
    ]
    answers = set()
    for record in records:
        setup.record = record
        for example in (412, 5, 999_999, "gone"):
            r = await setup.post(path, _read_body() | {"exampleId": example})
            answers.add((r.status_code, r.content))
    [(code, content)] = answers
    assert (code, json.loads(content)) == (422, {"detail": {"error": NO_DATA_ACCESS}})
    assert setup.reads == []
    async with setup.world.app_session(setup.world.tenant) as db:
        found = await db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.action == "agent.guardrail_setup_read")
        )
        assert len({json.dumps(e.resource, sort_keys=True) for e in found}) == 1


async def test_a_sample_is_read_with_a_release(setup: Setup) -> None:
    await setup.world.release_agent(setup.agent, "odoo", {"all"}, setup.team)
    setup.record = {"id": 412, "amount_total": 3240.0, "ref": False}
    r = await setup.post("record-sample", _read_body(field=""))
    assert r.status_code == 200, r.text
    assert r.json() == [
        {"path": "record.id", "type": "number"},
        {"path": "record.amount_total", "type": "number"},
        {"path": "record.ref", "type": None},
    ]


@pytest.fixture
def schema_reads(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The system describes its fields in a resource; the ones read."""
    from oc8.guardrails import record_source

    uris: list[str] = []
    declared = record_source.lookup_spec

    def with_schema(config: Any) -> Any:
        spec = declared(config)
        update = {"schema_resource": "odoo://{entity}/fields", "schema_path": "fields"}
        return spec.model_copy(update=update) if spec is not None else None

    async def read_resource(_conn: uuid.UUID, *, uri: str, **_: Any) -> str:
        uris.append(uri)
        return json.dumps({"fields": {"amount_total": {"string": "Total", "type": "monetary"}}})

    monkeypatch.setattr(record_source, "lookup_spec", with_schema)
    monkeypatch.setattr(mcp_pool, "read_resource", read_resource)
    return uris


async def test_the_schemas_field_names_need_no_release(
    setup: Setup, schema_reads: list[str]
) -> None:
    body = {"connection": "odoo", "tool": "update_record", "entity": "account.move"}
    r = await setup.post("record-fields", body)
    assert r.status_code == 200, r.text
    assert [(f["label"], f["type"]) for f in r.json()] == [("Total", "number")]
    assert schema_reads == ["odoo://account.move/fields"]
    assert setup.reads == []


@pytest.mark.parametrize(
    "entity",
    ["account.move/record/412?", "account.move/412#", "../x", "a%2Fb", "account.move\n"],
)
async def test_only_the_declared_schema_resource_is_read(
    setup: Setup, schema_reads: list[str], entity: str
) -> None:
    """The entity goes into the address: it must not lead elsewhere."""
    from oc8.copilot.guardrail_rules import record_fields_text

    r = await setup.post(
        "record-fields", {"connection": "odoo", "tool": "update_record", "entity": entity}
    )
    assert r.json() == []
    async with setup.world.app_session(setup.world.tenant) as db:
        agent = await db.get_one(m.Agent, setup.agent.id)
        text = await record_fields_text(
            db, agent, connection="odoo", tool="update_record", entity=entity, field=None
        )
    assert "This system lists no fields for that action" in text
    assert schema_reads == []


async def test_a_rule_is_not_tested_for_somebody_without_a_release(setup: Setup) -> None:
    await setup.save_rule()
    await setup.run_checks()
    found = await setup.status()
    assert found["check"] == "uncheckable"
    assert found["detail"] == {"reason": "test_failed", "failure": NO_DATA_ACCESS}
    assert found["checkPath"] is None
    assert setup.reads == []


async def test_a_rule_is_tested_for_somebody_with_a_release(setup: Setup) -> None:
    await setup.world.release(setup.team, "odoo", {"accounting"})
    await setup.save_rule()
    await setup.run_checks()
    found = await setup.status()
    assert found["check"] == "checkable"
    assert found["checkPath"][0]["value"] == 3240.0
    assert [tool for tool, _ in setup.reads] == ["search_records", "get_record"]


async def _leaves(setup: Setup, who: uuid.UUID) -> None:
    """Takes the seat of one of the two away; the other keeps the release."""
    async with setup.world.app_session(setup.world.tenant) as db:
        seat = await db.scalar(
            select(m.OrgMemberDepartment).where(m.OrgMemberDepartment.member_id == who)
        )
        await db.delete(seat)


async def test_a_retest_is_judged_for_whoever_asks_for_it(setup: Setup) -> None:
    await setup.world.release(setup.team, "odoo", {"accounting"})
    await _leaves(setup, setup.ben)
    await setup.save_rule("ada")
    setup.jobs.clear()
    r = await setup.post("rules/rec/retest", {"exampleId": 412}, who="ben")
    assert r.status_code == 204, r.text
    await setup.run_checks()
    assert (await setup.status())["detail"]["failure"] == NO_DATA_ACCESS
    assert setup.reads == []
    await setup.post("rules/rec/retest", {"exampleId": 412}, who="ada")
    await setup.run_checks()
    assert (await setup.status())["check"] == "checkable"


async def test_a_tested_value_is_shown_only_to_who_may_see_it(setup: Setup) -> None:
    """Both may edit the agent; the value the test compared is the record's,
    and the example names it."""
    await setup.world.release(setup.team, "odoo", {"accounting"})
    await _leaves(setup, setup.ben)
    await setup.save_rule("ada")
    await setup.run_checks()
    [mine] = (await setup.status("ada"))["checkPath"]
    [theirs] = (await setup.status("ben"))["checkPath"]
    assert mine["value"] == 3240.0
    assert mine["exampleId"] == 412
    assert theirs == {**mine, "value": None, "exampleId": None}


async def test_the_example_of_an_empty_field_is_hidden_too(setup: Setup) -> None:
    await setup.world.release(setup.team, "odoo", {"accounting"})
    await _leaves(setup, setup.ben)
    await setup.save_rule("ada")
    await setup.run_checks()
    async with setup.world.app_session(setup.world.tenant) as db:
        row = (await db.scalars(select(m.AgentGuardrailRuleStatus))).one()
        assert row.check_path is not None
        [item] = row.check_path["conditions"]
        row.check_path = {"conditions": [{**item, "value": None}]}
    [mine] = (await setup.status("ada"))["checkPath"]
    [theirs] = (await setup.status("ben"))["checkPath"]
    assert (mine["exampleId"], theirs["exampleId"]) == (412, None)


async def test_the_chosen_example_is_shown_only_to_who_may_see_it(setup: Setup) -> None:
    """The example and the kind of record a person names for a test, while it
    waits: as the tested one, hidden from an editor who may not see it."""
    stored = _stored(own_actions=False)
    stored["rules"] = [_from_call_rule()]
    await setup.world.change(m.Agent, setup.agent.id, guardrails=stored)
    await setup.world.release(setup.team, "odoo", {"accounting"})
    await _leaves(setup, setup.ben)
    r = await setup.post("rules/rec/retest", {"exampleId": 412, "entity": "account.move"})
    assert r.status_code == 204, r.text
    waiting = {"reason": "test_pending"}
    mine, theirs = await setup.status("ada"), await setup.status("ben")
    assert mine["detail"] == {**waiting, "example_id": 412, "entity": "account.move"}
    assert theirs["detail"] == waiting
    assert mine["check"] == theirs["check"] == "pending"


async def test_the_audit_names_no_record(setup: Setup) -> None:
    """It is read by people without a release: who, which rule and field, and
    the outcome, but neither the value nor the example."""
    await setup.world.release_agent(setup.agent, "odoo", {"all"}, setup.team)
    await setup.save_rule("ada")
    await setup.run_checks()
    await setup.post("record-value", _read_body())
    await setup.post("record-sample", _read_body(field=""))
    await setup.post("rules/rec/retest", {"exampleId": 412})
    async with setup.world.app_session(setup.world.tenant) as db:
        found = await db.scalars(
            select(m.AuditEvent).where(
                m.AuditEvent.action.startswith("agent.guardrail_", autoescape=True)
            )
        )
        events = {(e.action, e.resource.get("endpoint")): e.resource for e in found}
    assert set(events) == {
        ("agent.guardrail_rule.tested", None),
        ("agent.guardrail_setup_read", "record_value"),
        ("agent.guardrail_setup_read", "record_sample"),
        ("agent.guardrail_rule.retested", None),
    }
    tested = events["agent.guardrail_rule.tested", None]
    assert (tested["asked_by"], tested["rule_id"], tested["ok"]) == (str(setup.ada), "rec", True)
    assert tested["conditions"][0]["field"] == "record.amount_total"
    for resource in events.values():
        said = json.dumps(
            {k: v for k, v in resource.items() if k not in ("agent_id", "asked_by", "rule_hash")}
        )
        assert not any(told in said for told in ("412", "3240", "example_id"))


async def test_a_page_view_tests_for_the_person_who_saved(setup: Setup) -> None:
    """The background check of Ada's save was lost and Ben opens the page: the
    test stays hers, and nobody reads there whose it is."""
    await setup.world.release(setup.team, "odoo", {"accounting"})
    await _leaves(setup, setup.ben)
    await setup.save_rule("ada")
    setup.jobs.clear()
    async with setup.world.app_session(setup.world.tenant) as db:
        row = await db.scalar(select(m.AgentGuardrailRuleStatus))
        assert row is not None
        row.updated_at = in_days(-1)
    for who in ("ben", "ada"):
        shown = await setup.status(who)
        assert shown["check"] == "pending"
        assert str(setup.ada) not in json.dumps(shown)
    await setup.run_checks()
    assert (await setup.status("ada"))["check"] == "checkable"


async def test_a_rule_the_copilot_saves_is_tested_for_the_person_who_confirmed(
    setup: Setup,
) -> None:
    from oc8.copilot.guardrail_rules import RuleInput, apply_rules
    from oc8.guardrails.status import refresh_statuses

    rule = _stored(_record_rule())["rules"][0]
    raw = {k: v for k, v in rule.items() if k in ("id", "scope", "state", "conditions")}
    await setup.world.release(setup.team, "odoo", {"accounting"})
    await _leaves(setup, setup.ben)
    for member_id, check in ((setup.ben, "uncheckable"), (setup.ada, "checkable")):
        # Another rule each time: a version keeps its first verdict.
        raw["conditions"][0]["value"] += 1
        async with setup.world.app_session(setup.world.tenant) as db:
            agent = await db.get(m.Agent, setup.agent.id)
            assert agent is not None
            await apply_rules(
                db,
                agent,
                basic=None,
                upsert=[RuleInput.model_validate(raw)],
                remove=[],
                actor_member_id=member_id,
            )
        async with setup.world.app_session(setup.world.tenant) as db:
            await refresh_statuses(db, tenant_id=setup.world.tenant, agent_id=setup.agent.id)
        assert (await setup.status())["check"] == check
