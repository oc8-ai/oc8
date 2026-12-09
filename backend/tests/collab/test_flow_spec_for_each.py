"""Flow spec: for-each stages, the items they iterate over, `{{item.*}}`
placeholders, and retries/timeouts on agent and for-each stages."""

import uuid
from typing import Any

import pytest

from oc8.collab.flow_spec import OUTCOMES, FlowSpecError, instruction_limit, parse_flow_spec

DEPT = str(uuid.uuid4())
AGENT = str(uuid.uuid4())

_POSITIONS = {
    "name": "positions",
    "type": "list",
    "item_fields": [{"name": "article", "type": "string"}, {"name": "qty", "type": "number"}],
}


def _spec(*stages: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "f",
        "version": "1.0.0",
        "trigger": {"event": "sales.deal.won", "from_department_id": DEPT},
        "stages": list(stages),
    }


def _agent(stage_id: str, *, instruction: str = "Assess {{customer}}", **extra: Any) -> dict:
    body = {
        "agent_id": AGENT,
        "instruction": instruction,
        "result_fields": [{"name": "risk", "type": "number"}, _POSITIONS],
    }
    body.update(extra.pop("body", {}))
    return {"id": stage_id, "kind": "agent", "agent": body, **extra}


def _for_each(
    stage_id: str,
    *,
    items: str = "stages.assess.result.positions",
    instruction: str = "Check {{item.article}} x {{item.qty}}",
    after: str | None = "assess.completed",
    **body: Any,
) -> dict[str, Any]:
    stage: dict[str, Any] = {
        "id": stage_id,
        "kind": "for_each",
        "for_each": {
            "agent_id": AGENT,
            "items": items,
            "instruction": instruction,
            "result_fields": [{"name": "price", "type": "number"}, {"name": "weeks"}],
            **body,
        },
    }
    if after is not None:
        stage["after"] = after
    return stage


def _handoff(stage_id: str, **extra: Any) -> dict[str, Any]:
    return {"id": stage_id, "handoff": {"type": "t", "to_department_id": DEPT}, **extra}


def _refused(spec: dict[str, Any], message: str) -> None:
    with pytest.raises(FlowSpecError) as info:
        parse_flow_spec(spec, publishing=True)
    assert message in str(info.value), str(info.value)


def test_for_each_over_an_earlier_list_result_parses() -> None:
    spec = parse_flow_spec(_spec(_agent("assess"), _for_each("check")), publishing=True)
    stage = spec.stages[1]
    assert stage.kind == "for_each"
    assert stage.for_each is not None
    assert stage.for_each.items == "stages.assess.result.positions"
    assert stage.for_each.retries == 0
    assert stage.for_each.timeout_minutes is None


def test_for_each_outcomes() -> None:
    assert OUTCOMES["for_each"] == frozenset({"completed", "failed", "skipped"})
    parse_flow_spec(
        _spec(
            _agent("assess"),
            _for_each("check"),
            _handoff("hand_over", after="check.failed"),
            _handoff("done", after="check.completed"),
        ),
        publishing=True,
    )
    _refused(
        _spec(_agent("assess"), _for_each("check"), _handoff("x", after="check.rejected")),
        "not an outcome of a for_each stage",
    )


def test_for_each_needs_its_body_and_no_other() -> None:
    stage = _for_each("check")
    del stage["for_each"]
    _refused(_spec(_agent("assess"), stage), "needs 'for_each'")
    stage = _for_each("check")
    stage["agent"] = _agent("x")["agent"]
    _refused(_spec(_agent("assess"), stage), "must not carry 'agent'")
    agent = _agent("assess")
    agent["for_each"] = _for_each("x")["for_each"]
    _refused(_spec(agent), "must not carry 'for_each'")


def test_for_each_over_a_start_key_accepts_any_item_field() -> None:
    parse_flow_spec(
        _spec(_for_each("check", items="leads", instruction="Write {{item.name}}", after=None)),
        publishing=True,
    )
    parse_flow_spec(
        _spec(_for_each("check", items="leads", instruction="Write to {{ item }}", after=None)),
        publishing=True,
    )


