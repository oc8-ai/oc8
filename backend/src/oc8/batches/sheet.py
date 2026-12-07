"""Parse an uploaded CSV/XLSX into header + rows of text (pure, no I/O)."""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

import openpyxl

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 1000
MAX_COLUMNS = 50
MAX_CELL_CHARS = 2000
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
_MAX_BLANK_RUN = 100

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


def _read_csv(raw: bytes) -> Iterator[list[str]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    try:
        dialect: Any = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    try:
        for row in csv.reader(io.StringIO(text, newline=""), dialect):
            yield [c.strip() for c in row]
    except csv.Error as exc:
        raise SheetRejected("unreadable", f"The CSV file could not be read: {exc}") from exc


def _check_zip(raw: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile as exc:
        raise SheetRejected("unreadable", "The XLSX file could not be read.") from exc
    total = sum(i.file_size for i in infos)
    ratio = max((i.file_size / max(i.compress_size, 1) for i in infos), default=0)
    if total > MAX_UNCOMPRESSED_BYTES or ratio > MAX_COMPRESSION_RATIO:
        raise SheetRejected("too_large", "The workbook expands to an unreasonable size.")


def _read_xlsx(raw: bytes) -> Iterator[list[str]]:
    if not raw.startswith(b"PK"):
        raise SheetRejected("unreadable", "The file is not a valid XLSX workbook.")
    _check_zip(raw)
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:
        raise SheetRejected("unreadable", "The XLSX file could not be read.") from exc
    try:
        ws = wb.worksheets[0]
        for row in ws.iter_rows(values_only=True, max_col=MAX_COLUMNS + 1):
            yield [_cell_text(v) for v in row]
    except SheetRejected:
        raise
    except Exception as exc:
        raise SheetRejected("unreadable", "The XLSX file could not be read.") from exc
    finally:
        wb.close()


def _header(cells: Iterable[str]) -> list[str]:
    cells = list(cells)
    while cells and not cells[-1]:
        cells.pop()
    names = [c.strip() or f"Column {i}" for i, c in enumerate(cells, 1)]
    seen: set[str] = set()
    for name in names:
        if len(name) > MAX_CELL_CHARS:
            raise SheetRejected(
                "cell_too_long",
                f'Header column "{name[:40]}..." exceeds {MAX_CELL_CHARS} characters.',
            )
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

    def next_row() -> list[str] | None:
        blank_run = 0
        for cells in it:
            if any(cells):
                return cells
            blank_run += 1
            if blank_run >= _MAX_BLANK_RUN:
                return None  # trailing blanks carry no data
        return None

    header_cells = next_row()
    if header_cells is None:
        raise SheetRejected("no_header", "The file has no header row.")
    columns = _header(header_cells)
    if len(columns) > MAX_COLUMNS:
        raise SheetRejected("too_many_columns", f"The file has more than {MAX_COLUMNS} columns.")

    rows: list[dict[str, str]] = []
    while (cells := next_row()) is not None:
        if len(rows) >= MAX_ROWS:
            raise SheetRejected("too_many_rows", f"The file has more than {MAX_ROWS} data rows.")
        if any(cells[len(columns) :]):
            raise SheetRejected(
                "unreadable",
                f"row {len(rows) + 1} has more values than the header has columns.",
            )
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
