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
    left_out_note,
    validate_props,
)


def _key_label(columns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Columns as key and label only (format and align have their own test)."""
    return [{"key": c["key"], "label": c["label"]} for c in columns]


def test_record_card_is_in_the_catalog() -> None:
    assert COMPONENT_CATALOG["record_card"] is RecordCardProps


def test_data_table_is_in_the_catalog() -> None:
    assert COMPONENT_CATALOG["data_table"] is DataTableProps


def test_bar_and_line_chart_are_in_the_catalog() -> None:
    assert issubclass(COMPONENT_CATALOG["bar_chart"], ChartProps)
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
    assert _key_label(props.model_dump()["columns"]) == [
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
    assert _key_label(dumped["columns"]) == [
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


# --- review round: edge shapes


def test_duplicate_column_headings_keep_both_values() -> None:
    props, _ = validate_props(
        "data_table",
        {"columns": ["Betrag", "Betrag", "Betrag"], "rows": [["1", "2", "3"], {"Betrag": "9"}]},
    )
    dumped = props.model_dump()
    keys = [c["key"] for c in dumped["columns"]]
    assert len(set(keys)) == 3
    assert [c["label"] for c in dumped["columns"]] == ["Betrag", "Betrag", "Betrag"]
    assert [dumped["rows"][0][k] for k in keys] == ["1", "2", "3"]
    # A row keyed by the heading fills every column of that heading, as before.
    assert [dumped["rows"][1][k] for k in keys] == ["9", "9", "9"]


def test_a_null_title_is_a_missing_title() -> None:
    props, _ = validate_props("data_table", {"title": None, "columns": ["a"]})
    assert props.model_dump()["title"] == ""
    props, _ = validate_props(
        "bar_chart", {"title": None, "labels": ["a"], "series": [{"name": "s", "values": [1]}]}
    )
    assert props.model_dump()["title"] == ""
    with pytest.raises(ComponentPropsError, match="title"):
        validate_props("record_card", {"title": None})


def test_numeric_headings_and_labels_become_text() -> None:
    props, _ = validate_props(
        "data_table",
        {"columns": [2024, {"key": 2025, "label": 2025}], "rows": [[1, 2], {"2024": 3}]},
    )
    dumped = props.model_dump()
    assert _key_label(dumped["columns"]) == [
        {"key": "2024", "label": "2024"},
        {"key": "2025", "label": "2025"},
    ]
    assert dumped["rows"] == [{"2024": "1", "2025": "2"}, {"2024": "3"}]
    props, _ = validate_props(
        "line_chart", {"labels": [2023, 2024.5, "Q1"], "series": [{"name": 7, "values": [1, 2, 3]}]}
    )
    dumped = props.model_dump()
    assert dumped["labels"] == ["2023", "2024.5", "Q1"]
    assert dumped["series"][0]["name"] == "7"
    props, _ = validate_props("record_card", {"title": 2024, "fields": [{"label": 1, "value": 2}]})
    assert props.model_dump()["title"] == "2024"
    assert props.model_dump()["fields"] == [{"label": "1", "value": "2"}]


def test_dropped_nested_keys_are_named_too() -> None:
    _, ignored = validate_props(
        "record_card",
        {"title": "x", "facts": [{"label": "a", "value": "1", "icon": "x"}], "source": "y"},
    )
    assert ignored == ["fields[].icon", "source"]
    _, ignored = validate_props(
        "data_table", {"columns": [{"key": "a", "label": "A", "width": 3}], "rows": []}
    )
    assert ignored == ["columns[].width"]
    _, ignored = validate_props(
        "bar_chart", {"labels": ["a"], "series": [{"name": "s", "values": [1], "color": "red"}]}
    )
    assert ignored == ["series[].color"]


def test_what_the_model_is_told_is_bounded_whatever_it_sent() -> None:
    """Key names are the model's own text: they come back cut, and only a few."""
    huge = {f"{'k' * 500}{i}": "v" for i in range(50)}
    _, ignored = validate_props("record_card", {"title": "x", **huge})
    note = left_out_note(ignored)
    assert len(note) <= 300
    assert note.count("…") == 5
    assert "k" * 41 not in note
    assert "45 more" in note
    assert left_out_note([]) == ""

    with pytest.raises(ComponentPropsError) as info:
        validate_props(
            "data_table",
            {"columns": ["a"], "rows": [{("x" * 900): {"nested": 1}} for _ in range(10)]},
        )
    message = str(info.value)
    assert len(message) <= 300
    assert "x" * 41 not in message
    assert message.endswith(PROPS_SHAPE["data_table"])


# --- rich answers (agent-control spec §7)


def test_the_rich_answer_layouts_are_in_the_catalog() -> None:
    from oc8.agent.components import (
        DocumentProps,
        ProgressBarsProps,
        StatusCardsProps,
        StepsFlowProps,
    )

    assert COMPONENT_CATALOG["document"] is DocumentProps
    assert COMPONENT_CATALOG["status_cards"] is StatusCardsProps
    assert COMPONENT_CATALOG["progress_bars"] is ProgressBarsProps
    assert COMPONENT_CATALOG["steps_flow"] is StepsFlowProps


def test_a_document_takes_content_as_its_body_and_keeps_markup_as_text() -> None:
    props, ignored = validate_props(
        "document",
        {"title": "OPI - System Prompt", "content": "## Rolle\n<script>x</script>", "x": 1},
    )
    dumped = props.model_dump()
    # Stored as text: the page renders it as markdown without raw HTML.
    assert dumped["body"] == "## Rolle\n<script>x</script>"
    assert ignored == ["x"]


def test_a_document_needs_a_body() -> None:
    with pytest.raises(ComponentPropsError, match="body"):
        validate_props("document", {"title": "x"})


def test_status_card_tones_are_normalised_and_unknown_ones_are_info() -> None:
    props, _ = validate_props(
        "status_cards",
        {
            "cards": [
                {"tone": "success", "label": "Akzeptiert", "title": "Zuweisung"},
                {"tone": "Warning", "title": "3 Unklarheiten", "subtitle": "vorher klären"},
                {"tone": "javascript:alert(1)", "title": 5},
                {"title": "ohne Ton", "items": [{"title": "a", "subtitle": "b"}]},
            ]
        },
    )
    cards = props.model_dump()["cards"]
    assert [c["tone"] for c in cards] == ["ok", "warn", "info", "info"]
    assert cards[2]["title"] == "5"
    assert cards[3]["items"] == [{"title": "a", "subtitle": "b"}]


def test_status_cards_hold_at_most_four() -> None:
    with pytest.raises(ComponentPropsError):
        validate_props("status_cards", {"cards": [{"title": str(i)} for i in range(5)]})


def test_progress_bars_take_a_mapping_and_refuse_negative_values() -> None:
    props, _ = validate_props(
        "progress_bars",
        {"title": "Tokenbedarf", "rows": {"Triage": 470, "Analyse": "520"}, "total_label": "Alle"},
    )
    rows = props.model_dump()["rows"]
    assert [(r["label"], r["value"]) for r in rows] == [("Triage", 470.0), ("Analyse", 520.0)]
    with pytest.raises(ComponentPropsError):
        validate_props("progress_bars", {"rows": [{"label": "a", "value": -1}]})


def test_a_steps_flow_takes_plain_text_steps_and_tinted_branches() -> None:
    props, ignored = validate_props(
        "steps_flow",
        {
            "steps": ["Triage", {"title": "Validation", "subtitle": "Zuständigkeit"}],
            "branches": [
                {"tone": "green", "label": "Akzeptiert", "title": "Analyse"},
                {"tone": "yellow", "label": "Abgewiesen", "title": "Begründung", "x": 1},
            ],
        },
    )
    dumped = props.model_dump()
    assert dumped["steps"] == [
        {"title": "Triage", "detail": None},
        {"title": "Validation", "detail": "Zuständigkeit"},
    ]
    assert [b["tone"] for b in dumped["branches"]] == ["ok", "warn"]
    assert ignored == ["branches[].x"]


# --- the shared display toolkit (agent-control spec §7, follow-up)

_VALID: dict[str, dict[str, Any]] = {
    "callout": {"tone": "warning", "title": "Achtung", "body": "**Vor** dem Lauf klären."},
    "key_value": {"groups": [{"title": "Odoo", "items": {"Modell": "helpdesk.ticket"}}]},
    "stat_tiles": {"tiles": [{"label": "Umsatz", "value": "600.000 €", "delta": "+12 %"}]},
    "checklist": {"items": ["Zugang", {"text": "Regeln", "state": "blocked", "note": "fehlt"}]},
    "timeline": {"events": [{"date": "2026-12-01", "title": "Start", "tone": "success"}]},
    "comparison": {
        "options": [{"name": "A", "pros": ["schnell"], "recommended": True}, {"name": "B"}]
    },
    "cards_grid": {
        "cards": [{"title": "OPI", "badges": ["aktiv"], "link": {"kind": "agent", "id": "a-1"}}]
    },
    "tabs": {"sections": [{"title": "Kurz", "body": "x"}]},
    "accordion": {
        "sections": [
            {"title": "Details", "component": {"component_key": "quote", "props": {"text": "q"}}}
        ]
    },
    "code": {"code": "SELECT 1", "language": "sql", "filename": "q.sql"},
    "diff": {"patch": "--- a\n+++ b\n-x\n+y"},
    "pie_chart": {"labels": ["A", "B"], "values": [3, 1], "donut": True},
    "quote": {"text": "Wer misst, misst Mist.", "source": "Volksmund"},
    "divider": {"label": "Anhang"},
    "image": {"file_id": "00000000-0000-4000-8000-000000000001", "alt": "Diagramm"},
    "tree": {
        "root": {
            "title": "Du privat",
            "children": [{"title": "Holding", "tone": "warn", "children": ["OPaaS", "Ginkgo"]}],
        },
        "footnote": [{"title": "Später zusätzlich", "tone": "muted"}],
        "caption": "Angestrebte Struktur",
    },
}


@pytest.mark.parametrize("key", sorted(_VALID))
def test_every_toolkit_layout_accepts_its_documented_shape(key: str) -> None:
    props, ignored = validate_props(key, _VALID[key])
    assert ignored == []
    assert props.model_dump(mode="json")


def test_every_toolkit_layout_has_a_valid_example_here() -> None:
    new = set(COMPONENT_CATALOG) - {
        "record_card", "data_table", "bar_chart", "line_chart",
        "document", "status_cards", "progress_bars", "steps_flow",
    }  # fmt: skip
    assert new == set(_VALID)


@pytest.mark.parametrize(
    ("key", "props"),
    [
        ("callout", {"title": "no body"}),
        ("key_value", {"title": "nothing"}),
        ("stat_tiles", {"tiles": [{"label": "x"}] * 9}),
        ("checklist", {"items": []}),
        ("comparison", {"options": [{"name": "only one"}]}),
        ("cards_grid", {"cards": [{"title": "x", "link": {"kind": "agent", "id": "../../etc"}}]}),
        ("tabs", {"sections": [{"title": "empty"}]}),
        (
            "tabs",
            {"sections": [{"title": "t", "component": {"component_key": "tabs", "props": {}}}]},
        ),
        (
            "tabs",
            {"sections": [{"title": "t", "component": {"component_key": "nope", "props": {}}}]},
        ),
        ("code", {"code": "x", "language": "js<script>"}),
        ("diff", {"before": "only before"}),
        ("pie_chart", {"labels": ["a", "b"], "values": [1]}),
        ("pie_chart", {"labels": ["a"], "values": [-1]}),
        ("image", {"url": "javascript:alert(1)"}),
        ("image", {"url": "http://plain.example/a.png"}),
        ("image", {"file_id": "../secret"}),
        ("image", {}),
        ("tree", {"root": {"title": "r", "children": [{"title": str(i)} for i in range(7)]}}),
        (
            "tree",
            {
                "root": {
                    "title": "0",
                    "children": [
                        {
                            "title": "1",
                            "children": [
                                {
                                    "title": "2",
                                    "children": [
                                        {
                                            "title": "3",
                                            "children": [
                                                {"title": "4", "children": [{"title": "5"}]}
                                            ],
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                }
            },
        ),
        ("quote", {"text": "x" * 4001}),
    ],
)
def test_toolkit_props_out_of_bounds_are_refused(key: str, props: dict[str, Any]) -> None:
    with pytest.raises(ComponentPropsError):
        validate_props(key, props)


def test_a_giant_payload_is_refused_before_validation() -> None:
    with pytest.raises(ComponentPropsError, match="too large"):
        validate_props("callout", {"body": "x", "junk": "y" * 60_000})


def test_nested_components_are_validated_and_normalised() -> None:
    props, _ = validate_props(
        "tabs",
        {
            "sections": [
                {"label": "A", "component": {"component_key": "callout", "props": {"text": "n"}}}
            ]
        },
    )
    section = props.model_dump()["sections"][0]
    assert section["title"] == "A"
    assert section["component"]["props"] == {"tone": "info", "title": None, "body": "n"}


def test_table_columns_take_format_alignment_and_row_tones() -> None:
    props, _ = validate_props(
        "data_table",
        {
            "columns": [
                {"key": "n", "label": "Name"},
                {"key": "b", "label": "Betrag", "format": "Currency", "align": "right"},
                {"key": "s", "label": "Status", "format": "sparkle"},
            ],
            "rows": [{"n": "A", "b": 12.5, "s": "offen"}],
            "row_tones": ["warning", None],
        },
    )
    dumped = props.model_dump()
    assert [(c["format"], c["align"]) for c in dumped["columns"]] == [
        ("text", "left"),
        ("currency", "right"),
        ("text", "left"),
    ]
    assert dumped["row_tones"] == ["warn", None]
    assert dumped["sortable"] is True


def test_markup_stays_text_in_every_field() -> None:
    props, _ = validate_props(
        "cards_grid",
        {"cards": [{"title": "<img src=x onerror=alert(1)>", "body": "<script>x</script>"}]},
    )
    card = props.model_dump()["cards"][0]
    assert card["title"] == "<img src=x onerror=alert(1)>"
    assert card["body"] == "<script>x</script>"


def test_a_stat_tile_colour_is_its_tone_and_trend_is_a_lenient_alias() -> None:
    props, ignored = validate_props(
        "stat_tiles",
        {
            "tiles": [
                {"label": "Offen", "value": "37", "delta": "-8", "tone": "good"},
                {"label": "Antwortzeit", "value": "3,4 h", "delta": "+0,6 h", "trend": "down"},
                {"label": "Läufe", "value": "1.204", "trend": "up"},
                {"label": "x", "value": "1", "tone": "sparkly"},
            ]
        },
    )
    assert ignored == []
    tones = [t["tone"] for t in props.model_dump()["tiles"]]
    assert tones == ["good", "bad", "good", "neutral"]
    assert "trend" not in props.model_dump()["tiles"][0]
