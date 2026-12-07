"""How a batch row's run names its batch (pure; no runtime or agent imports).

The run's context carries `batch` (which batch and row it is, and the result
columns it must fill) and, once the agent has answered, `batch_result`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from oc8 import models as m
from oc8.batches.template import ResultColumn, render

#: `AgentRun.source` of a real batch row's run (a trial row's is "rehearsal").
BATCH_SOURCE = "batch"
BATCH_KEY = "batch"
RESULT_KEY = "batch_result"
FINISH_LINE = "When you are done, call submit_result once with the result for this row."


@dataclass(frozen=True)
class BatchRef:
    batch_id: UUID
    row_id: UUID
    row_index: int
    label: str
    result_columns: list[ResultColumn]


def _column(raw: Any) -> ResultColumn | None:
    if not isinstance(raw, Mapping):
        return None
    name, description, ctype, options = (
        raw.get("name"),
        raw.get("description", ""),
        raw.get("type", "string"),
        raw.get("options", []),
    )
    if not isinstance(name, str) or not name:
        return None
    if not isinstance(description, str) or not isinstance(ctype, str):
        return None
    if not isinstance(options, (list, tuple)) or not all(isinstance(o, str) for o in options):
        return None
    return ResultColumn(name, description, ctype, tuple(options))


def batch_of(context: Mapping[str, Any] | None) -> BatchRef | None:
    raw = context.get(BATCH_KEY) if isinstance(context, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    try:
        columns_raw = raw.get("result_columns")
        if not isinstance(columns_raw, list):
            return None
        columns = [_column(c) for c in columns_raw]
        label, index = raw.get("label"), raw.get("row_index")
        if (
            any(c is None for c in columns)
            or not isinstance(label, str)
            or not isinstance(index, int)
            or isinstance(index, bool)
        ):
            return None
        return BatchRef(
            batch_id=UUID(str(raw["batch_id"])),
            row_id=UUID(str(raw["row_id"])),
            row_index=index,
            label=label,
            result_columns=[c for c in columns if c is not None],
        )
    except (KeyError, ValueError, TypeError, AttributeError):
        return None


def batch_label(context: Mapping[str, Any] | None) -> str | None:
    ref = batch_of(context)
    return ref.label if ref is not None else None


def row_label(batch_name: str, row_index: int, *, rehearsal: bool) -> str:
    if rehearsal:
        return "test row"
    return f"Batch '{batch_name}', row {row_index + 1}"


def batch_context(*, batch: m.AgentBatch, row: m.AgentBatchRow) -> dict[str, Any]:
    columns = [
        {
            "name": c.get("name"),
            "description": c.get("description", ""),
            "type": c.get("type", "string"),
            "options": list(c.get("options") or []),
        }
        for c in batch.result_columns
    ]
    return {
        BATCH_KEY: {
            "batch_id": str(batch.id),
            "row_id": str(row.id),
            "row_index": row.row_index,
            "label": row_label(batch.name, row.row_index, rehearsal=row.rehearsal),
            "result_columns": columns,
        },
        "task": render(batch.instruction, row.input) + "\n\n" + FINISH_LINE,
    }


__all__ = [
    "BATCH_KEY",
    "BATCH_SOURCE",
    "FINISH_LINE",
    "RESULT_KEY",
    "BatchRef",
    "batch_context",
    "batch_label",
    "batch_of",
    "row_label",
]
