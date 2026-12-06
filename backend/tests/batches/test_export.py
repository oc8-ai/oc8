"""Result export."""

import csv
from io import BytesIO, StringIO

import openpyxl

from oc8.batches.export import ExportRow, export_rows

ROWS = [ExportRow({"A": "=1+1"}, {"R": "@SUM(A1)"}, "done", None, "http://x/run")]


def test_export_never_writes_formulas():
    raw = export_rows(columns=["A"], result_columns=["R"], rows=ROWS, fmt="csv")
    table = list(csv.reader(StringIO(raw.decode("utf-8-sig"))))
    assert table[0] == ["A", "R", "Status", "Error", "Run"]
    assert table[1][0] == "'=1+1"
    assert table[1][1] == "'@SUM(A1)"

    raw = export_rows(columns=["A"], result_columns=["R"], rows=ROWS, fmt="xlsx")
    ws = openpyxl.load_workbook(BytesIO(raw)).active
    header = [c.value for c in ws[1]]
    assert header[-3:] == ["Status", "Error", "Run"]
    cell = ws["A2"]
    assert cell.data_type == "s" and cell.value == "=1+1"
    assert ws["B2"].data_type == "s"
