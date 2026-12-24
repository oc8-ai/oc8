"""For-each stages: a flow stage that runs a named agent once per item of a
list, as a batch the flow creates and owns.

Firing happens in two steps, as for agent stages. `fire_for_each_stage` runs
inside the flow engine's locked transaction and never commits: it leaves the
stage `running` and asks for its batch to be created once that transaction
commits. The start, in a session of its own and under the flow run's lock,
re-checks the agent and the starter's reach, resolves the items (an earlier
stage's list result, or start data -- a start value that is a string starting
with `[` is read as JSON), renders each item's instruction into its row's
`task`, creates the batch (`batches.service.create_batch`, batch instruction
`{{task}}`), notes its id on the stage and starts it without a rehearsal.
Any refusal fails the stage with a readable reason. Starting is idempotent:
a stage that has its batch, or whose batch exists, gets no second one.

The batch driver runs the rows (one at a time, each retried up to the
stage's `retries`, each stopped at its `timeout_minutes`) and, whichever way
the batch ends, asks for the stage to be settled once that is committed
(`schedule_batch_end`): `completed` when every item is done, `failed`
otherwise, with the result table (`result_table`) either way. Housekeeping
(`sweep_all_flow_for_each_stages`) restarts a lost start and settles a
stage whose batch ended with nobody settling it.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.batches.runs import runs_of_rows
from oc8.batches.template import ResultColumnsInvalid, parse_result_columns
from oc8.collab.flow_agent_stage import (
    NO_STARTER,
    STAGE_GONE,
    VERSION_GONE,
    _agent_refusal,
    _fail,
    _flow_name,
    _rebind,
    _spawn,
    _spec_of,
    _start_due,
    check_start_reach,
    trigger_refusal,
)
from oc8.collab.flow_context import (
    EVENT_FIELDS_KEY,
    MAX_INSTRUCTION_CHARS,
    STARTER_TOKEN_ROLE_KEY,
    from_outside,
    read_path,
    render,
    repeat_overlay,
    round_of,
    set_stage,
    stage_state,
)
from oc8.collab.flow_engine import FlowError, record_outcome
from oc8.collab.flow_spec import ITEM, TASK_COLUMN, FlowSpec, FlowSpecError, Stage, parse_flow_spec
from oc8.data_rights.asker import TEXT_AUTHORS_KEY, narrow_flow
from oc8.realtime.emit import call_after_commit

logger = logging.getLogger(__name__)

#: The most items one for-each stage runs.
MAX_ITEMS = 1000
#: The first rows of the table the flow context keeps; the batch holds all.
TABLE_ROWS = 50
#: The longest text a kept row carries per value.
TABLE_TEXT_CHARS = 500
#: The batch column of a list of texts: the item itself, for the export.
TEXT_ITEM_COLUMN = "item"
BATCH_GONE = "The stage's batch no longer exists"
#: Why a stage failed whose start raised something unexpected (the details
#: go to the log, not to the flow run).
COULD_NOT_START = "This stage could not start"
#: Item fields the batch's export already has a column for.
_TAKEN_COLUMNS = frozenset({TASK_COLUMN, "status", "error", "run"})
#: The longest item field name, the most distinct item fields, and the
#: longest value one item field (or a text item) may hold.
MAX_COLUMN_CHARS = 100
MAX_ITEM_COLUMNS = 50
MAX_CELL_CHARS = 2000
BATCH_CANCELLED = "The batch was cancelled"
#: Stage-state key: how many items the stage runs.
ITEMS_COUNT_KEY = "items_count"
#: Stage-state key: whether the items are texts or flat objects.
ITEM_KIND_KEY = "item_kind"

_ENDED = ("completed", "cancelled", "failed")
_SCALARS = (str, int, float, bool, type(None))


# ------------------------------------------------------------------- items


def _start_key(path: str) -> bool:
    return not path.startswith("stages.")


def resolve_items(run: m.FlowRun, path: str) -> list[Any] | str:
    """The items at `path` in the flow run's context, or why there are none
    to run: a list of 1..`MAX_ITEMS` texts or flat objects (values that are
    texts, numbers, booleans or empty), not both mixed."""
    shown = f"'{path}'"
    if not _start_key(path):
        source = path.split(".")[1]
        status = stage_state(run, source).get("status")
        if status != "completed":
            ended = f"ended as {status}" if status else "has not run"
            return f"The items come from stage '{source}', which {ended}"
    value = read_path(run.context or {}, path)
    if isinstance(value, str) and _start_key(path) and value.lstrip().startswith("["):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            # RecursionError: nested too deeply to read.
            return f"The start value {shown} is not a valid JSON list"
    if value is None:
        return f"There are no items at {shown}"
    if not isinstance(value, list):
        return f"The items at {shown} are not a list"
    if not value:
        return f"The list at {shown} has no items"
    if len(value) > MAX_ITEMS:
        return f"The list at {shown} has {len(value)} items; at most {MAX_ITEMS} are allowed"
    texts = all(isinstance(item, str) for item in value)
    if texts:
        for number, item in enumerate(value, start=1):
            if "\x00" in item:
                return f"Item {number} of {shown} contains a NUL character"
    else:
        if any(isinstance(item, str) for item in value):
            return f"The items at {shown} mix texts and objects"
        for number, item in enumerate(value, start=1):
            if not isinstance(item, Mapping):
                return f"Item {number} of {shown} is neither a text nor an object"
            for key, field in item.items():
                if not isinstance(key, str) or not isinstance(field, _SCALARS):
                    return (
                        f"Item {number} of {shown} is not flat: "
                        f"field '{key}' holds a list or an object"
                    )
                if "\x00" in key or (isinstance(field, str) and "\x00" in field):
                    return f"Item {number} of {shown} contains a NUL character"
    return list(value)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _column_refusal(number: int, key: str, cell: str) -> str | None:
    """Why an item's field cannot be a column of the batch's export, or
    None."""
    if not key.strip():
        return f"Item {number} has a field without a name"
    if key.strip().casefold() in _TAKEN_COLUMNS:
        return f"Item {number} has a field named '{key}', which is reserved; rename it"
    if len(key) > MAX_COLUMN_CHARS:
        return f"Item {number} has a field name longer than {MAX_COLUMN_CHARS} characters"
    if len(cell) > MAX_CELL_CHARS:
        return (
            f"Item {number}'s '{key}' is {len(cell)} characters long; "
            f"at most {MAX_CELL_CHARS} are allowed"
        )
    return None


def _declared_fields(spec: FlowSpec, path: str) -> list[str]:
    """The item fields an earlier stage's list result declares, in their
    order (the stored items do not keep it); none for start data."""
    parts = path.split(".")
    if len(parts) != 4 or parts[0] != "stages":
        return []
    source = next((s for s in spec.stages if s.id == parts[1]), None)
    if source is None or source.agent is None:
        return []
    for field in source.agent.result_fields:
        if str(field.get("name") or "").strip() == parts[3]:
            raw = field.get("item_fields") or []
            return [str(f.get("name") or "").strip() for f in raw if isinstance(f, Mapping)]
    return []


def _rows(
    stage: Stage,
    run: m.FlowRun,
    items: list[Any],
    declared: list[str],
    overlay: Mapping[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, str]]] | str:
    """The batch's columns and one row per item: `task`, the item's rendered
    instruction, then the item itself (its fields -- `declared` ones first,
    in their order -- or the text) for the export. Or why an item's
    instruction cannot run."""
    assert stage.for_each is not None
    columns = [TASK_COLUMN]
    rows: list[dict[str, str]] = []
    context = dict(run.context or {})
    if from_outside(stage.for_each.items, context):
        # Items a trigger brought in are as much data from outside as its
        # event: each `{{item...}}` is fenced too (`render`).
        mapped = context.get(EVENT_FIELDS_KEY)
        context[EVENT_FIELDS_KEY] = [*(mapped if isinstance(mapped, list) else []), ITEM]
    for number, item in enumerate(items, start=1):
        task = render(stage.for_each.instruction, {**context, ITEM: item}, overlay)
        if len(task) > MAX_INSTRUCTION_CHARS:
            return (
                f"The instruction for item {number} is {len(task)} characters long; "
                f"at most {MAX_INSTRUCTION_CHARS} are allowed"
            )
        if isinstance(item, str):
            fields = {TEXT_ITEM_COLUMN: item}
        else:
            fields = {k: _cell(v) for k, v in item.items()}
        for key, cell in fields.items():
            refusal = _column_refusal(number, key, cell)
            if refusal is not None:
                return refusal
            if key not in columns:
                columns.append(key)
                if len(columns) - 1 > MAX_ITEM_COLUMNS:
                    return f"The items have more than {MAX_ITEM_COLUMNS} different fields"
        rows.append({TASK_COLUMN: task, **fields})
    rank = {name: i for i, name in enumerate(declared)}
    columns[1:] = sorted(columns[1:], key=lambda c: rank.get(c, len(rank)))
    return columns, rows


# ------------------------------------------------------------------ firing


async def fire_for_each_stage(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage
) -> None:
    """The `for_each` firer. Runs under the flow run's lock and never
    commits: the stage stays `running` (settle marked it) and its batch is
    created and started once the caller's transaction commits. If that
    transaction rolls back, nothing was fired and the start finds no running
    stage."""
    if stage.for_each is None:
        raise FlowError(f"stage {stage.id!r} has no for_each")
    set_stage(run, stage.id, fired_at=dt.datetime.now(dt.UTC).isoformat())
    tenant_id, flow_run_id, stage_id = run.tenant_id, run.id, stage.id

    def _start_stage() -> None:
        try:
            schedule_start(tenant_id=tenant_id, flow_run_id=flow_run_id, stage_id=stage_id)
        except RuntimeError:
            # No running event loop (a synchronous commit): the sweep starts it.
            logger.warning("flow run %s: could not schedule stage %s", flow_run_id, stage_id)

    call_after_commit(db, _start_stage)


async def start_for_each_stage(
    db: AsyncSession, *, tenant_id: uuid.UUID, flow_run_id: uuid.UUID, stage_id: str
) -> None:
    """Create and start the batch of a for-each stage that is `running`
    without one. Holds the flow run's lock until the batch and the stage
    naming it are committed together (starting it commits), so a stage gets
    one batch at most; a stage no longer running, or one that has its batch,
    is left alone. Any refusal fails the stage, and so does anything
    unexpected (logged by type only): a start that raised would raise again
    on every sweep. COMMITS and re-binds the tenant."""
    # The round being started: a start that raises fails this round only.
    seen = await db.get(m.FlowRun, flow_run_id, populate_existing=True)
    round_no = round_of(stage_state(seen, stage_id)) if seen is not None else 1
    try:
        await _start(db, tenant_id=tenant_id, flow_run_id=flow_run_id, stage_id=stage_id)
    except Exception as exc:
        logger.warning(
            "flow run %s: for-each stage %s could not start: %s",
            flow_run_id,
            stage_id,
            type(exc).__name__,
        )
        await db.rollback()
        await _rebind(db, tenant_id)
        run = await db.get(m.FlowRun, flow_run_id, populate_existing=True)
        if run is not None and stage_state(run, stage_id).get("batch_id"):
            # It raised after its batch was committed: the batch runs on and
            # its end settles the stage.
            return
        await _fail(db, tenant_id, flow_run_id, stage_id, COULD_NOT_START, round_no=round_no)


async def _start(
    db: AsyncSession, *, tenant_id: uuid.UUID, flow_run_id: uuid.UUID, stage_id: str
) -> None:
    from oc8.batches import driver
    from oc8.batches.service import create_batch

    run = await db.get(m.FlowRun, flow_run_id, with_for_update=True, populate_existing=True)
    if run is None or run.status != "running":
        return
    state = stage_state(run, stage_id)
    if state.get("status") != "running" or state.get("batch_id"):
        return
    round_no = round_of(state)
    version = await db.get(m.FlowVersion, run.flow_version_id)
    if version is None:
        await _fail(db, tenant_id, flow_run_id, stage_id, VERSION_GONE, round_no=round_no)
        return
    try:
        spec = parse_flow_spec(version.spec)
    except FlowSpecError as exc:
        await _fail(
            db,
            tenant_id,
            flow_run_id,
            stage_id,
            f"The flow's spec is invalid: {exc}",
            round_no=round_no,
        )
        return
    stage = next((s for s in spec.stages if s.id == stage_id), None)
    if stage is None or stage.for_each is None:
        await _fail(db, tenant_id, flow_run_id, stage_id, STAGE_GONE, round_no=round_no)
        return
    body = stage.for_each
    agent = await db.get(m.Agent, body.agent_id, populate_existing=True)
    refusal = await _agent_refusal(db, agent, body.agent_id)
    if refusal is None:
        assert agent is not None
        refusal = await trigger_refusal(db, run, agent)
    if refusal is None and run.started_by is None:
        refusal = NO_STARTER
    if refusal is None:
        assert run.started_by is not None
        token_role = run.context.get(STARTER_TOKEN_ROLE_KEY)
        reasons = await check_start_reach(
            db,
            member_id=run.started_by,
            agent_ids=[body.agent_id],
            token_role=token_role if isinstance(token_role, str) else None,
        )
        refusal = reasons[0] if reasons else None
    if refusal is not None:
        await _fail(db, tenant_id, flow_run_id, stage_id, refusal, round_no=round_no)
        return
    assert agent is not None and run.started_by is not None
    items = resolve_items(run, body.items)
    if isinstance(items, str):
        await _fail(db, tenant_id, flow_run_id, stage_id, items, round_no=round_no)
        return
    built = _rows(
        stage,
        run,
        items,
        _declared_fields(spec, body.items),
        repeat_overlay(run.context, spec, stage.id),
    )
    if isinstance(built, str):
        await _fail(db, tenant_id, flow_run_id, stage_id, built, round_no=round_no)
        return
    columns, rows = built
    try:
        # Against the item columns too: they share the export's header.
        result_columns = parse_result_columns(body.result_fields, source_columns=columns)
    except ResultColumnsInvalid as exc:
        await _fail(db, tenant_id, flow_run_id, stage_id, str(exc), round_no=round_no)
        return
    try:
        batch = await create_batch(
            db,
            agent=agent,
            created_by=run.started_by,
            name=f"Flow '{await _flow_name(db, version, spec)}', stage {stage.id}",
            instruction="{{" + TASK_COLUMN + "}}",
            columns=columns,
            rows=rows,
            result_columns=result_columns,
            token_cap=token_cap(body.max_tokens_per_item, len(rows)),
            flow_run_id=flow_run_id,
            flow_stage_id=stage_id,
        )
        set_stage(
            run,
            stage_id,
            batch_id=str(batch.id),
            **{
                ITEMS_COUNT_KEY: len(rows),
                ITEM_KIND_KEY: "text" if isinstance(items[0], str) else "object",
            },
        )
        await db.flush()
        # Commits: the batch, the stage naming it, and its first row.
        await driver.start(db, batch=batch, agent=agent)
    except (
        driver.BatchUnavailable,
        driver.BatchIncomplete,
        driver.BatchStateError,
        driver.VersionChanged,
    ) as exc:
        await db.rollback()
        await _rebind(db, tenant_id)
        await _fail(db, tenant_id, flow_run_id, stage_id, _start_refusal(exc), round_no=round_no)
        return
    await _rebind(db, tenant_id)


def token_cap(tokens_per_item: int, items: int) -> int:
    """A for-each stage's batch token cap: its tokens per item times its
    items, at most the ceiling of any batch. Checked between items, as for
    every batch: the item running when the cap is reached may overshoot."""
    from oc8.schemas.requests import MAX_BATCH_TOKEN_CAP

    return min(tokens_per_item * items, MAX_BATCH_TOKEN_CAP)


def _start_refusal(exc: Exception) -> str:
    from oc8.batches import driver

    if isinstance(exc, driver.BatchUnavailable):
        if exc.reason == "unpublished":
            return "The agent has no published version"
        if exc.reason == "paused":
            return "The agent is paused"
        return "The agent does not run on a built-in runtime"
    if isinstance(exc, driver.BatchIncomplete):
        return "The batch could not start: " + "; ".join(exc.errors)
    return f"The batch could not start: {exc}"


# ---------------------------------------------------------------- settling


async def item_limits(db: AsyncSession, batch: m.AgentBatch) -> tuple[int, int | None]:
    """A flow batch's `(retries, timeout_minutes)` per item, from its
    stage's spec; `(0, None)` when that cannot be read."""
    if batch.flow_run_id is None or batch.flow_stage_id is None:
        return 0, None
    run = await db.get(m.FlowRun, batch.flow_run_id)
    spec = await _spec_of(db, run.flow_version_id) if run is not None else None
    stage = (
        next((s for s in spec.stages if s.id == batch.flow_stage_id), None)
        if spec is not None
        else None
    )
    if stage is None or stage.for_each is None:
        return 0, None
    return stage.for_each.retries, stage.for_each.timeout_minutes


