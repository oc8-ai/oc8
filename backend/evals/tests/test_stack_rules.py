"""Eval agents start from stored rules (the stored-rule path every agent runs
on since 0164/0165). The suites still say `autonomy`: it is mapped to the
basic setting the same way migration 0164 maps it, so each task keeps the
behaviour it was written for."""

from __future__ import annotations

from oc8_evals.stack import agent_definition_for, agent_guardrails_for
from oc8_evals.tasks import Task

from oc8.guardrails.save import starting_rules


def _task(**overrides) -> Task:
    base = dict(
        id="t",
        systems=("odoo",),
        task_text="t",
        origin="manual",
        scenario="t",
        autonomy="autonomous",
        frame_tools={"odoo": {"enabled": True, "read": True, "modify": True}},
        expects_question=False,
        expects_approval=False,
        max_steps=8,
        max_tokens=1000,
        code_mode=False,
        context_window_tokens=None,
        skill_definition=None,
    )
    base.update(overrides)
    return Task(**base)


def test_an_autonomous_task_that_sends_unasked_is_selbststaendig() -> None:
    definition, rules = agent_guardrails_for(_task(), {"tools": _task().frame_tools})
    assert rules.basic == "selbststaendig"
    assert "autonomy" not in definition and "b5_grants" not in definition


def test_an_autonomous_task_expecting_approval_is_ausgewogen() -> None:
    _definition, rules = agent_guardrails_for(_task(expects_approval=True), {"tools": {}})
    assert rules.basic == "ausgewogen"


def test_a_conservative_task_is_vorsichtig() -> None:
    _definition, rules = agent_guardrails_for(_task(autonomy="conservative"), {"tools": {}})
    assert rules.basic == "vorsichtig"


def test_the_frame_is_converted_as_a_hire_converts_it() -> None:
    frame = {
        "tools": {
            "odoo": {"enabled": True, "read": True, "modify": False},
            "off": {"enabled": False},
        }
    }
    _definition, rules = agent_guardrails_for(_task(), frame)
    hire = starting_rules(frame, narrowing_tools={}, agent_threshold_eur=None, personal=False)
    assert rules.rules == hire.rules


def test_the_other_definition_keys_stay() -> None:
    definition, _rules = agent_guardrails_for(_task(max_steps=7), {"tools": {}})
    legacy = agent_definition_for(_task(max_steps=7))
    assert definition == {k: v for k, v in legacy.items() if k not in ("autonomy", "b5_grants")}