@pytest.mark.parametrize(
    ("items", "message"),
    [
        ("$.leads", "items '$.leads' must name"),
        ("lead list", "must name"),
        ("", "must name"),
        ("stages.assess.positions", "must name"),
        ("stages.assess.result.positions.article", "must name"),
        ("stages.nope.result.positions", "unknown stage 'nope'"),
        ("stages.h.result.positions", "'h' is not an agent stage"),
        ("stages.assess.result.missing", "no result field 'missing'"),
        ("stages.assess.result.risk", "'risk' is not a list"),
    ],
)
def test_items_path_is_refused_readably(items: str, message: str) -> None:
    _refused(
        _spec(
            _agent("assess"),
            _handoff("h", after="assess.completed"),
            _for_each("check", items=items, instruction="Check {{item}}", after="h.completed"),
        ),
        message,
    )


def test_items_must_come_from_a_stage_that_runs_before() -> None:
    # Not connected: assess may not have run yet when check fires.
    _refused(_spec(_agent("assess"), _for_each("check", after=None)), "does not run before")
    # A later stage is no source either.
    _refused(
        _spec(_for_each("check", after=None), _agent("assess", after="check.completed")),
        "does not run before",
    )
    # A transitive predecessor through after_all counts.
    parse_flow_spec(
        _spec(
            _agent("assess"),
            _handoff("h1", after="assess.completed"),
            _handoff("h2"),
            {**_for_each("check", after=None), "after_all": ["h1.completed", "h2.completed"]},
        ),
        publishing=True,
    )


def test_item_placeholders_must_name_an_item_field_of_a_list_result() -> None:
    _refused(
        _spec(_agent("assess"), _for_each("check", instruction="Check {{item.price}}")),
        "'{{item.price}}' names no item field of 'stages.assess.result.positions'",
    )
    _refused(
        _spec(_agent("assess"), _for_each("check", instruction="Check {{item}}")),
        "use '{{item.<field>}}'",
    )
    _refused(
        _spec(_agent("assess"), _for_each("check", instruction="Check {{item.a.b}}")),
        "must look like",
    )


def test_item_placeholder_outside_a_for_each_is_refused_at_publish() -> None:
    spec = _spec(_agent("assess", instruction="Assess {{item.name}}"))
    _refused(spec, "only a for-each stage's instruction")
    # A version stored before the check still loads ({{item}} was start data).
    parse_flow_spec(spec)
    _refused(
        _spec(
            {
                "id": "ok",
                "kind": "approval",
                "approval": {"department_id": DEPT, "title": "Go {{item}}?"},
            }
        ),
        "only a for-each stage's instruction",
    )


def test_for_each_result_fields_reuse_batch_rules_without_lists() -> None:
    stage = _for_each("check")
    stage["for_each"]["result_fields"] = [_POSITIONS]
    _refused(_spec(_agent("assess"), stage), "only a flow's agent stage may return a list")
    stage["for_each"]["result_fields"] = []
    _refused(_spec(_agent("assess"), stage), "Define between 1 and")
    stage["for_each"]["result_fields"] = [{"name": "x", "type": "nope"}]
    _refused(_spec(_agent("assess"), stage), "unknown type")


def test_later_stages_read_a_for_each_table_and_counts() -> None:
    later = _agent(
        "summary",
        after="check.completed",
        instruction=(
            "Sum up {{stages.check.result.rows}}: {{stages.check.result.done}} of "
            "{{stages.check.result.total}}, {{stages.check.result.failed}} failed"
        ),
        condition="$.stages.check.result.failed == 0",
    )
    parse_flow_spec(_spec(_agent("assess"), _for_each("check"), later), publishing=True)
    for field in ("done", "total"):
        parse_flow_spec(
            _spec(
                _agent("assess"),
                _for_each("check"),
                _handoff(
                    "h", after="check.completed", condition=f"$.stages.check.result.{field} > 1"
                ),
            ),
            publishing=True,
        )


def test_for_each_result_paths_are_checked() -> None:
    _refused(
        _spec(
            _agent("assess"),
            _for_each("check"),
            _agent("s", after="check.completed", instruction="{{stages.check.result.price}}"),
        ),
        "no result field 'price'",
    )
    _refused(
        _spec(
            _agent("assess"),
            _for_each("check"),
            _handoff("h", after="check.completed", condition="$.stages.check.result.rows == 0"),
        ),
        "a condition can read only done, failed or total",
    )


