"""propose_agent's flat shape (small models) expands into exactly the
operations the explicit form carries, and is judged by the same parser."""

from __future__ import annotations

import uuid
from typing import Any

import jsonschema
import pytest

from oc8.agent.control_tools import PROPOSE_AGENT
from oc8.copilot.builder_ops import (
    BuilderInvalid,
    builder_operation_data,
    flat_operations,
    parse_builder_operations,
    proposal_operations,
)

DEPT = str(uuid.uuid4())
MODEL = str(uuid.uuid4())
SKILL = str(uuid.uuid4())
FRAME = {"tools": {"odoo": {"enabled": True, "read": True, "modify": False}}}
MISSION = "Prüft jeden Morgen offene Rechnungen."
ODOO = {"enabled": True, "read": True, "modify": True}
RULE = {
    "id": "invoice",
    "scope": {"connection": "odoo", "tool": "create_invoice"},
    "state": "approval",
}


def _flat(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "departmentId": DEPT,
        "name": "Rechnungsprüfer",
        "roleTitle": "Buchhaltung",
        "mission": MISSION,
        "modelId": MODEL,
        "skillIds": [SKILL],
        "schedule": "0 7 * * 1-5",
        "systems": ["odoo"],
        "basic": "vorsichtig",
        "rules": [RULE],
    }
    fields.update(overrides)
    return fields


def _explicit() -> list[dict[str, Any]]:
    return [
        {
            "type": "agent.create",
            "ref": "$new",
            "departmentId": DEPT,
            "name": "Rechnungsprüfer",
            "roleTitle": "Buchhaltung",
            "mission": MISSION,
            "guardrails": {"rules": [RULE], "basic": "vorsichtig"},
        },
        {"type": "agent.model.switch", "agentRef": "$new", "modelConfigId": MODEL},
        {"type": "agent.skill.assign", "agentRef": "$new", "skillVersionId": SKILL},
        {
            "type": "trigger.create",
            "agentRef": "$new",
            "kind": "cron",
            "cronExpression": "0 7 * * 1-5",
            "taskText": MISSION,
        },
        {
            "type": "agent.narrowing.set",
            "agentRef": "$new",
            "narrowing": {"tools": {"odoo": ODOO}},
        },
    ]


def _stored(raw: object) -> list[dict[str, Any]]:
    return [builder_operation_data(s) for s in parse_builder_operations(raw)]


def _code(raw: object) -> tuple[str, int | None]:
    with pytest.raises(BuilderInvalid) as caught:
        parse_builder_operations(raw)
    return caught.value.code, caught.value.step


def test_the_schema_is_valid_json_schema_and_accepts_both_shapes() -> None:
    schema = PROPOSE_AGENT.parameters
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    validator.validate(_flat())
    validator.validate({"operations": _explicit()})
    with pytest.raises(jsonschema.ValidationError):
        validator.validate({"operations": [{"type": "department.create", "name": "X"}]})
    with pytest.raises(jsonschema.ValidationError):
        validator.validate({"operations": [{**_explicit()[1], "agentRef": "$other"}]})


def test_the_schema_stays_within_what_every_provider_takes() -> None:
    """No oneOf/anyOf/allOf anywhere -- no other tool schema here uses them, and
    the Ollama path forwards nested schemas only as an opaque blob."""

    def keys(node: object) -> set[str]:
        if isinstance(node, dict):
            return set(node) | {k for v in node.values() for k in keys(v)}
        if isinstance(node, list):
            return {k for v in node for k in keys(v)}
        return set()

    assert not keys(PROPOSE_AGENT.parameters) & {"oneOf", "anyOf", "allOf", "$ref"}
    assert PROPOSE_AGENT.parameters["type"] == "object"


def test_the_flat_form_expands_to_the_explicit_operations() -> None:
    assert flat_operations(_flat(), frame=FRAME) == _explicit()
    assert _stored(proposal_operations(_flat(), frame=FRAME)) == _stored(_explicit())


def test_a_schedule_can_name_its_timezone() -> None:
    """Without one the trigger takes the organisation's when it is created."""
    explicit = _explicit()
    explicit[3] = {**explicit[3], "timezone": "America/New_York"}
    flat = _flat(timezone="America/New_York")
    assert flat_operations(flat, frame=FRAME) == explicit
    assert _stored(proposal_operations(flat, frame=FRAME))[3]["timezone"] == "America/New_York"
    assert _stored(_explicit())[3].get("timezone") is None
    jsonschema.Draft202012Validator(PROPOSE_AGENT.parameters).validate(flat)
    jsonschema.Draft202012Validator(PROPOSE_AGENT.parameters).validate({"operations": explicit})


def test_the_schedule_texts_ask_for_local_time_not_utc() -> None:
    from oc8.agent.control_tools import _BUILDER_OPERATION

    schedule = PROPOSE_AGENT.parameters["properties"]["schedule"]["description"]
    cron = _BUILDER_OPERATION["properties"]["cronExpression"]["description"]
    for text in (schedule, cron):
        assert "UTC" not in text
        assert "local time" in text
    assert "timezone" in PROPOSE_AGENT.parameters["properties"]
    assert "timezone" in _BUILDER_OPERATION["properties"]


def test_a_flat_event_trigger_and_an_own_task_text() -> None:
    ops = flat_operations(
        _flat(schedule=None, eventSource="odoo", eventType="invoice.created", taskText="Prüfe sie.")
    )
    (trigger,) = [op for op in ops if op["type"] == "trigger.create"]
    assert trigger == {
        "type": "trigger.create",
        "agentRef": "$new",
        "kind": "event",
        "eventSource": "odoo",
        "eventType": "invoice.created",
        "taskText": "Prüfe sie.",
    }
    _stored(ops)