def _short(value: Any) -> tuple[Any, bool]:
    """`value` with every text cut to `TABLE_TEXT_CHARS`; whether it cut."""
    if isinstance(value, str):
        if len(value) > TABLE_TEXT_CHARS:
            return value[:TABLE_TEXT_CHARS], True
        return value, False
    if isinstance(value, Mapping):
        cut = False
        out: dict[str, Any] = {}
        for key, field in value.items():
            out[str(key)], was_cut = _short(field)
            cut = cut or was_cut
        return out, cut
    if isinstance(value, list):
        shortened = [_short(v) for v in value]
        return [v for v, _ in shortened], any(c for _, c in shortened)
    return value, False


def _item_of(
    row: m.AgentBatchRow, columns: list[str], kind: str | None, typed: list[Any] | None
) -> Any:
    """The row's item as its source typed it (`typed`, the stage's items in
    row order), or -- the source no longer reads -- as the row's texts."""
    if typed is not None and 0 <= row.row_index < len(typed):
        return typed[row.row_index]
    data = row.input or {}
    if kind == "text":
        return data.get(TEXT_ITEM_COLUMN, "")
    return {c: data[c] for c in columns if c != TASK_COLUMN and c in data}


async def typed_items(db: AsyncSession, run: m.FlowRun, batch: m.AgentBatch) -> list[Any] | None:
    """The items of `batch`'s stage as their source typed them -- a number
    stays a number -- read again from the run's context (the source stage's
    result or the start data, neither of which changes once the stage ran);
    None when they no longer read as the batch's items. The batch's rows
    hold them as texts, for the Batch tab and the export."""
    if batch.flow_stage_id is None:
        return None
    spec = await _spec_of(db, run.flow_version_id)
    stage = (
        next((s for s in spec.stages if s.id == batch.flow_stage_id), None)
        if spec is not None
        else None
    )
    if stage is None or stage.for_each is None:
        return None
    items = resolve_items(run, stage.for_each.items)
    if isinstance(items, str) or len(items) != batch.row_count:
        return None
    return items


