"""Template rendering and result columns."""

import pytest

from oc8.batches.template import (
    MAX_TEXT_RESULT,
    ResultColumn,
    ResultColumnsInvalid,
    column_from_json,
    column_json,
    parse_result_columns,
    render,
    result_schema,
    unknown_placeholders,
    validate_result,
)


def test_placeholders():
    assert unknown_placeholders("Hi {{ Name }} {{Mail}}", ["Name"]) == ["Mail"]
    assert render("Hi {{ Name }}", {"Name": "Ann"}) == "Hi Ann"


def test_result_columns_rules():
    with pytest.raises(ResultColumnsInvalid):
        parse_result_columns(
            [{"name": f"c{i}", "description": ""} for i in range(11)], source_columns=[]
        )
    for bad in ("name", "Status", "error", "Run"):
        with pytest.raises(ResultColumnsInvalid):
            parse_result_columns([{"name": bad, "description": "d"}], source_columns=["Name"])
    with pytest.raises(ResultColumnsInvalid):
        parse_result_columns(
            [{"name": "T", "description": "d", "type": "choice"}], source_columns=[]
        )
    cols = parse_result_columns([{"name": "X", "description": "d"}], source_columns=[])
    assert cols[0].type == "string"


def _cols():
    return [
        ResultColumn("Score", "s", "number"),
        ResultColumn("Tier", "t", "choice", ("A", "B")),
    ]


def test_result_schema_and_validation():
    schema = result_schema(_cols())
    assert schema["required"] == ["Score", "Tier"]
    assert schema["properties"]["Tier"]["enum"] == ["A", "B"]
    assert schema["additionalProperties"] is False
    assert validate_result(_cols(), {"Score": 3, "Tier": "A"}) == ({"Score": 3, "Tier": "A"}, [])
    value, errors = validate_result(_cols(), {"Score": "3", "Tier": "C"})
    assert value is None and len(errors) == 2
    dcols = [ResultColumn("D", "d", "date")]
    assert validate_result(dcols, {"D": "01.03.2026"})[0] is None


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_number_result_must_be_finite(value):
    # NaN and infinity are not JSON: a row's result must store and export.
    value_out, errors = validate_result([ResultColumn("N", "n", "number")], {"N": value})
    assert value_out is None
    assert errors == ['"N" must be a finite number']


def test_text_result_is_capped():
    cols = [ResultColumn("T", "t", "string")]
    assert validate_result(cols, {"T": "x" * MAX_TEXT_RESULT})[1] == []
    value, errors = validate_result(cols, {"T": "x" * (MAX_TEXT_RESULT + 1)})
    assert value is None
    assert errors == [f'"T" must be at most {MAX_TEXT_RESULT:,} characters']


# -- list results (flow agent stages only) -----------------------------------------

_ITEMS = [
    {"name": "article", "description": "Article", "type": "string"},
    {"name": "quantity", "type": "number"},
    {"name": "due", "type": "date"},
    {"name": "unit", "type": "choice", "options": ["pc", "kg"]},
]


def _list_field(**extra):
    return {
        "name": "positions",
        "description": "Lines",
        "type": "list",
        "item_fields": _ITEMS,
        **extra,
    }


def _list_cols():
    return parse_result_columns([_list_field()], source_columns=[], allow_list=True)


def test_list_columns_are_refused_unless_allowed():
    with pytest.raises(ResultColumnsInvalid, match=r"positions.*only.*flow"):
        parse_result_columns([_list_field()], source_columns=[])


def test_list_column_parses_with_its_item_fields():
    (col,) = _list_cols()
    assert col.type == "list"
    assert col.options == ()
    assert [(f.name, f.type) for f in col.item_fields] == [
        ("article", "string"),
        ("quantity", "number"),
        ("due", "date"),
        ("unit", "choice"),
    ]
    assert col.item_fields[3].options == ("pc", "kg")
    # scalar columns carry no item fields, even when some are sent
    (plain,) = parse_result_columns(
        [{"name": "X", "description": "d", "item_fields": _ITEMS}], source_columns=[]
    )
    assert plain.item_fields == ()


