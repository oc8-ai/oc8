"""What one tool call stands for (`agent.bulk_calls`), and what is counted per
record because of it. The seams here are a made-up vendor's: the core reads
only what a connection declares."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from tests.conftest import AppSessionFactory

from oc8 import models as m
from oc8.agent.blast_radius import LIMITS_KEY, RECORDS_PER_RUN, records_touched
from oc8.agent.bulk_calls import (
    bulk_call,
    call_effects,
    changed_records,
    counted_limits,
    linked_deletes,
    record_identities,
)
from oc8.agent.claims import claim_record, claim_records
from oc8.agent.harness.stages.b_authorize import authorize
from oc8.agent.harness.stages.b_blast_radius import check_blast_radius
from oc8.agent.harness.stages.b_direct_access import DirectAccessView
from oc8.agent.harness.stages.b_risk_tier import card_tier, classify_tier
from oc8.agent.usage_limits import give_back, take
from oc8.authz.pdp import Effect, ToolPolicy, UsageLimit
from oc8.capas.manifest import ToolPackConnection
from oc8.modelrouter import ToolCall

CONFIG: dict[str, Any] = {
    "bulk_tools": {
        "make_many": {"single": "make", "items": "rows", "item_as": "values"},
        "change_many": {
            "single": "change",
            "items": "changes",
            "item_fields": {"id": "ref", "set": "values"},
            "ids": "refs",
            "id_as": "ref",
        },
    },
    "linked_deletes": {
        "tool": "erase",
        "arguments": {"make": "values", "change": "values"},
        "delete": [2],
        "unlink": [3, 5, 6],
        "nested": [0, 1],
        "plain": [4],
        "names_one": [2, 3],
        "list_fields": {"*": ["*_list"], "order": ["parts"]},
        "link_only": {"order": ["tag_list", "row_list.tag_list"]},
    },
    "focus_spec": {"entity_field": "kind", "id_fields": ["ref"]},
    "value_spec": {"direct_fields": ["amount"]},
}
SCOPES = {
    "read": ["look"],
    "modify": ["make", "change", "erase", "make_many", "change_many"],
}
FOCUS = CONFIG["focus_spec"]


def _many(*amounts: float) -> dict[str, Any]:
    return {"kind": "order", "rows": [{"amount": a} for a in amounts]}


def test_a_bulk_call_reads_as_the_single_calls_it_stands_for() -> None:
    each = {"kind": "k", "changes": [{"id": 1, "set": {"a": 1}}, {"id": 2, "set": {}}]}
    call = bulk_call(CONFIG, "change_many", each)
    assert call is not None and call.single == "change"
    assert call.calls == (
        {"kind": "k", "ref": 1, "values": {"a": 1}},
        {"kind": "k", "ref": 2, "values": {}},
    )
    same = {"kind": "k", "refs": [1, 2, 1], "values": {"a": 1}, "changes": None}
    call = bulk_call(CONFIG, "change_many", same)
    assert call is not None and [c["ref"] for c in call.calls] == [1, 2]
    assert bulk_call(CONFIG, "change", {"ref": 1}) is None
    assert bulk_call({}, "change_many", each) is None


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"rows": []},
        {"rows": {"a": 1}},
        {"rows": [{"a": 1}, "b"]},
        {"rows": [{}] * 101},
        {"rows": [{"a": 1}], "values": {"b": 2}},
    ],
)
def test_a_bulk_call_that_cannot_be_read_is_unclear(arguments: dict[str, Any]) -> None:
    call = bulk_call(CONFIG, "make_many", arguments)
    assert call is not None and call.unclear and call.calls == ()


DEEP: dict[str, Any] = {"a": 1}
for _ in range(25):
    DEEP = {"row_list": [[0, 0, DEEP]]}


@pytest.mark.parametrize(
    ("values", "deletes"),
    [
        ({"row_list": [[2, 1]]}, 1),
        ({"row_list": [[2, 1], [2, 2], [4, 3]]}, 2),
        ({"row_list": [[3, 1]]}, 1),
        ({"row_list": [1, 2]}, 1),
        ({"row_list": False}, 1),
        ({"row_list": ""}, 1),
        ({"parts": None}, 1),
        ({"row_list": [[1, 1, {"row_list": [[0, 0, {"row_list": [[2, 1]]}]]}]]}, 1),
        ({"row_list": [[1, 1, {"tag_list": [[2, 1]]}]]}, 1),
        # Forms nobody declared.
        ({"row_list": [[7, 1]]}, 1),
        ({"row_list": [[True, 1, {}]]}, 1),
        ({"row_list": [[4.0, 1]]}, 1),
        ({"row_list": ["2,1"]}, 1),
        ({"row_list": [{"id": 1}]}, 1),
        ({"row_list": [[0, 0, "x"]]}, 1),
        ("{}", 1),
        (DEEP, 1),
        # Nothing is deleted.
        ({"row_list": []}, 0),
        ({"row_list": [[0, 0, {"a": 1}], [1, 2, {"tag_list": [[6, 0, [1]]]}], [4, 3]]}, 0),
        ({"tag_list": [[5]], "name": False, "note": None}, 0),
    ],
)
def test_what_counts_as_deleting_linked_records(values: Any, deletes: int) -> None:
    arguments = {"kind": "order", "ref": 1, "values": values}
    assert linked_deletes(CONFIG, "change", arguments) == deletes
    assert linked_deletes({}, "change", arguments) == 0
    assert linked_deletes(CONFIG, "look", arguments) == 0
    if isinstance(values, dict):
        many = {"kind": "order", "rows": [{"a": 1}, values]}
        assert linked_deletes(CONFIG, "make_many", many) == deletes


@pytest.mark.parametrize(
    ("values", "told"),
    [
        ({"row_list": [[2, 1]]}, "It also deletes 1 linked record."),
        ({"row_list": [[2, 1], [3, 2, 0], [4, 3]]}, "It also deletes 2 linked records."),
        ({"row_list": [[2, 1], [2, 1]]}, "It also deletes 1 linked record."),
        ({"row_list": [[1, 1, {"row_list": [[2, 1]]}], [2, 1]]}, "It also deletes 2 linked"),
        # How many are in the list is not in the call.
        ({"row_list": [[5]]}, "It also deletes linked records."),
        ({"row_list": [[5, 7, 0]]}, "It also deletes linked records."),
        ({"row_list": [[2, 1], [6, 0, [4]]]}, "It also deletes linked records."),
        ({"row_list": [4, 5]}, "It also deletes linked records."),
        ({"row_list": False}, "It also deletes linked records."),
        ({"row_list": [[2]]}, "It also deletes linked records."),
        ({"row_list": [[4, 3]]}, ""),
    ],
)
def test_the_number_of_deletes_is_told_when_it_is_known(values: Any, told: str) -> None:
    effects = call_effects(CONFIG, "change", {"kind": "order", "ref": 1, "values": values})
    assert effects.sentence().startswith(told) and bool(effects.sentence()) == bool(told)
    context = effects.as_context()
    assert context.get("deletes_linked", False) is bool(told)
    number = next((int(w) for w in told.split() if w.isdigit()), None)
    assert context.get("deletes_count") == number
    # The same line, deleted by one call on two records, is one line.
    many = {"kind": "order", "refs": [1, 2], "values": values}
    assert call_effects(CONFIG, "change_many", many).as_context().get("deletes_count") == number


def test_without_the_declaration_no_number_is_told() -> None:
    seam = {k: v for k, v in CONFIG["linked_deletes"].items() if k != "names_one"}
    arguments = {"kind": "order", "ref": 1, "values": {"row_list": [[2, 1]]}}
    effects = call_effects({**CONFIG, "linked_deletes": seam}, "change", arguments)
    assert effects.sentence() == "It also deletes linked records."


def test_link_only_fields_count_only_on_the_entity_that_has_them() -> None:
    arguments = {"kind": "other", "ref": 1, "values": {"tag_list": [[5]]}}
    assert linked_deletes(CONFIG, "change", arguments) == 1


def test_a_seam_nobody_can_read_fails_closed() -> None:
    broken = {"linked_deletes": {"tool": "erase"}, "bulk_tools": {"b": {"single": "change"}}}
    assert linked_deletes(broken, "change", {"values": {}}) == 1
    call = bulk_call(broken, "b", {})
    assert call is not None and call.unclear


def test_the_records_of_a_call() -> None:
    call = {"kind": "k", "refs": [1, 2, "2"], "values": {}}
    assert record_identities("change_many", call, FOCUS, CONFIG) == (("k", "1"), ("k", "2"))
    run = uuid.uuid4()
    new = changed_records("make_many", _many(1, 1), FOCUS, CONFIG, run_id=run)
    assert len(set(new)) == 2
    assert new == changed_records("make_many", _many(1, 1), FOCUS, CONFIG, run_id=run)
    # One created record still counts nothing, as before.
    single = {"kind": "k", "values": {}}
    assert changed_records("make", single, FOCUS, CONFIG, run_id=run) == ()


@pytest.mark.parametrize("key", ["ref", "other"])
def test_every_record_counts_whatever_stands_beside_the_list(key: str) -> None:
    """An id field beside the list, or one that names no single record, would
    give many records one identity."""
    config = {**CONFIG, "focus_spec": {**FOCUS, "id_fields": ["other", "ref"]}}
    each = [{"id": 1, "set": {}}, {"id": 2, "set": {}}]
    for tool, arguments in (
        ("make_many", {"rows": [{}, {}], key: 9}),
        ("change_many", {"changes": each, key: 9}),
        ("change_many", {"refs": [1, 2], "values": {}, key: 9}),
        ("change_many", {"changes": [{"id": [1, 2], "set": {}}]}),
    ):
        call = bulk_call(config, tool, arguments)
        assert call is not None and call.unclear, (tool, arguments)


def test_the_effects_a_person_is_told() -> None:
    effects = call_effects(CONFIG, "make_many", _many(400, 400, 400))
    assert effects.sentence() == ("This one call changes 3 records with a total value of 1,200.00.")
    partial = call_effects(CONFIG, "make_many", {"rows": [{"amount": 5}, {"note": "?"}]})
    assert "at least 5.00" in partial.sentence()
    assert call_effects(CONFIG, "change", {"ref": 1, "values": {"a": 1}}).sentence() == ""


def test_usage_limits_count_what_the_call_stands_for() -> None:
    limits = {
        "make": (UsageLimit(("make",), 3, "day"),),
        "make_many": (UsageLimit(("make_many",), 9, "day"),),
        "erase": (UsageLimit(("erase",), 5, "day"),),
    }

    def of(tool: str) -> tuple[UsageLimit, ...]:
        return limits.get(tool, ())

    def costs(tool: str, arguments: dict[str, Any], config: dict[str, Any] = CONFIG) -> Any:
        found = counted_limits(of, config=config, tool=tool, arguments=arguments)
        return {limit.tools[0]: limit.cost for limit in found}

    assert costs("make_many", _many(1, 1)) == {"make": 2, "make_many": 1}
    deleting = {"kind": "order", "values": {"row_list": [[2, 1], [2, 2]]}}
    assert costs("make", deleting) == {"make": 1, "erase": 2}
    assert counted_limits(of, config={}, tool="make", arguments=deleting) == limits["make"]


def test_a_nested_delete_shows_the_delete_tier_on_the_card() -> None:
    config = {**CONFIG, "destructive_tools": ["erase"]}
    call = {"kind": "order", "ref": 1, "values": {"row_list": [[2, 1]]}}
    assert card_tier("write", "change", call, scopes=SCOPES, config=config) == "destructive"
    plain = {**call, "values": {}}
    assert card_tier("write", "change", plain, scopes=SCOPES, config=config) == "write"
    outward = {**CONFIG, "outward_tools": ["make"]}
    tier = classify_tier(
        "make_many", scopes=SCOPES, config=outward, annotations=None, arguments=None, core=False
    )
    assert tier == "outward"


def test_the_copilots_direct_access_judges_every_single_call() -> None:
    # Imported here: at the top it would start an import cycle at collection.
    from tests.guardrails.runtime_helpers import guardrails_for

    copilot = m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="Copilot",
        is_tenant_assistant=True,
        narrowing={},
        presentation={},
    )

    def decide(policy: ToolPolicy, tool: str, arguments: dict[str, Any], config: Any) -> Effect:
        view = DirectAccessView(
            member_id=uuid.uuid4(), granted={"things": ((uuid.uuid4(), policy),)}
        )
        return authorize(
            copilot,
            ToolCall(id="c", name=tool, arguments=arguments),
            frame={},
            guardrails=guardrails_for({}),
            tier="write",
            input_schema=None,
            connection_key="things",
            tool_scopes=SCOPES,
            direct_access=view,
            value_spec=CONFIG["value_spec"],
            config=config,
        ).effect

    base: dict[str, Any] = {"enabled": True, "read": True, "modify": True}
    asks = ToolPolicy(**base, approval_actions=frozenset({"make"}))
    assert decide(asks, "make_many", _many(1), CONFIG) is Effect.REQUIRE_APPROVAL
    assert decide(asks, "make_many", _many(1), {}) is Effect.ALLOW
    only = ToolPolicy(**base, only=frozenset({"make"}))
    assert decide(only, "make_many", _many(1), CONFIG) is Effect.DENY
    capped = ToolPolicy(**base, approval_eur=1000)
    assert decide(capped, "make_many", _many(400, 400, 400), CONFIG) is Effect.REQUIRE_APPROVAL
    assert decide(capped, "make_many", _many(300, 300), CONFIG) is Effect.ALLOW
    erases = ToolPolicy(**base, approval_actions=frozenset({"erase"}))
    nested = {"kind": "order", "ref": 1, "values": {"row_list": [[2, 1]]}}
    assert decide(erases, "change", nested, CONFIG) is Effect.REQUIRE_APPROVAL


# ------------------------------------------------------------- the manifest


def _connection(config: dict[str, Any]) -> ToolPackConnection:
    return ToolPackConnection(name="things", server_url="", scopes=SCOPES, config=config)


def test_a_manifest_with_the_seams_is_read_in_full() -> None:
    assert _connection(CONFIG).config == CONFIG


@pytest.mark.parametrize(
    "config",
    [
        {"bulk_tools": []},
        {"bulk_tools": {"make_many": {"single": "make", "items": "rows"}}},
        {"bulk_tools": {"make_many": {"single": "mkae", "items": "rows", "item_as": "values"}}},
        {
            "bulk_tools": {
                "make_many": {"single": "change_many", "items": "rows", "item_as": "values"},
                "change_many": {"single": "change", "items": "rows", "item_as": "values"},
            }
        },
        {**CONFIG, "outward_tools": ["make"]},
        {"linked_deletes": {**CONFIG["linked_deletes"], "tool": "gone"}},
        {"linked_deletes": {"tool": "erase"}},
    ],
)
def test_a_manifest_with_an_unusable_seam_is_refused(config: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _connection(config)


# ----------------------------------------------------------- counts in the database


async def _run(db: Any, tenant: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    dept = m.Department(tenant_id=tenant, name="D", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="A")
    db.add(agent)
    await db.flush()
    run = m.AgentRun(tenant_id=tenant, agent_id=agent.id, state="running", context={})
    db.add(run)
    await db.flush()
    return agent.id, run.id


@pytest.mark.asyncio
async def test_a_bulk_call_claims_every_record_or_none(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        other_agent, other = await _run(db, tenant)
        agent, run = await _run(db, tenant)
        await claim_record(
            db,
            tenant_id=tenant,
            entity="k",
            record_ref="2",
            run_id=other,
            agent_id=other_agent,
        )
        wanted = [("k", "3"), ("k", "2"), ("k", "1")]
        taken = await claim_records(
            db, tenant_id=tenant, identities=wanted, run_id=run, agent_id=agent
        )
        assert taken is not None and taken[0] == ("k", "2")
        assert await records_touched(db, tenant_id=tenant, run_id=run) == 0
        free = [("k", "3"), ("k", "1")]
        assert (
            await claim_records(db, tenant_id=tenant, identities=free, run_id=run, agent_id=agent)
            is None
        )
        assert await records_touched(db, tenant_id=tenant, run_id=run) == 2
        # Two are this run's already: only new ones use up the room.
        frame = {LIMITS_KEY: {RECORDS_PER_RUN: 3}}
        for refs, refused in (("13", False), ("134", False), ("1345", True)):
            told = await check_blast_radius(
                db,
                tenant_id=tenant,
                run_id=run,
                frame=frame,
                identities=[("k", ref) for ref in refs],
            )
            assert (told is not None) is refused, refs
        assert told is not None and "would change 2 records" in told


@pytest.mark.asyncio
async def test_a_usage_limit_takes_and_gives_back_every_record(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    (limit,) = counted_limits(
        lambda tool: (UsageLimit(("make",), 4, "day"),) if tool == "make" else (),
        config=CONFIG,
        tool="make_many",
        arguments=_many(1, 1, 1),
    )
    async with app_session(tenant) as db:
        agent, _run_id = await _run(db, tenant)
        await db.commit()
    counted = select(m.ToolUsageCounter.count)
    now = dt.datetime.now(dt.UTC)
    call: dict[str, Any] = {
        "tenant_id": tenant,
        "agent_id": agent,
        "tool_key": "things",
        "limit": limit,
        "now": now,
    }
    async with app_session(tenant) as db:
        assert await take(db, **call)
        assert (await db.execute(counted)).scalars().all() == [3]
        assert not await take(db, **call), "three more do not fit"
        assert (await db.execute(counted)).scalars().all() == [3]
        await give_back(db, **call)
        assert (await db.execute(counted)).scalars().all() == [0]