def test_left_out_optional_fields_add_no_steps() -> None:
    ops = flat_operations(
        {"departmentId": DEPT, "name": "X", "mission": "Y", "modelId": None, "skillIds": []}
    )
    assert [op["type"] for op in ops] == ["agent.create"]
    assert flat_operations(_flat(skillIds=SKILL))[2]["skillVersionId"] == SKILL, "one id"


def test_a_system_is_only_assigned() -> None:
    """A narrowing only assigns (`guardrails.assignment`): what the agent may
    do on a system is its rules -- the department's, which it starts from,
    and its own."""
    ops = flat_operations(_flat(rules=None, basic=None), frame=FRAME)
    assert ops[-1]["narrowing"] == {"tools": {"odoo": ODOO}}
    assert "guardrails" not in ops[0]


@pytest.mark.parametrize("frame", [None, {"tools": {"microsoft365": {"enabled": True}}}])
def test_a_system_the_frame_does_not_list_may_read_but_not_change(
    frame: dict[str, Any] | None,
) -> None:
    """An agent-exclusive grant: reading on, changes off until a person allows
    them on the agent's page -- as a rule of its own."""
    ops = flat_operations(_flat(rules=None, basic=None), frame=frame)
    assert ops[-1]["narrowing"] == {"tools": {"odoo": ODOO}}
    assert ops[0]["guardrails"] == {
        "rules": [
            {
                "id": "oc8-system-odoo-change",
                "scope": {"connection": "odoo", "kind": "change"},
                "state": "never",
            }
        ]
    }
    _stored(ops)


@pytest.mark.parametrize(
    ("flat", "explicit_step"),
    [
        ({"name": None}, {"name": None}),
        ({"departmentId": "not-an-id"}, {"departmentId": "not-an-id"}),
        ({"name": "x" * 201}, {"name": "x" * 201}),
    ],
)
def test_a_bad_create_field_is_refused_like_the_explicit_form(
    flat: dict[str, Any], explicit_step: dict[str, Any]
) -> None:
    explicit = _explicit()
    explicit[0] = {k: v for k, v in {**explicit[0], **explicit_step}.items() if v is not None}
    expected = _code(explicit)
    assert expected == ("invalid", 0)
    assert _code(proposal_operations(_flat(**flat), frame=FRAME)) == expected


@pytest.mark.parametrize(
    ("flat", "step"),
    [
        ({"modelId": "not-an-id"}, 1),
        ({"skillIds": ["not-an-id"]}, 2),
        ({"schedule": "x" * 300}, 3),
        ({"timezone": "Mars/Olympus"}, 3),
        ({"rules": [{"id": "r", "state": "maybe"}]}, 0),
        ({"rules": [{**RULE, "x": 1}]}, 0),
        ({"rules": [{**RULE, "risk_acknowledged": True}]}, 0),
        ({"rules": [RULE, RULE]}, 0),
        ({"basic": "wild"}, 0),
    ],
)
def test_a_bad_setting_is_refused_at_its_step(flat: dict[str, Any], step: int) -> None:
    assert _code(proposal_operations(_flat(**flat), frame=FRAME)) == ("invalid", step)


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ({**_flat(), "operations": _explicit()}, "mixed_shapes"),
        ({}, "missing_agent"),
        ({"departmentId": None, "name": ""}, "missing_agent"),
        (_flat(model=MODEL), "unknown_field"),
        (_flat(skillIds=7), "invalid"),
        (_flat(rules=["odoo"]), "invalid"),
        ("not an object", "invalid"),
    ],
)
def test_a_malformed_call_is_refused_before_parsing(arguments: object, code: str) -> None:
    with pytest.raises(BuilderInvalid) as caught:
        proposal_operations(arguments, frame=FRAME)
    assert caught.value.code == code
    assert "Rechnungsprüfer" not in str(caught.value), "value-free"


def test_the_explicit_form_passes_through_untouched() -> None:
    ops = _explicit()
    assert proposal_operations({"operations": ops}) is ops
    assert proposal_operations({"operations": ops, "name": None}) is ops


_BOARD_SPEC: dict[str, Any] = {
    "datasets": [
        {
            "key": "sales",
            "label": "Sales",
            "grain": "day",
            "fields": [{"key": "amount", "label": "Amount", "type": "number"}],
        }
    ],
    "blocks": [{"type": "kpi", "dataset": "sales", "field": "amount"}],
}


def test_flat_board_becomes_a_board_create_for_the_new_agent() -> None:
    board = {"title": "Sales", "description": "Daily sales", "spec": _BOARD_SPEC}
    ops = flat_operations(_flat(board=board), frame=FRAME)
    assert ops[:-1] == _explicit()
    assert ops[-1] == {
        "type": "board.create",
        "agentRef": "$new",
        "title": "Sales",
        "description": "Daily sales",
        "spec": _BOARD_SPEC,
    }
    stored = _stored(ops)
    assert stored[-1]["type"] == "board.create" and stored[-1]["agentRef"] == "$new"
    assert "agentId" not in stored[-1]
    assert flat_operations(_flat(board=None), frame=FRAME) == _explicit(), "left out: no step"


@pytest.mark.parametrize(
    "board",
    [
        {"title": "Sales", "spec": _BOARD_SPEC, "agentId": str(uuid.uuid4())},
        {"title": "Sales", "spec": _BOARD_SPEC, "type": "board.update"},
        "Sales",
    ],
)
def test_flat_board_rejects_unknown_keys(board: object) -> None:
    with pytest.raises(BuilderInvalid) as caught:
        flat_operations(_flat(board=board), frame=FRAME)
    assert caught.value.code == "invalid"
    assert caught.value.step == len(_explicit())
