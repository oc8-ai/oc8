"""Flow spec v2: agent and approval stages, joins, and result templates."""

import copy
import uuid
from typing import Any

import pytest

from oc8.collab.flow_spec import FlowSpecError, parse_flow_spec, template_paths

DEPT = str(uuid.uuid4())
AGENT = str(uuid.uuid4())


def _spec(*stages: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "f",
        "version": "1.0.0",
        "trigger": {"event": "sales.deal.won", "from_department_id": DEPT},
        "stages": list(stages),
    }


def _handoff(stage_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "handoff": {"type": "t", "to_department_id": DEPT},
        **extra,
    }


def _agent(stage_id: str, **extra: Any) -> dict[str, Any]:
    body = {
        "agent_id": AGENT,
        "instruction": "Assess {{customer}}",
        "result_fields": [{"name": "risk", "type": "number"}],
    }
    return {"id": stage_id, "kind": "agent", "agent": body, **extra}


def _approval(stage_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "approval",
        "approval": {"department_id": DEPT, "title": "Go?"},
        **extra,
    }


def test_old_spec_without_kind_still_parses() -> None:
    spec = parse_flow_spec(
        _spec(
            {
                "id": "kickoff",
                "handoff": {
                    "type": "project.kickoff",
                    "to_department_id": DEPT,
                    "gate": "approval",
                    "payload_map": {"customer": "$.customer"},
                },
            },
            _handoff("build", after="kickoff.completed"),
            _handoff("invoice", after="build.completed"),
        )
    )
    assert [s.kind for s in spec.stages] == ["handoff"] * 3
    assert spec.stages[1].triggers() == ["kickoff.completed"]
    assert spec.stages[0].triggers() == []
    assert not spec.stages[1].joins_all()


def test_agent_stage_needs_matching_body() -> None:
    with pytest.raises(FlowSpecError):
        parse_flow_spec(_spec({"id": "a", "kind": "agent"}))
    with pytest.raises(FlowSpecError):
        parse_flow_spec(_spec({**_agent("a"), "handoff": _handoff("x")["handoff"]}))
    with pytest.raises(FlowSpecError):
        parse_flow_spec(_spec({"id": "p", "kind": "approval", "agent": _agent("p")["agent"]}))
    with pytest.raises(FlowSpecError):
        parse_flow_spec(_spec({"id": "h", "kind": "handoff"}))
    parse_flow_spec(_spec(_agent("a"), _approval("p")))


def test_after_and_after_all_are_exclusive() -> None:
    with pytest.raises(FlowSpecError, match="after_all"):
        parse_flow_spec(
            _spec(
                _agent("a"),
                _approval("p"),
                _handoff("j", after="a.completed", after_all=["p.approved"]),
            )
        )


def test_after_refers_to_known_stage_and_valid_outcome() -> None:
    with pytest.raises(FlowSpecError, match=r"assess\.approved"):
        parse_flow_spec(_spec(_agent("assess"), _handoff("h", after="assess.approved")))
    with pytest.raises(FlowSpecError, match=r"ghost\.completed"):
        parse_flow_spec(_spec(_handoff("h", after="ghost.completed")))
    with pytest.raises(FlowSpecError, match="after_all"):
        parse_flow_spec(_spec(_agent("a"), _handoff("h", after_all=[])))
    spec = parse_flow_spec(
        _spec(
            _agent("a"),
            _approval("p"),
            _handoff("h1", after=["a.completed", "a.failed", "a.skipped"]),
            _handoff("h2", after_all=["a.completed", "p.approved"]),
        )
    )
    assert spec.stages[2].triggers() == ["a.completed", "a.failed", "a.skipped"]
    assert spec.stages[3].joins_all()


def test_cycle_is_rejected() -> None:
    with pytest.raises(FlowSpecError, match="cycle"):
        parse_flow_spec(
            _spec(_handoff("a", after="b.completed"), _handoff("b", after="a.completed"))
        )


