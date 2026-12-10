"""Flow repeat (step 2b): the `repeat` rule, its round sets, and the
`{{repeat.*}}` template overlay."""

import uuid
from typing import Any

import pytest

from oc8.collab.flow_context import render, repeat_overlay
from oc8.collab.flow_spec import FlowSpecError, parse_flow_spec, round_set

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
    return {"id": stage_id, "handoff": {"type": "t", "to_department_id": DEPT}, **extra}


def _agent(stage_id: str, instruction: str = "Draft for {{customer}}", **extra: Any) -> dict:
    body = {
        "agent_id": AGENT,
        "instruction": instruction,
        "result_fields": [{"name": "text", "type": "string"}],
    }
    return {"id": stage_id, "kind": "agent", "agent": body, **extra}


def _approval(stage_id: str, title: str = "Go?", **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "approval",
        "approval": {"department_id": DEPT, "title": title},
        **extra,
    }


def _offer(**repeat: Any) -> dict[str, Any]:
    """draft -> check -> finance (repeats back to draft), plus a side
    listener check.failed -> escalate and an unrelated kickoff stage."""
    rule = {"back_to": "draft", "when": "rejected", **repeat}
    return _spec(
        _handoff("kickoff"),
        _agent("draft"),
        _agent("check", after="draft.completed"),
        _handoff("escalate", after="check.failed"),
        _approval("finance", after="check.completed", repeat=rule),
        _handoff("handover", after="finance.approved"),
    )


# --- parsing ---------------------------------------------------------------


def test_spec_without_repeat_parses_as_before() -> None:
    spec = parse_flow_spec(
        _spec(_agent("draft"), _approval("finance", after="draft.completed")),
        publishing=True,
    )
    assert all(stage.repeat is None for stage in spec.stages)
    assert "repeat" not in spec.stages[1].model_dump(exclude_none=True)


def test_repeat_rule_parses_with_default_max() -> None:
    spec = parse_flow_spec(_offer(), publishing=True)
    finance = next(s for s in spec.stages if s.id == "finance")
    assert finance.repeat is not None
    assert (finance.repeat.back_to, finance.repeat.when, finance.repeat.max) == (
        "draft",
        "rejected",
        3,
    )


@pytest.mark.parametrize("bad_max", [0, 6, -1])
def test_repeat_max_must_be_one_to_five(bad_max: int) -> None:
    with pytest.raises(FlowSpecError, match="max"):
        parse_flow_spec(_offer(max=bad_max))


@pytest.mark.parametrize("good_max", [1, 5])
def test_repeat_max_bounds_are_allowed(good_max: int) -> None:
    spec = parse_flow_spec(_offer(max=good_max))
    finance = next(s for s in spec.stages if s.id == "finance")
    assert finance.repeat is not None and finance.repeat.max == good_max


def test_repeat_refuses_unknown_fields() -> None:
    with pytest.raises(FlowSpecError, match="extra"):
        parse_flow_spec(_offer(until="approved"))


def test_repeat_is_one_rule_not_a_list() -> None:
    data = _offer()
    data["stages"][4]["repeat"] = [
        {"back_to": "draft", "when": "rejected"},
        {"back_to": "check", "when": "rejected"},
    ]
    with pytest.raises(FlowSpecError):
        parse_flow_spec(data)


def test_repeat_refuses_skipped_outcome() -> None:
    with pytest.raises(FlowSpecError, match="skipped"):
        parse_flow_spec(_offer(when="skipped"))


def test_repeat_refuses_an_outcome_of_another_kind() -> None:
    # `failed` is an agent outcome, not an approval outcome.
    with pytest.raises(FlowSpecError, match="'failed' is not an outcome of a approval stage"):
        parse_flow_spec(_offer(when="failed"))


def test_repeat_refuses_unknown_back_to() -> None:
    with pytest.raises(FlowSpecError, match="unknown stage 'nope'"):
        parse_flow_spec(_offer(back_to="nope"))


def test_repeat_refuses_back_to_itself() -> None:
    with pytest.raises(FlowSpecError, match="cannot go back to itself"):
        parse_flow_spec(_offer(back_to="finance"))


def test_repeat_refuses_back_to_a_stage_that_does_not_run_before() -> None:
    # kickoff is unrelated; handover runs after finance, not before it.
    for target in ("kickoff", "handover", "escalate"):
        with pytest.raises(FlowSpecError, match=f"'{target}' does not run before 'finance'"):
            parse_flow_spec(_offer(back_to=target))