@pytest.mark.parametrize("kind", ["agent", "for_each"])
@pytest.mark.parametrize(
    ("extra", "ok"),
    [
        ({"retries": 0}, True),
        ({"retries": 3}, True),
        ({"retries": 4}, False),
        ({"retries": -1}, False),
        ({"timeout_minutes": 1}, True),
        ({"timeout_minutes": 1440}, True),
        ({"timeout_minutes": 0}, False),
        ({"timeout_minutes": 1441}, False),
        ({"retries": 2, "timeout_minutes": 30}, True),
    ],
)
def test_retries_and_timeout_bounds(kind: str, extra: dict[str, int], ok: bool) -> None:
    if kind == "agent":
        spec = _spec(_agent("assess", body=extra))
    else:
        spec = _spec(_agent("assess"), _for_each("check", **extra))
    if ok:
        parsed = parse_flow_spec(spec, publishing=True)
        body = parsed.stages[-1].agent or parsed.stages[-1].for_each
        assert body is not None
        assert body.retries == extra.get("retries", 0)
        assert body.timeout_minutes == extra.get("timeout_minutes")
    else:
        with pytest.raises(FlowSpecError):
            parse_flow_spec(spec, publishing=True)


def test_agent_stage_without_retries_keeps_defaults() -> None:
    spec = parse_flow_spec(_spec(_agent("assess")))
    assert spec.stages[0].agent is not None
    assert spec.stages[0].agent.retries == 0
    assert spec.stages[0].agent.timeout_minutes is None


def test_for_each_result_field_named_task_is_refused() -> None:
    stage = _for_each("check")
    stage["for_each"]["result_fields"] = [{"name": "Task"}]
    _refused(_spec(_agent("assess"), stage), "result field 'task' is reserved")


def test_for_each_result_field_named_like_an_item_field_is_refused() -> None:
    stage = _for_each("check")
    stage["for_each"]["result_fields"] = [{"name": "Article"}]
    _refused(
        _spec(_agent("assess"), stage),
        "result field 'Article' is also a field of the items of 'stages.assess.result.positions'",
    )


def test_instruction_limit_rises_only_for_agent_stages_after_a_for_each() -> None:
    spec = parse_flow_spec(
        _spec(
            _agent("assess"),
            _for_each("check"),
            _agent("summary", after="check.completed"),
            _agent("rescue", after="check.failed"),
            _agent("later", after_all=["summary.completed", "assess.completed"]),
            _agent("either", after=["assess.failed", "rescue.completed"]),
            _agent("side", after="assess.completed"),
            _for_each("again", after="summary.completed"),
        ),
        publishing=True,
    )
    limits = {stage.id: instruction_limit(spec, stage) for stage in spec.stages}
    assert limits == {
        "assess": 2000,
        "check": 2000,
        # After a for-each, directly or through stages in between.
        "summary": 12000,
        "rescue": 12000,
        "later": 12000,
        "either": 12000,
        "side": 2000,
        # A for-each item's instruction keeps the small limit.
        "again": 2000,
    }


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (10_000, True),
        (2_000_000, True),
        (9_999, False),
        (2_000_001, False),
    ],
)
def test_max_tokens_per_item_bounds(value: int, ok: bool) -> None:
    spec = _spec(_agent("assess"), _for_each("check", max_tokens_per_item=value))
    if ok:
        body = parse_flow_spec(spec, publishing=True).stages[-1].for_each
        assert body is not None
        assert body.max_tokens_per_item == value
    else:
        _refused(spec, "max_tokens_per_item")


def test_max_tokens_per_item_defaults_to_400k() -> None:
    body = parse_flow_spec(_spec(_agent("assess"), _for_each("check"))).stages[-1].for_each
    assert body is not None
    assert body.max_tokens_per_item == 400_000


def test_condition_on_a_list_result_field_is_refused() -> None:
    """A list is no scalar: comparing it would only fail once the run
    reaches the stage."""
    _refused(
        _spec(
            _agent("assess"),
            _handoff(
                "h", after="assess.completed", condition="$.stages.assess.result.positions > 0"
            ),
        ),
        "'positions' is a list",
    )
    # Its scalar fields stay comparable.
    parse_flow_spec(
        _spec(
            _agent("assess"),
            _handoff("h", after="assess.completed", condition="$.stages.assess.result.risk > 0"),
        ),
        publishing=True,
    )
