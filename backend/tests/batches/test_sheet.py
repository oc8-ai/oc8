"""Sheet parsing for batch runs."""

from datetime import datetime
from io import BytesIO

import openpyxl
import pytest

from oc8.batches.sheet import (
    MAX_FILE_BYTES,
    SheetRejected,
    parse_sheet,
)


def _csv(text: str) -> bytes:
    return text.encode("utf-8")


def _code(raw: bytes, name: str = "a.csv") -> str:
    with pytest.raises(SheetRejected) as exc:
        parse_sheet(raw, name)
    return exc.value.code


def test_german_excel_csv():
    text = "Name;Stadt\r\nMüller;Köln\r\n"
    for raw in (text.encode("cp1252"), text.encode("utf-8-sig")):
        sheet = parse_sheet(raw, "leads.csv")
        assert sheet.columns == ["Name", "Stadt"]
        assert sheet.rows == [{"Name": "Müller", "Stadt": "Köln"}]


def test_xlsx_first_sheet_and_cell_types():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["A", "B", "C", "D", "E"])
    ws.append([5.0, True, datetime(2026, 3, 1), None, " x "])
    wb.create_sheet("Other").append(["ignored"])
    buf = BytesIO()
    wb.save(buf)
    sheet = parse_sheet(buf.getvalue(), "d.xlsx")
    assert sheet.columns == ["A", "B", "C", "D", "E"]
    assert sheet.rows == [{"A": "5", "B": "true", "C": "2026-03-01", "D": "", "E": "x"}]


def test_limits():
    rows = "\n".join(["v"] * 1001)
    assert _code(_csv("h\n" + rows)) == "too_many_rows"
    assert _code(_csv(",".join(f"c{i}" for i in range(51)) + "\n")) == "too_many_columns"
    with pytest.raises(SheetRejected) as exc:
        parse_sheet(_csv("h\n" + "x" * 2001), "a.csv")
    assert exc.value.code == "cell_too_long"
    assert "row 1" in exc.value.message
    assert _code(b"x" * (MAX_FILE_BYTES + 1)) == "too_large"
    assert _code(b"a", "a.xls") == "unsupported_type"
    assert _code(b"not zip", "a.xlsx") == "unreadable"
    assert _code(_csv("A,a\n1,2")) == "duplicate_column"
    assert _code(_csv("A,B\n")) == "empty"


def test_blank_header_and_empty_rows():
    sheet = parse_sheet(_csv("Name,,City\nAnn,x,Bonn\n,,\n"), "a.csv")
    assert sheet.columns == ["Name", "Column 2", "City"]
    assert len(sheet.rows) == 1