async def result_table(
    db: AsyncSession,
    batch: m.AgentBatch,
    item_kind: str | None = None,
    items: list[Any] | None = None,
) -> dict[str, Any]:
    """What a for-each stage hands later stages: `{done, failed, total,
    batch_id, rows, truncated}`. `rows` keeps the first `TABLE_ROWS` rows
    (`{item, result, status, error}`) with each text cut to
    `TABLE_TEXT_CHARS`; `truncated` says something was left out. Each item
    is as `items` (`typed_items`) has it, else as its row's texts. The batch
    keeps every row (its export has them all)."""
    from oc8.batches.driver import _counts

    counts = await _counts(db, batch.id, rehearsal=False)
    total = sum(counts.values())
    first = (
        (
            await db.execute(
                select(m.AgentBatchRow)
                .where(m.AgentBatchRow.batch_id == batch.id, m.AgentBatchRow.rehearsal.is_(False))
                .order_by(m.AgentBatchRow.row_index)
                .limit(TABLE_ROWS)
            )
        )
        .scalars()
        .all()
    )
    truncated = total > TABLE_ROWS
    rows: list[dict[str, Any]] = []
    columns = list(batch.columns)
    for row in first:
        entry, cut = _short(
            {
                "item": _item_of(row, columns, item_kind, items),
                "result": row.result,
                "status": row.status,
                "error": row.error,
            }
        )
        truncated = truncated or cut
        rows.append(entry)
    return {
        "done": counts.get("done", 0),
        "failed": counts.get("failed", 0),
        "total": total,
        "batch_id": str(batch.id),
        "rows": rows,
        "truncated": truncated,
    }


