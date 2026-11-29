from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from oc8.agent.components import (
    COMPONENT_CATALOG,
    PROPS_SHAPE,
    ChartProps,
    ComponentPropsError,
    DataTableProps,
    RecordCardProps,
    validate_props,
)


def test_record_card_is_in_the_catalog() -> None:
    assert COMPONENT_CATALOG["record_card"] is RecordCardProps


def test_data_table_is_in_the_catalog() -> None:
    assert COMPONENT_CATALOG["data_table"] is DataTableProps


def test_bar_and_line_chart_are_in_the_catalog() -> None:
    assert COMPONENT_CATALOG["bar_chart"] is ChartProps
    assert COMPONENT_CATALOG["line_chart"] is ChartProps


def test_data_table_accepts_its_documented_shape() -> None:
    props = DataTableProps.model_validate(
        {
            "title": "Timesheets — Woche 34",
            "columns": [
                {"key": "name", "label": "Mitarbeiter"},
                {"key": "hours", "label": "Stunden"},
            ],
            "rows": [
                {"name": "Anna M.", "hours": "38.5"},
                {"name": "Ben K.", "hours": "40.0"},
            ],
            "caption": "Quelle: Odoo Timesheets",
        }
    )
    assert len(props.rows) == 2
    assert props.rows[0]["hours"] == "38.5"


def test_data_table_requires_at_least_one_column() -> None:
    with pytest.raises(ValidationError):
        DataTableProps.model_validate({"title": "x", "columns": []})


def test_chart_accepts_its_documented_shape() -> None:
    props = ChartProps.model_validate(
        {
            "title": "Stunden pro Woche",
            "labels": ["KW32", "KW33", "KW34"],
            "series": [{"name": "Team A", "values": [38.5, 40.0, 35.0]}],
        }
    )
    assert props.series[0].values == [38.5, 40.0, 35.0]


def test_chart_requires_at_least_one_series() -> None:
    with pytest.raises(ValidationError):
        ChartProps.model_validate({"title": "x", "labels": ["a"], "series": []})


def test_record_card_accepts_its_documented_shape() -> None:
    props = RecordCardProps.model_validate(
        {
            "title": "Acme GmbH — 12.400 €",
            "subtitle": "Verhandlung",
            "fields": [{"label": "Abschluss erwartet", "value": "2026-09-01"}],
            "link_label": "In CRM öffnen",
            "link_url": "https://crm.example.com/deals/42",
        }
    )
    assert props.title == "Acme GmbH — 12.400 €"
    assert props.fields[0].label == "Abschluss erwartet"


def test_an_unknown_prop_is_dropped_and_named_not_refused() -> None:
    """It used to be refused, and each refusal cost the person one more model
    step for a display-only slip (14 of 27 calls in a three-day sample). What
    is not a known field never reaches the page; `validate_props` names what
    it dropped so the tool result can tell the model."""
    props, ignored = validate_props(
        "record_card", {"title": "x", "source": "budget_overview", "unexpected": "y"}
    )
    assert props.model_dump(mode="json") == {
        "title": "x",
        "subtitle": None,
        "fields": [],
        "link_label": None,
        "link_url": None,
    }
    assert ignored == ["source", "unexpected"]


def test_record_card_requires_a_title() -> None:
    with pytest.raises(ValidationError):
        RecordCardProps.model_validate({"fields": []})


def test_data_table_accepts_plain_string_columns() -> None:
    props = DataTableProps.model_validate(
        {"title": "Angebote", "columns": ["Kunde", {"key": "sum", "label": "Summe"}]}
    )
    assert props.model_dump()["columns"] == [
        {"key": "Kunde", "label": "Kunde"},
        {"key": "sum", "label": "Summe"},
    ]


def test_data_table_coerces_scalar_row_values_to_text() -> None:
    props = DataTableProps.model_validate(
        {
            "title": "Angebote",
            "columns": ["Kunde", "Summe", "Anzahl", "Offen", "Notiz"],
            "rows": [{"Kunde": "A", "Summe": 269.1, "Anzahl": 3, "Offen": True, "Notiz": None}],
        }
    )
    assert props.rows == [
        {"Kunde": "A", "Summe": "269.1", "Anzahl": "3", "Offen": "true", "Notiz": ""}
    ]


def test_data_table_still_rejects_nested_row_values() -> None:
    with pytest.raises(ValidationError):
        DataTableProps.model_validate(
            {"title": "x", "columns": ["a"], "rows": [{"a": {"nested": 1}}]}
        )


# --- shapes models actually send (live eval runs), accepted where the meaning
# --- is unambiguous instead of costing a step each


def test_record_card_accepts_facts_for_fields() -> None:
    props, ignored = validate_props(
        "record_card",
        {"title": "Budget", "facts": [{"label": "Used", "value": "12 %"}]},
    )
    assert props.model_dump()["fields"] == [{"label": "Used", "value": "12 %"}]
    assert ignored == []


