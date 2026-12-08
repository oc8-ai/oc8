"""B5 approval posture, previews, and justification handling."""

from __future__ import annotations

from oc8.agent.harness.pipeline import GateVerdict, Harness
from oc8.agent.harness.stages.b_approval import (
    autonomy_of,
    render_preview,
    strip_justification,
)
from oc8.modelrouter import ToolCall


def test_strip_justification_copies_arguments_and_returns_text() -> None:
    original = {"id": 7, "justification": "Needed to fix the record"}
    arguments, justification = strip_justification(original)
    assert arguments == {"id": 7}
    assert justification == "Needed to fix the record"
    assert original == {"id": 7, "justification": "Needed to fix the record"}


def test_autonomy_defaults_and_rejects_unknown_values() -> None:
    assert autonomy_of(None) == "default"
    assert autonomy_of({}) == "default"
    assert autonomy_of({"autonomy": "unknown"}) == "default"
    assert autonomy_of({"autonomy": "conservative"}) == "conservative"
    assert autonomy_of({"autonomy": "autonomous"}) == "autonomous"


def _gate(tier: str, *, basic: str, rules_decided: bool, name: str = "x") -> GateVerdict:
    h = Harness()
    return h.gate(
        ToolCall(id="1", name=name, arguments={}),
        tier=tier,
        ledger=h.state.ledger,
        connection="records",
        config={"read_before_write": False},
        basic=basic,  # type: ignore[arg-type]
        rules_decided=rules_decided,
        record_label="",
        identity=None,
    )


def test_gate_skips_posture_when_rules_decided() -> None:
    """A connection call the rules allowed runs: the basic setting was
    already applied by the evaluator, so the gate does not ask again."""
    for tier in ("write", "outward", "destructive", "irreversible"):
        assert _gate(tier, basic="vorsichtig", rules_decided=True).effect == "allow"


def test_gate_uses_basic_posture_for_control_tools() -> None:
    assert _gate("write", basic="vorsichtig", rules_decided=False).effect == "ask"
    assert _gate("write", basic="ausgewogen", rules_decided=False).effect == "allow"
    assert _gate("outward", basic="ausgewogen", rules_decided=False).effect == "ask"
    assert _gate("outward", basic="selbststaendig", rules_decided=False).effect == "allow"
    assert _gate("destructive", basic="selbststaendig", rules_decided=False).effect == "ask"
    assert _gate("read", basic="vorsichtig", rules_decided=False).effect == "allow"


def test_preview_uses_template_and_missing_keys_are_empty() -> None:
    assert (
        render_preview(
            tool="delete_record",
            connection="records",
            arguments={"id": 7},
            template="Delete {record} ({id}) for {missing}?",
            record="Customer #7",
        )
        == "Delete Customer #7 (7) for ?"
    )


def test_preview_falls_back_to_neutral_question() -> None:
    assert (
        render_preview(
            tool="change_record",
            connection="records",
            arguments={},
            template=None,
            record="Customer #7",
        )
        == "Allow records to run change_record on Customer #7?"
    )


def test_preview_without_a_record_does_not_end_on_nothing() -> None:
    """E2E F13: a send has no record, and the card asked "Allow email to run
    mail_reply on ?"."""
    assert (
        render_preview(
            tool="mail_reply",
            connection="email",
            arguments={"uid": 1},
            template=None,
            record="",
        )
        == "Allow email to run mail_reply?"
    )