def test_repeat_is_not_a_trigger_edge() -> None:
    spec = parse_flow_spec(_offer())
    finance = next(s for s in spec.stages if s.id == "finance")
    assert finance.triggers() == ["check.completed"]


# --- round sets --------------------------------------------------------------


def test_round_set_is_back_to_and_every_stage_downstream() -> None:
    spec = parse_flow_spec(_offer())
    finance = next(s for s in spec.stages if s.id == "finance")
    # The side branch (check.failed -> escalate) and the stage after the
    # rule's own stage (handover) re-run too; kickoff does not.
    assert round_set(spec, finance) == frozenset(
        {"draft", "check", "escalate", "finance", "handover"}
    )


def test_round_set_contains_the_rule_stage_and_is_empty_without_a_rule() -> None:
    spec = parse_flow_spec(_offer(back_to="check"))
    finance = next(s for s in spec.stages if s.id == "finance")
    assert round_set(spec, finance) == frozenset({"check", "escalate", "finance", "handover"})
    assert "finance" in round_set(spec, finance)
    kickoff = next(s for s in spec.stages if s.id == "kickoff")
    assert round_set(spec, kickoff) == frozenset()


def test_round_set_follows_joins() -> None:
    spec = parse_flow_spec(
        _spec(
            _agent("a"),
            _agent("b"),
            _approval("join", after_all=["a.completed", "b.completed"]),
            _approval("gate", after="join.approved", repeat={"back_to": "a", "when": "rejected"}),
        )
    )
    gate = next(s for s in spec.stages if s.id == "gate")
    assert round_set(spec, gate) == frozenset({"a", "join", "gate"})


def test_overlapping_round_sets_are_refused() -> None:
    data = _spec(
        _agent("draft"),
        _approval(
            "legal", after="draft.completed", repeat={"back_to": "draft", "when": "rejected"}
        ),
        _approval(
            "finance", after="legal.approved", repeat={"back_to": "legal", "when": "rejected"}
        ),
    )
    with pytest.raises(FlowSpecError, match="overlap"):
        parse_flow_spec(data)


def test_disjoint_round_sets_are_allowed() -> None:
    spec = parse_flow_spec(
        _spec(
            _agent("draft"),
            _approval(
                "legal", after="draft.completed", repeat={"back_to": "draft", "when": "rejected"}
            ),
            _agent("plan"),
            _approval(
                "finance", after="plan.completed", repeat={"back_to": "plan", "when": "rejected"}
            ),
        )
    )
    legal, finance = (next(s for s in spec.stages if s.id == i) for i in ("legal", "finance"))
    assert round_set(spec, legal) == frozenset({"draft", "legal"})
    assert round_set(spec, finance) == frozenset({"plan", "finance"})


# --- templates ---------------------------------------------------------------


def test_repeat_placeholders_publish_inside_a_round_set() -> None:
    data = _offer()
    data["stages"][1] = _agent(
        "draft", "Round {{repeat.round}}: fix {{repeat.reason}}; before: {{repeat.previous}}"
    )
    data["stages"][4]["approval"]["title"] = "Offer round {{repeat.round}}"
    parse_flow_spec(data, publishing=True)


def test_unknown_repeat_placeholder_inside_a_round_set_is_refused_at_publish() -> None:
    data = _offer()
    data["stages"][1] = _agent("draft", "Fix {{repeat.why}}")
    with pytest.raises(FlowSpecError, match=r"repeat\.why"):
        parse_flow_spec(data, publishing=True)
    # A stored version loads without the publish checks.
    parse_flow_spec(data)


def test_repeat_placeholder_outside_a_round_set_stays_start_data() -> None:
    # No rule at all: a start data key called `repeat` keeps working.
    parse_flow_spec(_spec(_agent("draft", "Do {{repeat.anything}}")), publishing=True)
    # With a rule, a stage outside its set reads start data as well.
    data = _offer()
    data["stages"][0] = _agent("kickoff", "Note {{repeat.why}}")
    parse_flow_spec(data, publishing=True)


# --- overlay -----------------------------------------------------------------


