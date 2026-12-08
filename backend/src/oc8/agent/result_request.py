"""A run that must end with a structured result (pure; no runtime imports).

The run's context carries `result_request`: the fields to fill, a label that
names the work, and the context key `submit_result` stores the values under
(`batch_result` for a batch row, `result` for a flow stage). Such a run is
offered `submit_result`, is reminded once if it tries to finish without it,
and never delegates or notifies its owner: its outcome is the result.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from oc8.batches.template import ResultColumn, column_from_json, column_json

RESULT_REQUEST_KEY = "result_request"
#: The context keys a result may be stored under: a batch row's and a flow
#: stage's. Any other key could overwrite context the run relies on.
RESULT_KEYS: frozenset[str] = frozenset({"batch_result", "result"})


@dataclass(frozen=True)
class ResultRequest:
    columns: list[ResultColumn]
    label: str
    result_key: str


def request_context(columns: Sequence[ResultColumn], *, label: str, result_key: str) -> dict:
    """The value to store under `RESULT_REQUEST_KEY`."""
    return {
        "columns": [column_json(c) for c in columns],
        "label": label,
        "result_key": result_key,
    }


def _parse(raw: Any) -> ResultRequest | None:
    if not isinstance(raw, Mapping):
        return None
    columns_raw, label, result_key = raw.get("columns"), raw.get("label"), raw.get("result_key")
    if not isinstance(columns_raw, list) or not columns_raw:
        return None
    columns = [column_from_json(c) for c in columns_raw]
    if any(c is None for c in columns):
        return None
    if not isinstance(label, str) or result_key not in RESULT_KEYS:
        return None
    return ResultRequest(
        columns=[c for c in columns if c is not None], label=label, result_key=result_key
    )


def result_request_of(context: Mapping[str, Any] | None) -> ResultRequest | None:
    """The structured result this run's context asks for, if any.

    A batch row's run enqueued before `result_request` existed names only its
    `batch`: its request is derived from the batch ref, for the same columns,
    label and `batch_result` key a newer row carries explicitly.
    """
    if not isinstance(context, Mapping):
        return None
    req = _parse(context.get(RESULT_REQUEST_KEY))
    if req is not None:
        return req
    # Imported here: batches.context writes this module's request_context.
    from oc8.batches.context import RESULT_KEY, batch_of

    ref = batch_of(context)
    if ref is None:
        return None
    return ResultRequest(columns=ref.result_columns, label=ref.label, result_key=RESULT_KEY)


__all__ = [
    "RESULT_KEYS",
    "RESULT_REQUEST_KEY",
    "ResultRequest",
    "request_context",
    "result_request_of",
]