def _outcome(batch: m.AgentBatch, table: Mapping[str, Any]) -> tuple[str, str | None]:
    if batch.status == "completed" and table["done"] == table["total"]:
        return "completed", None
    if batch.status == "failed":
        return "failed", batch.error or "The batch failed"
    if batch.status == "cancelled":
        return "failed", BATCH_CANCELLED
    return "failed", f"{table['total'] - table['done']} of {table['total']} items failed"


async def record_batch_end(db: AsyncSession, batch_id: uuid.UUID) -> None:
    """Settle the for-each stage whose batch `batch_id` has ended: completed
    when every item is done, failed otherwise -- with the table either way,
    so a `failed` listener can read what was done. A batch not ended, not a
    flow's, or no longer its stage's, and a stage already settled, are left
    alone. Flushes only."""
    batch = await db.get(m.AgentBatch, batch_id, populate_existing=True)
    if batch is None or batch.flow_run_id is None or batch.flow_stage_id is None:
        return
    if batch.status not in _ENDED:
        return
    run = await db.get(m.FlowRun, batch.flow_run_id, with_for_update=True, populate_existing=True)
    if run is None or run.status != "running":
        return
    state = stage_state(run, batch.flow_stage_id)
    if state.get("status") != "running" or state.get("batch_id") != str(batch.id):
        return
    kind = state.get(ITEM_KIND_KEY)
    table = await result_table(
        db, batch, kind if isinstance(kind, str) else None, await typed_items(db, run, batch)
    )
    outcome, error = _outcome(batch, table)
    # Only an item run somebody wrote into can answer to anybody new.
    items = runs_of_rows(m.AgentBatchRow.batch_id == batch.id)
    written = await db.execute(
        select(m.AgentRun)
        .join(items, items.c.run_id == m.AgentRun.id)
        .join(m.AgentBatchRow, m.AgentBatchRow.id == items.c.row_id)
        .where(m.AgentRun.context.has_key(TEXT_AUTHORS_KEY))
        .order_by(m.AgentBatchRow.row_index)
    )
    await narrow_flow(db, run, written.scalars().all())
    await record_outcome(
        db,
        flow_run_id=run.id,
        stage_id=batch.flow_stage_id,
        outcome=outcome,
        result=table,
        error=error,
        reason=error,
        reason_source="error",
    )