def test_duplicate_stage_ids_are_rejected() -> None:
    with pytest.raises(FlowSpecError, match="twice"):
        parse_flow_spec(_spec(_handoff("a"), _handoff("a")))


def test_result_fields_reuse_batch_rules() -> None:
    many = [{"name": f"f{i}", "type": "string"} for i in range(11)]
    with pytest.raises(FlowSpecError):
        parse_flow_spec(
            _spec({**_agent("a"), "agent": {**_agent("a")["agent"], "result_fields": many}})
        )
    with pytest.raises(FlowSpecError):
        parse_flow_spec(
            _spec({**_agent("a"), "agent": {**_agent("a")["agent"], "result_fields": []}})
        )
    fields = [
        {"name": "s", "type": "string"},
        {"name": "n", "type": "number"},
        {"name": "b", "type": "boolean"},
        {"name": "d", "type": "date"},
        {"name": "c", "type": "choice", "options": ["x", "y"]},
    ]
    parse_flow_spec(
        _spec({**_agent("a"), "agent": {**_agent("a")["agent"], "result_fields": fields}})
    )


def test_template_placeholders_must_exist() -> None:
    def with_instruction(text: str) -> dict[str, Any]:
        later = _agent("b", after="a.completed")
        later["agent"] = {**later["agent"], "instruction": text}
        return _spec(_agent("a"), later)

    parse_flow_spec(with_instruction("Risk {{stages.a.result.risk}} for {{anything}}"))
    with pytest.raises(FlowSpecError, match="x"):
        parse_flow_spec(with_instruction("{{stages.x.result.y}}"))
    with pytest.raises(FlowSpecError, match="nope"):
        parse_flow_spec(with_instruction("{{stages.a.result.nope}}"))
    # approval title/detail are checked too, and the stage must be an agent stage
    bad = _spec(_agent("a"), _approval("p", after="a.completed"))
    bad["stages"][1]["approval"]["detail"] = "{{ stages.p.result.z }}"
    with pytest.raises(FlowSpecError, match="not an agent stage"):
        parse_flow_spec(bad)
    ok = copy.deepcopy(bad)
    ok["stages"][1]["approval"]["detail"] = "Risk {{ stages.a.result.risk }}"
    parse_flow_spec(ok)


def test_approval_expiry_bounds() -> None:
    for hours in (0, 721):
        spec = _approval("p")
        spec["approval"]["expires_after_hours"] = hours
        with pytest.raises(FlowSpecError):
            parse_flow_spec(_spec(spec))
    assert parse_flow_spec(_spec(_approval("p"))).stages[0].approval.expires_after_hours == 72  # type: ignore[union-attr]


def test_template_paths() -> None:
    assert template_paths("a {{ x }} b {{stages.a.result.r}}") == ["x", "stages.a.result.r"]


@pytest.mark.parametrize("bad", ["a.b", "a{b", "a}", "a b", ""])
def test_stage_id_must_be_referenceable(bad: str) -> None:
    with pytest.raises(FlowSpecError, match="stage id"):
        parse_flow_spec(_spec(_handoff(bad)))


@pytest.mark.parametrize("bad", ["a.b", "a{b", "a}"])
def test_result_field_name_must_be_referenceable(bad: str) -> None:
    agent = {**_agent("a")["agent"], "result_fields": [{"name": bad, "type": "number"}]}
    with pytest.raises(FlowSpecError, match="result field"):
        parse_flow_spec(_spec({**_agent("a"), "agent": agent}))


def test_stage_id_may_be_non_ascii_word() -> None:
    spec = parse_flow_spec(_spec(_handoff("prüfung")))
    assert spec.stages[0].id == "prüfung"
    with pytest.raises(FlowSpecError, match="stage id"):
        parse_flow_spec(_spec(_handoff("a.b")))


