"""Flow context: path reading, templates, stage state."""

import uuid
from types import SimpleNamespace

from oc8.collab.flow_context import (
    FLOW_STAGE_KEY,
    flow_stage_of,
    read_path,
    render,
    set_stage,
    stage_state,
)
from oc8.collab.flow_engine import condition_ok

CTX = {
    "budget_eur": 7000,
    "customer": "Acme",
    "stages": {"assess": {"result": {"amount": 6000, "tags": ["a", "b"], "ok": True}}},
}


def test_read_path_reads_start_data_and_stage_results() -> None:
    assert read_path(CTX, "$.budget_eur") == 7000
    assert read_path(CTX, "budget_eur") == 7000
    assert read_path(CTX, "$.stages.assess.result.amount") == 6000
    assert read_path(CTX, "stages.nope.result.amount") is None


def test_read_path_never_reads_engine_keys() -> None:
    context = {
        **CTX,
        "__repeat": {"finance": {"reason": "secret"}},
        "__history": {"finance": [{"reason": "secret"}]},
    }
    assert read_path(context, "$.__repeat.finance.reason") is None
    assert read_path(context, "__history") is None
    assert read_path(context, "$.__repeat") is None
    assert render("Why: {{__repeat.finance.reason}}", context) == "Why: "
    assert not condition_ok("$.__repeat.finance.reason == secret", context)


def test_condition_reads_stage_result() -> None:
    assert condition_ok("$.stages.assess.result.amount > 5000", CTX)
    assert not condition_ok("$.stages.assess.result.amount > 9000", CTX)
    assert not condition_ok("$.stages.missing.result.amount > 1", CTX)


def test_render_fills_start_and_results_and_blanks_missing() -> None:
    out = render(
        "{{customer}}/{{ stages.assess.result.amount }}/{{stages.assess.result.ok}}/"
        "{{stages.assess.result.tags}}/[{{nope}}]",
        CTX,
    )
    assert out == 'Acme/6000/True/["a","b"]/[]'


def test_set_stage_replaces_context_dict() -> None:
    run = SimpleNamespace(context={"x": 1})
    before = run.context
    set_stage(run, "s", status="running", run_id="r")
    assert run.context is not before
    assert before == {"x": 1}
    assert stage_state(run, "s") == {"status": "running", "run_id": "r"}
    set_stage(run, "s", status="completed")
    assert stage_state(run, "s") == {"status": "completed", "run_id": "r"}
    assert stage_state(run, "other") == {}


def test_flow_stage_of_parses_or_returns_none() -> None:
    rid = uuid.uuid4()
    ref = flow_stage_of({FLOW_STAGE_KEY: {"flow_run_id": str(rid), "stage_id": "a"}})
    assert ref is not None and ref.flow_run_id == rid and ref.stage_id == "a"
    assert flow_stage_of(None) is None
    assert flow_stage_of({}) is None
    assert flow_stage_of({FLOW_STAGE_KEY: "x"}) is None
    assert flow_stage_of({FLOW_STAGE_KEY: {"flow_run_id": "bad", "stage_id": "a"}}) is None
    assert flow_stage_of({FLOW_STAGE_KEY: {"flow_run_id": str(rid), "stage_id": 3}}) is None
    assert flow_stage_of({FLOW_STAGE_KEY: {"flow_run_id": str(rid)}}) is None


def test_render_writes_a_list_of_objects_one_line_per_item() -> None:
    ctx = {
        "stages": {
            "assess": {
                "result": {
                    "positions": [
                        {"article": "Bolt", "quantity": 12},
                        {"article": "Nut", "quantity": 3.5, "ok": True},
                    ],
                    "empty": [],
                }
            }
        }
    }
    assert render("{{stages.assess.result.positions}}", ctx) == (
        "article: Bolt; quantity: 12\narticle: Nut; quantity: 3.5; ok: True"
    )
    assert render("[{{stages.assess.result.empty}}]", ctx) == "[[]]"