def _offer_spec():
    data = _offer()
    data["stages"][1] = _agent(
        "draft", "R{{repeat.round}} fix: {{repeat.reason}} was: {{repeat.previous}}"
    )
    data["stages"][0] = _agent("kickoff", "Mode {{repeat.mode}} / {{repeat.round}}")
    return parse_flow_spec(data, publishing=True)


def test_overlay_inside_a_round_set_reads_engine_keys() -> None:
    spec = _offer_spec()
    context = {
        "repeat": {"mode": "fast", "round": "start"},
        "__repeat": {"finance": {"round": 2, "reason": "too expensive", "from": "finance"}},
        "__history": {
            "draft": [
                {"round": 1, "status": "completed", "result": {"text": "old"}},
            ]
        },
    }
    overlay = repeat_overlay(context, spec, "draft")
    assert overlay == {"round": 2, "reason": "too expensive", "previous": '{"text":"old"}'}
    instruction = spec.stages[1].agent.instruction
    assert render(instruction, context, overlay) == ('R2 fix: too expensive was: {"text":"old"}')


def test_overlay_uses_the_last_history_entry() -> None:
    spec = _offer_spec()
    context = {
        "__repeat": {"finance": {"round": 3, "reason": "x"}},
        "__history": {
            "draft": [
                {"round": 1, "result": {"text": "one"}},
                {"round": 2, "result": {"text": "two"}},
            ]
        },
    }
    assert repeat_overlay(context, spec, "draft")["previous"] == '{"text":"two"}'


def test_overlay_defaults_in_round_one() -> None:
    spec = _offer_spec()
    assert repeat_overlay({}, spec, "draft") == {"round": 1, "reason": "", "previous": ""}
    assert repeat_overlay({"__repeat": {"finance": "junk"}}, spec, "check") == {
        "round": 1,
        "reason": "",
        "previous": "",
    }


def test_overlay_outside_a_round_set_is_none_and_start_data_renders() -> None:
    spec = _offer_spec()
    context = {
        "repeat": {"mode": "fast", "round": "start"},
        "__repeat": {"finance": {"round": 2, "reason": "too expensive"}},
    }
    overlay = repeat_overlay(context, spec, "kickoff")
    assert overlay is None
    instruction = spec.stages[0].agent.instruction
    assert render(instruction, context, overlay) == "Mode fast / start"


def test_render_without_overlay_is_unchanged() -> None:
    context = {"repeat": {"round": "legacy"}, "customer": "Acme"}
    assert render("{{customer}} {{repeat.round}}", context) == "Acme legacy"
    assert render("{{customer}} {{repeat.round}}", context, {"round": 2}) == "Acme 2"


# --- engine keys -------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Fix {{__repeat.finance.reason}}",
        "Was {{ __history.draft }}",
        "Role {{__starter_token_role}}",
    ],
)
def test_engine_keys_in_a_template_are_refused_at_publish(text: str) -> None:
    data = _offer()
    data["stages"][0] = _agent("kickoff", text)
    with pytest.raises(FlowSpecError, match="engine"):
        parse_flow_spec(data, publishing=True)
    data = _offer()
    data["stages"][4]["approval"]["title"] = text
    with pytest.raises(FlowSpecError, match="engine"):
        parse_flow_spec(data, publishing=True)


def test_engine_keys_in_a_condition_are_refused_at_publish() -> None:
    data = _offer()
    data["stages"][5]["condition"] = "$.__history.finance.0.status == rejected"
    with pytest.raises(FlowSpecError, match="engine"):
        parse_flow_spec(data, publishing=True)


def test_engine_keys_in_a_payload_map_are_refused_at_publish() -> None:
    data = _offer()
    data["stages"][5]["handoff"]["payload_map"] = {"why": "$.__repeat.finance.reason"}
    with pytest.raises(FlowSpecError, match="engine"):
        parse_flow_spec(data, publishing=True)
    data["stages"][5]["handoff"]["payload_map"] = {"why": "$.customer"}
    parse_flow_spec(data, publishing=True)


def test_engine_keys_as_for_each_items_are_refused_at_publish() -> None:
    body = {
        "agent_id": AGENT,
        "items": "__history",
        "instruction": "Do {{item}}",
        "result_fields": [{"name": "text", "type": "string"}],
    }
    data = _spec({"id": "each", "kind": "for_each", "for_each": body})
    with pytest.raises(FlowSpecError, match="engine"):
        parse_flow_spec(data, publishing=True)