async def keep_stopped_tables(db: AsyncSession, run: m.FlowRun) -> None:
    """The run stopped (cancelled, or ended with stages open) and its
    batches were stopped with it: each for-each stage that had a batch and
    no result keeps the table its batch got to -- counts and rows -- so the
    run still shows how far it got. Its batch's end settles nothing now: the
    run no longer runs. Flushes only (the caller holds the run's lock)."""
    stages = (run.context or {}).get("stages") or {}
    for stage_id, state in list(stages.items()):
        if not isinstance(state, dict) or state.get("kind") != "for_each":
            continue
        raw = state.get("batch_id")
        if raw is None or state.get("result") is not None:
            continue
        batch = await db.get(m.AgentBatch, uuid.UUID(str(raw)), populate_existing=True)
        if batch is None:
            continue
        kind = state.get(ITEM_KIND_KEY)
        table = await result_table(
            db, batch, kind if isinstance(kind, str) else None, await typed_items(db, run, batch)
        )
        set_stage(run, stage_id, result=table)


# ------------------------------------------------------------- background


async def _start_in_own_session(
    tenant_id: uuid.UUID, flow_run_id: uuid.UUID, stage_id: str
) -> None:
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            await start_for_each_stage(
                db, tenant_id=tenant_id, flow_run_id=flow_run_id, stage_id=stage_id
            )
    except Exception:
        # Housekeeping starts it on a later pass.
        logger.warning(
            "flow run %s: starting for-each stage %s failed", flow_run_id, stage_id, exc_info=True
        )