@pytest.mark.parametrize(
    "item_fields",
    [
        None,
        [],
        [{"name": f"f{i}"} for i in range(11)],
        [{"name": "inner", "type": "list", "item_fields": [{"name": "x"}]}],
        [{"name": "a.b"}],
        [{"name": "a{"}],
        [{"name": "a}"}],
        [{"name": "c", "type": "choice"}],
        [{"name": "x"}, {"name": "X"}],
        "article",
        ["article"],
    ],
)
def test_list_item_fields_follow_the_scalar_rules(item_fields):
    with pytest.raises(ResultColumnsInvalid, match="positions"):
        parse_result_columns(
            [_list_field(item_fields=item_fields)], source_columns=[], allow_list=True
        )


def test_list_column_round_trips_through_json():
    (col,) = _list_cols()
    assert column_from_json(column_json(col)) == col
    # a scalar column's stored form is unchanged
    assert column_json(ResultColumn("S", "s")) == {
        "name": "S",
        "description": "s",
        "type": "string",
        "options": [],
    }
    broken = {**column_json(col), "item_fields": [{"name": 5}]}
    assert column_from_json(broken) is None
    assert column_from_json({**column_json(col), "item_fields": []}) is None
    nested = {**column_json(col), "item_fields": [column_json(col)]}
    assert column_from_json(nested) is None


def test_list_schema():
    schema = result_schema(_list_cols())
    prop = schema["properties"]["positions"]
    assert prop["type"] == "array"
    assert prop["maxItems"] == 200
    assert prop["description"] == "Lines"
    items = prop["items"]
    assert items["type"] == "object"
    assert items["required"] == ["article", "quantity", "due", "unit"]
    assert items["additionalProperties"] is False
    assert items["properties"]["article"] == {"type": "string", "description": "Article"}
    assert items["properties"]["due"] == {"type": "string", "format": "date", "description": ""}
    assert items["properties"]["unit"]["enum"] == ["pc", "kg"]


def _line(**extra):
    return {"article": "Bolt", "quantity": 12, "due": "2026-12-24", "unit": "pc", **extra}


def test_list_validation_accepts_items():
    cols = _list_cols()
    assert validate_result(cols, {"positions": [_line(), _line(quantity=1.5)]}) == (
        {"positions": [_line(), _line(quantity=1.5)]},
        [],
    )
    assert validate_result(cols, {"positions": []})[1] == []


def test_list_validation_caps_the_items():
    cols = _list_cols()
    assert validate_result(cols, {"positions": [_line()] * 200})[1] == []
    value, errors = validate_result(cols, {"positions": [_line()] * 201})
    assert value is None
    assert errors == ['"positions" must have at most 200 items']


def test_list_validation_names_the_item():
    cols = _list_cols()
    value, errors = validate_result(
        cols,
        {
            "positions": [
                _line(),
                _line(quantity="12"),
                "Bolt",
                {"article": "Nut", "quantity": 1, "due": "2026-12-24", "unit": "t", "x": 1},
            ]
        },
    )
    assert value is None
    assert errors == [
        '"positions" item 2: "quantity" must be a number',
        '"positions" item 3 must be an object',
        '"positions" item 4: "unit" must be one of: pc, kg',
        '"positions" item 4: "x" is not an item field',
    ]
    value, errors = validate_result(cols, {"positions": {"article": "Bolt"}})
    assert errors == ['"positions" must be a list']
    line = {k: v for k, v in _line().items() if k != "due"}
    assert validate_result(cols, {"positions": [line]})[1] == [
        '"positions" item 1: "due" is missing'
    ]


def test_list_item_text_is_capped():
    cols = _list_cols()
    ok = _line(article="x" * MAX_TEXT_RESULT)
    assert validate_result(cols, {"positions": [ok]})[1] == []
    long = _line(article="x" * (MAX_TEXT_RESULT + 1))
    _, errors = validate_result(cols, {"positions": [long]})
    assert errors == [
        f'"positions" item 1: "article" must be at most {MAX_TEXT_RESULT:,} characters'
    ]