@pytest.mark.parametrize(
    "condition",
    [
        "$.budget_eur > 0",
        "$.budget_eur >= 1000.5",
        "$.stage == 'won'",
        '$.owner != "Ann Lee"',
        "$.stage == won",
        "$.stages.a.result.risk < 5",
    ],
)
def test_well_formed_conditions_parse(condition: str) -> None:
    parse_flow_spec(
        _spec(_agent("a"), _agent("b", after="a.completed", condition=condition)),
        publishing=True,
    )


@pytest.mark.parametrize(
    ("condition", "message"),
    [
        ("$.budget_eur", "must look like"),
        ("$.budget_eur >", "must look like"),
        ("$.budget_eur ~ 5", "operator"),
        ("$.budget_eur => 5", "operator"),
        ("budget_eur > 5", "must start with '$.'"),
        ("$.budget > $.limit", "literal"),
        ("$.owner == Ann Lee", "literal"),
        ("$.owner == 'Ann", "literal"),
        ("$.stages.a.status == 'completed'", "result"),
        ("$.stages.nope.result.risk > 1", "unknown stage"),
        ("$.stages.h.result.risk > 1", "not an agent stage"),
        ("$.stages.a.result.missing > 1", "no result field"),
    ],
)
def test_malformed_condition_is_refused_at_publish(condition: str, message: str) -> None:
    spec = _spec(
        _agent("a"),
        _handoff("h"),
        _agent("b", after="a.completed", condition=condition),
    )
    with pytest.raises(FlowSpecError, match="condition") as info:
        parse_flow_spec(spec, publishing=True)
    assert message in str(info.value)
    # A version stored before conditions were checked still loads: the
    # engine fails the stage readably when the run reaches it.
    parse_flow_spec(spec)


_POSITIONS = {
    "name": "positions",
    "type": "list",
    "item_fields": [{"name": "article", "type": "string"}, {"name": "qty", "type": "number"}],
}


def test_agent_stage_may_return_a_list() -> None:
    later = _agent("b", after="a.completed")
    later["agent"] = {**later["agent"], "instruction": "Check {{stages.a.result.positions}}"}
    first = {**_agent("a"), "agent": {**_agent("a")["agent"], "result_fields": [_POSITIONS]}}
    spec = parse_flow_spec(_spec(first, later))
    (col,) = spec.stages[0].agent.result_fields  # type: ignore[union-attr]
    assert col["type"] == "list"


def test_list_result_items_must_be_scalar_and_referenceable() -> None:
    nested = {**_POSITIONS, "item_fields": [_POSITIONS]}
    with pytest.raises(FlowSpecError, match="positions"):
        parse_flow_spec(
            _spec({**_agent("a"), "agent": {**_agent("a")["agent"], "result_fields": [nested]}})
        )
    dotted = {**_POSITIONS, "item_fields": [{"name": "a.b"}]}
    with pytest.raises(FlowSpecError, match="positions"):
        parse_flow_spec(
            _spec({**_agent("a"), "agent": {**_agent("a")["agent"], "result_fields": [dotted]}})
        )


def test_stage_title_is_optional_and_stripped() -> None:
    spec = parse_flow_spec(_spec(_handoff("a", title="  Anfrage prüfen  "), _handoff("b")))
    assert spec.stages[0].title == "Anfrage prüfen"
    # A stage without a title keeps none: old flows read as before.
    assert spec.stages[1].title is None


@pytest.mark.parametrize("title", ["x" * 81, "", "   "])
def test_stage_title_must_be_1_to_80_characters(title: str) -> None:
    with pytest.raises(FlowSpecError, match="title"):
        parse_flow_spec(_spec(_handoff("a", title=title)))


def test_stage_title_of_80_characters_is_accepted() -> None:
    spec = parse_flow_spec(_spec(_handoff("a", title="x" * 80)))
    assert spec.stages[0].title == "x" * 80
