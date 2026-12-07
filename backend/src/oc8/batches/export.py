"""Export batch results as CSV or XLSX, never writing live formulas (pure)."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

import openpyxl
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

FIXED_COLUMNS = ("Status", "Error", "Run")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True)
class ExportRow:
    input: dict[str, str]
    result: dict[str, Any] | None
    status: str
    error: str | None
    run_url: str | None


def _safe(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def _values(row: ExportRow, columns: list[str], result_columns: list[str]) -> list[Any]:
    result = row.result or {}
    return [
        *(row.input.get(c, "") for c in columns),
        *("" if result.get(c) is None else result[c] for c in result_columns),
        row.status,
        row.error or "",
        row.run_url or "",
    ]


def export_rows(
    *,
    columns: list[str],
    result_columns: list[str],
    rows: Iterable[ExportRow],
    fmt: Literal["xlsx", "csv"],
) -> bytes:
    header = [*columns, *result_columns, *FIXED_COLUMNS]
    if fmt == "csv":
        buf = io.StringIO(newline="")
        writer = csv.writer(buf)
        writer.writerow([_safe(h) for h in header])
        for row in rows:
            writer.writerow([_safe(v) for v in _values(row, columns, result_columns)])
        return buf.getvalue().encode("utf-8-sig")

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet()

    def cell(value: Any) -> WriteOnlyCell:
        if isinstance(value, str):
            value = ILLEGAL_CHARACTERS_RE.sub("", value)
        c = WriteOnlyCell(ws, value=value)
        if isinstance(value, str):
            c.data_type = "s"
        return c

    ws.append([cell(h) for h in header])
    for row in rows:
        ws.append([cell(v) for v in _values(row, columns, result_columns)])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
