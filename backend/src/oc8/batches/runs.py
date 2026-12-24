"""The runs of a batch's rows."""

from __future__ import annotations

import uuid

from sqlalchemy import ColumnElement, Subquery, Text, cast, func, literal, select, true, union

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
    row = m.AgentBatchRow
    starts = func.generate_series(1, row.runs_started).table_valued("start").render_derived()
    parts = (literal("batch"), row.batch_id, row.id, starts.c.start)
    key = func.concat_ws(":", *(cast(part, Text) for part in parts))
    # One look into the index for each key: a join would read every run there is.
    started = (
        select(m.AgentRun.id)
        .where(m.AgentRun.tenant_id == row.tenant_id, m.AgentRun.idempotency_key == key)
        .correlate(row, starts)
        .scalar_subquery()
    )
    by_key = select(
        row.id.label("row_id"), row.batch_id.label("batch_id"), started.label("run_id")
    ).join_from(row, starts, true())
    noted = select(row.id, row.batch_id, row.agent_run_id)
    every = union(by_key.where(*where), noted.where(*where)).subquery()
    return select(every).where(every.c.run_id.is_not(None)).subquery("runs_of_rows")
