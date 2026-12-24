"""The runs of a batch's rows."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    Subquery,
    Text,
    Uuid,
    any_,
    cast,
    func,
    literal,
    select,
    true,
    union,
)
from sqlalchemy.dialects.postgresql import array

from oc8 import models as m


def key_of_start(batch_id: uuid.UUID, row_id: uuid.UUID, start: int) -> str:
    """The idempotency key of a row's run, by which of its starts it is."""
    return f"batch:{batch_id}:{row_id}:{start}"


def runs_of_rows(*where: ColumnElement[bool]) -> Subquery:
    """Every run the batch rows `where` admits ever had, earlier tries and a run
    not noted on its row yet included, as `row_id`, `batch_id`, `run_id`: what a
    row still says may be from any of them.

    By the keys (`key_of_start`), as each run has had one from its start and
    nothing takes it away, where a stored list would have to be kept up in every
    place that starts a row. `runs_started` is lowered only for a start that
    made no run."""
    row, run = m.AgentBatchRow, m.AgentRun
    # 1 to `runs_started`. Not `generate_series`: Postgres takes any it cannot
    # work out beforehand for 1,000 rows, and at that price compiles the whole
    # statement each time (`jit_above_cost`), which takes half a second.
    each = func.array_fill(0, array([row.runs_started]))
    starts = func.unnest(each).table_valued("zero", with_ordinality="start").render_derived()
    parts = (literal("batch"), row.batch_id, row.id, starts.c.start)
    keys = select(func.concat_ws(":", *(cast(part, Text) for part in parts)))
    asked = keys.select_from(row).join(starts, true()).where(*where)
    # The keys as one list, looked up in the index; each names its row.
    by_key = select(
        cast(func.split_part(run.idempotency_key, ":", 3), Uuid).label("row_id"),
        cast(func.split_part(run.idempotency_key, ":", 2), Uuid).label("batch_id"),
        run.id.label("run_id"),
    ).where(
        run.tenant_id == any_(_list(select(row.tenant_id).where(*where).distinct())),
        run.idempotency_key == any_(_list(asked)),
    )
    noted = select(row.id, row.batch_id, row.agent_run_id).where(
        row.agent_run_id.is_not(None), *where
    )
    return union(by_key, noted).subquery("runs_of_rows")


def _list(values: Select[Any]) -> ColumnElement[Any]:
    return func.array(values.scalar_subquery())
