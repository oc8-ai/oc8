"""The start data a flow trigger builds from its event
(`flow_triggers.build_start_data`) and the check of its mapping."""

from __future__ import annotations

from typing import Any

from oc8.collab.flow_triggers import MAX_FIXED_VALUES, build_start_data, start_data_refusal


def test_start_data_is_the_event_plus_mapped_and_fixed_fields() -> None:
    config = {
        "startData": {
            "map": {"kunde": "$.event.from.address", "betreff": "event.subject"},
            "fixed": {"quelle": "mail", "prio": 2},
        }
    }
    payload = {"from": {"address": "a@b.de"}, "subject": "Hi"}
    assert build_start_data(config, payload)[0] == {
        "event": payload,
        "kunde": "a@b.de",
        "betreff": "Hi",
        "quelle": "mail",
        "prio": 2,
    }


def test_a_mapped_field_falls_back_to_its_fixed_value() -> None:
    config = {"startData": {"map": {"kunde": "$.event.from"}, "fixed": {"kunde": "unknown"}}}
    assert build_start_data(config, {})[0]["kunde"] == "unknown"
    assert build_start_data(config, {"from": "x"})[0]["kunde"] == "x"
    # Without a fixed value a path the event lacks leaves the field out.
    assert "kunde" not in build_start_data({"startData": {"map": {"kunde": "$.event.x"}}}, {})[0]


def test_start_data_never_sets_what_the_engine_owns() -> None:
    config = {
        "startData": {
            "map": {"__trigger_depth": "$.event.d", "stages": "$.event.s", "event": "$.event.e"},
            "fixed": {"__trigger_id": "x", "__starter_token_role": "org_admin", "stages": 1},
        }
    }
    data = build_start_data(config, {"d": 0, "s": 1, "e": 2})[0]
    assert data == {"event": {"d": 0, "s": 1, "e": 2}}


def test_a_mapping_reads_only_the_event() -> None:
    """A path outside `event`, or into an engine key, reads nothing."""
    config = {"startData": {"map": {"a": "$.stages", "b": "$.__trigger_depth", "c": "$.event"}}}
    data = build_start_data(config, {"x": 1})[0]
    assert "a" not in data and "b" not in data
    assert data["c"] == {"x": 1}


def test_a_malformed_mapping_is_ignored_and_refused_by_the_check() -> None:
    bad: Any
    for bad in (
        "x",
        {"map": "x"},
        {"map": {"a": 1}},
        {"fixed": []},
        {"map": {"a": "$.other.x"}},
        {"map": {"__a": "$.event.x"}},
        {"fixed": {"stages": 1}},
        {"other": {}},
    ):
        assert start_data_refusal(bad) is not None, bad
        assert build_start_data({"startData": bad}, {"x": 1})[0]["event"] == {"x": 1}
    assert start_data_refusal(None) is None
    assert start_data_refusal({"map": {"kunde": "$.event.from"}, "fixed": {"q": [1]}}) is None


def test_fixed_values_are_capped() -> None:
    fixed = {f"f{n}": n for n in range(MAX_FIXED_VALUES + 1)}
    assert start_data_refusal({"fixed": fixed}) is not None
    assert start_data_refusal({"fixed": dict(list(fixed.items())[:MAX_FIXED_VALUES])}) is None
    data = build_start_data({"startData": {"fixed": fixed}}, {})[0]
    assert len(data) == MAX_FIXED_VALUES + 1  # the first values, and the event
    assert f"f{MAX_FIXED_VALUES}" not in data
