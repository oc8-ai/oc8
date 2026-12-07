"""Template rendering and result columns."""

import pytest

from oc8.batches.template import (
    MAX_TEXT_RESULT,
    ResultColumn,
    ResultColumnsInvalid,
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
