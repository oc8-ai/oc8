"""Parse an uploaded CSV/XLSX into header + rows of text (pure, no I/O)."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

import openpyxl

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 1000
MAX_COLUMNS = 50
MAX_CELL_CHARS = 2000

RejectCode = Literal[
    "too_large",
    "unsupported_type",
    "unreadable",
    "empty",
    "no_header",
    "duplicate_column",
    "too_many_rows",
    "too_many_columns",
    "cell_too_long",
]

_CSV_TYPE = "text/csv"
_XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class SheetRejected(Exception):
    def __init__(self, code: RejectCode, message: str) -> None:
        super().__init__(message)
        self.code: RejectCode = code
        self.message = message


@dataclass(frozen=True)
class ParsedSheet:
    columns: list[str]
    rows: list[dict[str, str]]
    content_type: str


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        if value.time() == datetime.min.time():
            return value.date().isoformat()
        return value.isoformat(sep=" ", timespec="minutes")
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def _read_csv(raw: bytes) -> list[list[str]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    try:
        dialect: Any = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    try:
        return [
            [c.strip() for c in row] for row in csv.reader(io.StringIO(text, newline=""), dialect)
        ]
    except csv.Error as exc:
        raise SheetRejected("unreadable", f"The CSV file could not be read: {exc}") from exc


def _read_xlsx(raw: bytes) -> list[list[str]]:
    if not raw.startswith(b"PK"):
        raise SheetRejected("unreadable", "The file is not a valid XLSX workbook.")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        try:
            ws = wb.worksheets[0]
            return [[_cell_text(v) for v in row] for row in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    except SheetRejected:
        raise
    except Exception as exc:
        raise SheetRejected("unreadable", "The XLSX file could not be read.") from exc


def _header(cells: Iterable[str]) -> list[str]:
    cells = list(cells)
    while cells and not cells[-1]:
        cells.pop()
    names = [c.strip() or f"Column {i}" for i, c in enumerate(cells, 1)]
    seen: set[str] = set()
    for name in names:
        key = name.casefold()
        if key in seen:
            raise SheetRejected("duplicate_column", f'Column name "{name}" appears more than once.')
        seen.add(key)
    return names


def parse_sheet(raw: bytes, filename: str) -> ParsedSheet:
    if len(raw) > MAX_FILE_BYTES:
        raise SheetRejected(
            "too_large", f"The file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB."
        )
    lower = filename.lower()
    if lower.endswith(".csv"):
        table, content_type = _read_csv(raw), _CSV_TYPE
    elif lower.endswith(".xlsx"):
        table, content_type = _read_xlsx(raw), _XLSX_TYPE
    else:
        raise SheetRejected("unsupported_type", "Only .csv and .xlsx files are supported.")

    it = iter(table)
    header_cells: list[str] | None = None
    for cells in it:
        if any(cells):
            header_cells = cells
            break
    if header_cells is None:
        raise SheetRejected("no_header", "The file has no header row.")
    columns = _header(header_cells)
    if len(columns) > MAX_COLUMNS:
        raise SheetRejected("too_many_columns", f"The file has more than {MAX_COLUMNS} columns.")

    rows: list[dict[str, str]] = []
    for cells in it:
        if not any(cells):
            continue
        if len(rows) >= MAX_ROWS:
            raise SheetRejected("too_many_rows", f"The file has more than {MAX_ROWS} data rows.")
        row: dict[str, str] = {}
        for i, name in enumerate(columns):
            value = cells[i] if i < len(cells) else ""
            if len(value) > MAX_CELL_CHARS:
                raise SheetRejected(
                    "cell_too_long",
                    f'Cell in row {len(rows) + 1}, column "{name}" '
                    f"exceeds {MAX_CELL_CHARS} characters.",
                )
            row[name] = value
        rows.append(row)
    if not rows:
        raise SheetRejected("empty", "The file has no data rows.")
    return ParsedSheet(columns=columns, rows=rows, content_type=content_type)