def test_record_card_fields_win_over_the_alias() -> None:
    props, ignored = validate_props(
        "record_card",
        {
            "title": "x",
            "fields": [{"label": "a", "value": "1"}],
            "facts": [{"label": "b", "value": "2"}],
        },
    )
    assert props.model_dump()["fields"] == [{"label": "a", "value": "1"}]
    assert ignored == ["facts"]


def test_record_card_accepts_facts_as_a_mapping_and_scalar_values() -> None:
    props, _ = validate_props(
        "record_card",
        {"title": "Budget", "fields": {"Used": 12.5, "Open": True, "Note": None}},
    )
    assert props.model_dump()["fields"] == [
        {"label": "Used", "value": "12.5"},
        {"label": "Open", "value": "true"},
        {"label": "Note", "value": ""},
    ]
    props, _ = validate_props(
        "record_card", {"title": "x", "fields": [{"label": "Count", "value": 3, "icon": "x"}]}
    )
    assert props.model_dump()["fields"] == [{"label": "Count", "value": "3"}]


def test_record_card_still_requires_a_title_and_text_values() -> None:
    with pytest.raises(ComponentPropsError):
        validate_props("record_card", {"facts": [{"label": "a", "value": "1"}]})
    with pytest.raises(ComponentPropsError):
        validate_props("record_card", {"title": "x", "fields": [{"label": "a", "value": {"n": 1}}]})
    with pytest.raises(ComponentPropsError):
        validate_props("record_card", {"title": "x" * 201})
    with pytest.raises(ComponentPropsError):
        validate_props("record_card", {"title": "x", "link_url": "h" * 2049})


def test_data_table_accepts_rows_as_arrays_aligned_to_the_columns() -> None:
    props, _ = validate_props(
        "data_table",
        {
            "title": "Deals",
            "columns": ["Kunde", "Summe"],
            "rows": [["Acme", 1200], ["Globex", None], ["Initech"], ["Too", "many", "cells"]],
        },
    )
    assert props.model_dump()["rows"] == [
        {"Kunde": "Acme", "Summe": "1200"},
        {"Kunde": "Globex", "Summe": ""},
        {"Kunde": "Initech"},
        {"Kunde": "Too", "Summe": "many"},
    ]


def test_data_table_zips_array_rows_with_the_keys_of_object_columns() -> None:
    props, _ = validate_props(
        "data_table",
        {
            "columns": [{"key": "c", "label": "Kunde"}, {"label": "Summe"}, {"key": "n"}],
            "rows": [["Acme", "1", "2"]],
        },
    )
    dumped = props.model_dump()
    assert dumped["columns"] == [
        {"key": "c", "label": "Kunde"},
        {"key": "Summe", "label": "Summe"},
        {"key": "n", "label": "n"},
    ]
    assert dumped["rows"] == [{"c": "Acme", "Summe": "1", "n": "2"}]


def test_a_table_or_chart_without_a_title_gets_an_empty_one() -> None:
    """Both renderers leave an empty title out; a card's title is the card."""
    props, _ = validate_props("data_table", {"columns": ["a"], "rows": [{"a": "1"}]})
    assert props.model_dump()["title"] == ""
    for key in ("bar_chart", "line_chart"):
        props, _ = validate_props(key, {"labels": ["a"], "series": [{"name": "s", "values": [1]}]})
        assert props.model_dump()["title"] == ""


def test_data_table_still_refuses_what_is_not_a_table() -> None:
    refused: tuple[dict[str, Any], ...] = (
        {"columns": ["a"], "rows": ["not a row"]},
        {"columns": ["a"], "rows": [{"a": ["nested"]}]},
        {"columns": ["a"], "rows": [[{"nested": 1}]]},
        {"columns": [], "rows": []},
        {"rows": [{"a": "1"}]},
        {"columns": ["a"], "rows": [{"a": "1"}] * 501},
    )
    for bad in refused:
        with pytest.raises(ComponentPropsError):
            validate_props("data_table", bad)


def test_the_error_is_one_short_line_that_names_the_expected_shape() -> None:
    with pytest.raises(ComponentPropsError) as info:
        validate_props("data_table", {"title": "x", "rows": "secret customer text"})
    message = str(info.value)
    assert "\n" not in message
    assert len(message) < 400
    assert "pydantic" not in message
    # Says what was wrong, and the shape to send instead...
    assert "columns" in message
    assert PROPS_SHAPE["data_table"] in message
    # ...without echoing what the model sent.
    assert "secret customer text" not in message


def test_every_component_has_a_shape_line_and_it_names_the_real_fields() -> None:
    assert set(PROPS_SHAPE) == set(COMPONENT_CATALOG)
    for key, model in COMPONENT_CATALOG.items():
        for name in model.model_fields:
            assert name in PROPS_SHAPE[key], (key, name)


def test_an_unknown_component_is_refused() -> None:
    with pytest.raises(ComponentPropsError, match="no such component"):
        validate_props("nope", {})