async def _batch_end_in_own_session(tenant_id: uuid.UUID, batch_id: uuid.UUID) -> None:
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            await record_batch_end(db, batch_id)
    except Exception:
        # Housekeeping settles it on its next pass.
        logger.warning("flow: settling batch %s's stage failed", batch_id, exc_info=True)


def schedule_start(*, tenant_id: uuid.UUID, flow_run_id: uuid.UUID, stage_id: str) -> None:
    """Create and start a fired for-each stage's batch in the background, in
    a session of its own: starting commits, and the flow engine's
    transaction must not. Awaited by `flow_agent_stage.wait_idle`."""
    _spawn(_start_in_own_session(tenant_id, flow_run_id, stage_id))


def schedule_batch_end(*, tenant_id: uuid.UUID, batch_id: uuid.UUID) -> None:
    """Settle the stage of a flow batch that ended, in the background, in a
    session of its own: the batch driver's transaction must not wait on the
    flow. Awaited by `flow_agent_stage.wait_idle`."""
    _spawn(_batch_end_in_own_session(tenant_id, batch_id))


# ------------------------------------------------------------ housekeeping


async def sweep_flow_for_each_stages(db: AsyncSession) -> None:
    """Catch up on for-each stages of this tenant's running flows: start a
    stage whose start was lost (running, no batch, fired over `START_GRACE`
    ago), settle a stage whose batch ended with nobody settling it, and fail
    one whose batch is gone. Commits after each stage; one stage's failure
    does not stop the others."""
    rows = (
        await db.execute(
            select(m.FlowRun.id, m.FlowRun.tenant_id, m.FlowRun.context).where(
                m.FlowRun.status == "running"
            )
        )
    ).all()
    now = dt.datetime.now(dt.UTC)
    for flow_run_id, tenant_id, context in rows:
        stages = (context or {}).get("stages") or {}
        for stage_id, state in stages.items():
            if not isinstance(state, dict) or state.get("kind") != "for_each":
                continue
            if state.get("status") != "running":
                continue
            try:
                raw = state.get("batch_id")
                if raw is None:
                    if _start_due(state.get("fired_at"), now):
                        await start_for_each_stage(
                            db, tenant_id=tenant_id, flow_run_id=flow_run_id, stage_id=stage_id
                        )
                        # A start that changed nothing still holds the lock.
                        await db.rollback()
                        await _rebind(db, tenant_id)
                    continue
                batch = await db.get(m.AgentBatch, uuid.UUID(str(raw)), populate_existing=True)
                if batch is None:
                    await _fail(
                        db,
                        tenant_id,
                        flow_run_id,
                        stage_id,
                        BATCH_GONE,
                        round_no=round_of(state),
                        expect={"batch_id": str(raw)},
                    )
                    continue
                if batch.status not in _ENDED:
                    continue
                await record_batch_end(db, batch.id)
                await db.commit()
                await _rebind(db, tenant_id)
            except Exception:
                logger.exception(
                    "flow run %s: sweeping for-each stage %s failed", flow_run_id, stage_id
                )
                await db.rollback()
                await _rebind(db, tenant_id)


async def sweep_all_flow_for_each_stages() -> None:
    """`sweep_flow_for_each_stages` in every tenant that may run; one
    tenant's failure does not stop the others. One tick of the run worker's
    housekeeping."""
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_runnable_tenant_ids

    for tenant_id in await list_runnable_tenant_ids():
        try:
            async with tenant_session(tenant_id) as db:
                await sweep_flow_for_each_stages(db)
        except Exception:
            logger.warning(
                "flow: for-each stage sweep failed for tenant %s", tenant_id, exc_info=True
            )


__all__ = [
    "MAX_ITEMS",
    "TABLE_ROWS",
    "TABLE_TEXT_CHARS",
    "fire_for_each_stage",
    "item_limits",
    "keep_stopped_tables",
    "record_batch_end",
    "resolve_items",
    "result_table",
    "schedule_batch_end",
    "schedule_start",
    "start_for_each_stage",
    "sweep_all_flow_for_each_stages",
    "sweep_flow_for_each_stages",
    "token_cap",
    "typed_items",
]
