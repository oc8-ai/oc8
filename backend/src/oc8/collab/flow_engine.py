"""Thin flow engine: start a run, fire its stages, settle them by outcome.
It creates handoffs (and, through registered firers, agent runs and approval
cards) and tracks state — all work happens in the target departments through
their own agents/permissions (invariant I3, §14a.4)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.collab.contracts import apply_payload_map
from oc8.collab.flow_context import read_path, set_stage, stage_state
from oc8.collab.flow_spec import OUTCOMES, FlowSpec, Stage, parse_flow_spec
from oc8.collab.handoff import create_handoff, reject_handoff

if TYPE_CHECKING:
    from oc8.auth.principal import Principal

# Flow-created handoffs are attributed to a stable non-agent actor.
FLOW_ACTOR = uuid.UUID("00000000-0000-7000-8000-0000000f0000")

_OPS = {
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}


class FlowError(ValueError):
    """A flow engine operation failed."""


def condition_ok(condition: str | None, context: dict[str, Any]) -> bool:
    if not condition:
        return True
    parts = condition.split(maxsplit=2)
    if len(parts) != 3 or parts[1] not in _OPS:
        raise FlowError(f"unsupported condition: {condition!r}")
    left = read_path(context, parts[0])
    raw = parts[2]
    try:
        right: Any = float(raw)
        left = float(left) if left is not None else None
    except ValueError:
        right = raw.strip("'\"")
    if left is None:
        return False
    return bool(_OPS[parts[1]](left, right))


#: Stage statuses that mean the stage has fired and has not ended yet.
OPEN: frozenset[str] = frozenset({"running", "waiting"})
#: Stage statuses that are final; each is also the outcome the stage emits.
SETTLED: frozenset[str] = frozenset().union(*OUTCOMES.values()) | {"failed"}

Firer = Callable[[AsyncSession, m.FlowRun, FlowSpec, Stage], Awaitable[None]]


async def fire_handoff_stage(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage
) -> None:
    if stage.handoff is None:
        raise FlowError(f"stage {stage.id!r} has no handoff")
    ht = (
        await db.execute(select(m.HandoffType).where(m.HandoffType.name == stage.handoff.type))
    ).scalar_one_or_none()
    if ht is None:
        raise FlowError(f"unknown handoff type: {stage.handoff.type}")
    mapped = apply_payload_map(stage.handoff.payload_map, run.context)
    handoff = await create_handoff(
        db,
        tenant_id=run.tenant_id,
        handoff_type=ht,
        source_department_id=spec.trigger.from_department_id,
        target_department_id=stage.handoff.to_department_id,
        payload=mapped,
        created_by=FLOW_ACTOR,
        gate=stage.handoff.gate,
        flow_run_id=run.id,
    )
    # Remember which stage a handoff belongs to so its completion advances the
    # flow. Kept under a reserved key so it never collides with mapped payload.
    mapping = dict(run.context.get("__handoff_stage", {}))
    mapping[str(handoff.id)] = stage.id
    run.context = {**run.context, "__handoff_stage": mapping}
    set_stage(run, stage.id, handoff_id=str(handoff.id))


async def _fire_agent_stage(db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage) -> None:
    # Imported here: flow_agent_stage records outcomes through this module.
    from oc8.collab.flow_agent_stage import fire_agent_stage

    await fire_agent_stage(db, run, spec, stage)


async def _fire_approval_stage(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage
) -> None:
    # Imported here: flow_approval_stage records outcomes through this module.
    from oc8.collab.flow_approval_stage import fire_approval_stage

    await fire_approval_stage(db, run, spec, stage)


#: How each stage kind is fired.
FIRERS: dict[str, Firer] = {
    "handoff": fire_handoff_stage,
    "agent": _fire_agent_stage,
    "approval": _fire_approval_stage,
}


def stages_by_outcome(run: m.FlowRun) -> set[str]:
    """Every `<stage>.<outcome>` the run has emitted so far."""
    stages = (run.context or {}).get("stages") or {}
    return {
        f"{stage_id}.{state.get('status')}"
        for stage_id, state in stages.items()
        if isinstance(state, dict) and state.get("status") in SETTLED
    }


def _status(run: m.FlowRun, stage_id: str) -> str | None:
    return stage_state(run, stage_id).get("status")


def _handled(spec: FlowSpec, emitted: str) -> bool:
    """Whether some stage listens to `<stage>.<outcome>`."""
    return any(emitted in stage.triggers() for stage in spec.stages)


def _reachable(run: m.FlowRun, stage: Stage, emitted: set[str]) -> tuple[bool, bool]:
    """(satisfied, impossible) for a stage's triggers given what was emitted."""
    triggers = stage.triggers()
    if not triggers:
        return True, False
    hit = [t in emitted for t in triggers]
    # A trigger is dead once its source settled with another outcome: a
    # stage settles once, so that outcome can never be emitted any more.
    dead = [t not in emitted and _status(run, t.rpartition(".")[0]) in SETTLED for t in triggers]
    if stage.joins_all():
        return all(hit), any(dead)
    return any(hit), all(dead)


async def end_run(db: AsyncSession, run: m.FlowRun, status: str) -> None:
    run.status = status
    run.current_stages = []
    await db.flush()
    from oc8.realtime.bus import get_event_bus

    await get_event_bus().publish_event(
        run.tenant_id,
        "flow_run.status",
        {"flow_run_id": str(run.id), "status": run.status},
        source=f"oc8/flow_run/{run.id}",
    )


async def _stop_open_stages(db: AsyncSession, run: m.FlowRun, spec: FlowSpec) -> None:
    """Stop every stage still running or waiting because the run failed.

    For now this only marks them `skipped`; cancelling their agent runs,
    handoffs and approval cards hooks in here.
    """
    for stage in spec.stages:
        if _status(run, stage.id) in OPEN:
            set_stage(run, stage.id, status="skipped", error="flow failed")


def _end_status(run: m.FlowRun, spec: FlowSpec) -> str:
    unhandled = {e.rpartition(".")[2] for e in stages_by_outcome(run) if not _handled(spec, e)}
    if "failed" in unhandled:
        return "failed"
    if "rejected" in unhandled:
        return "rejected"
    return "completed"


async def settle(db: AsyncSession, run: m.FlowRun, spec: FlowSpec) -> list[Stage]:
    """Advance the run's stages to a fixed point and return the ones to fire.

    A stage whose trigger is satisfied fires (marked `running` or `waiting`)
    when its condition holds and is `skipped` otherwise; a stage whose trigger
    can no longer be satisfied is `skipped` as well. Skips emit
    `<id>.skipped`, so the loop repeats until nothing changes. When no stage
    is open and none fires, the run ends. The caller holds the run's lock.
    """
    to_fire: list[Stage] = []
    changed = True
    while changed:
        changed = False
        for stage in spec.stages:
            if _status(run, stage.id) is not None:
                continue  # each stage fires or is skipped at most once per run
            # Read fresh: a skip earlier in this pass may already satisfy it.
            satisfied, impossible = _reachable(run, stage, stages_by_outcome(run))
            if satisfied and condition_ok(stage.condition, run.context):
                status = "running" if stage.kind == "agent" else "waiting"
                set_stage(run, stage.id, kind=stage.kind, status=status)
                to_fire.append(stage)
                changed = True
            elif satisfied or impossible:
                set_stage(run, stage.id, kind=stage.kind, status="skipped")
                changed = True
    run.current_stages = [s.id for s in spec.stages if _status(run, s.id) in OPEN]
    if not run.current_stages:
        await end_run(db, run, _end_status(run, spec))
    else:
        await db.flush()
    return to_fire


async def fire_stages(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stages: list[Stage]
) -> None:
    """Fire stages `settle` returned, through the firer of each one's kind.

    A stage that cannot fire (no firer for its kind, or the firer raises
    `FlowError`) settles as `failed` with the reason, so the transition that
    triggered it (a handoff completed, an approval decided) still stands.

    Firers run inside the caller's transaction and must not commit: the
    caller holds the flow run's lock and commits. A firer that needs a
    committing call, such as `enqueue_run`, defers it to after commit.
    """
    for stage in stages:
        if run.status != "running":
            return  # an earlier stage's failure ended the run
        firer = FIRERS.get(stage.kind)
        error = "stage kind not available"
        if firer is not None:
            try:
                await firer(db, run, spec, stage)
                continue
            except FlowError as exc:
                error = str(exc)
        await _apply_outcome(db, run, spec, stage, "failed", error=error)


async def _advance(db: AsyncSession, run: m.FlowRun, spec: FlowSpec) -> None:
    await fire_stages(db, run, spec, await settle(db, run, spec))


async def _apply_outcome(
    db: AsyncSession,
    run: m.FlowRun,
    spec: FlowSpec,
    stage: Stage,
    outcome: str,
    *,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    fields: dict[str, Any] = {"kind": stage.kind, "status": outcome}
    if result is not None:
        fields["result"] = result
    if error is not None:
        fields["error"] = error
    set_stage(run, stage.id, **fields)
    if outcome == "failed" and not _handled(spec, f"{stage.id}.failed"):
        await _stop_open_stages(db, run, spec)
        await end_run(db, run, "failed")
        return
    await _advance(db, run, spec)


async def _adopt_legacy_run(db: AsyncSession, run: m.FlowRun, recording: str) -> None:
    """Give a run started before stage states existed its stage states.

    The old engine only fired handoff stages and kept no per-stage record, so
    the run's handoffs say which stages fired and how they ended. Stages
    without a handoff stay pending; settling decides them (a false condition
    still skips them), and fired ones never fire twice. The stage being
    recorded stays open so its outcome is applied, not mistaken for one the
    old engine already acted on.
    """
    handoffs = (
        (await db.execute(select(m.Handoff).where(m.Handoff.flow_run_id == run.id))).scalars().all()
    )
    mapping = run.context.get("__handoff_stage", {})
    run.context = {**run.context, "stages": {}}
    for handoff in handoffs:
        stage_id = mapping.get(str(handoff.id))
        if stage_id is None:
            continue
        settled = handoff.status in ("completed", "rejected") and stage_id != recording
        status = handoff.status if settled else "waiting"
        set_stage(run, stage_id, kind="handoff", status=status, handoff_id=str(handoff.id))


async def record_outcome(
    db: AsyncSession,
    *,
    flow_run_id: uuid.UUID,
    stage_id: str,
    outcome: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    """Record how a stage ended and settle the run.

    Locks the flow run so two stages ending at the same moment settle one
    after the other: a join sees both outcomes exactly once. A stage that
    already settled, an unknown stage and a run that is no longer running
    are ignored. The caller commits.
    """
    if outcome == "skipped":
        raise FlowError("only the flow engine skips a stage")
    run = await db.get(m.FlowRun, flow_run_id, with_for_update=True, populate_existing=True)
    if run is None or run.status != "running":
        return
    version = await db.get(m.FlowVersion, run.flow_version_id)
    if version is None:
        return
    spec = parse_flow_spec(version.spec)
    stage = next((s for s in spec.stages if s.id == stage_id), None)
    if stage is None:
        return
    if outcome not in OUTCOMES[stage.kind] and outcome != "failed":
        raise FlowError(f"'{outcome}' is not an outcome of a {stage.kind} stage")
    if "stages" not in run.context:
        await _adopt_legacy_run(db, run, recording=stage_id)
    if _status(run, stage_id) in SETTLED:
        return
    await _apply_outcome(db, run, spec, stage, outcome, result=result, error=error)


async def start_flow_run(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    flow_version: m.FlowVersion,
    spec: FlowSpec,
    context: dict[str, Any],
    started_by: uuid.UUID | None = None,
) -> m.FlowRun:
    run = m.FlowRun(
        tenant_id=tenant_id,
        flow_version_id=flow_version.id,
        status="running",
        # `stages` is reserved for stage states; start data cannot claim it.
        context={**context, "stages": {}},
        trigger_event=spec.trigger.event,
        current_stages=[],
        started_by=started_by,
    )
    db.add(run)
    await db.flush()
    await _advance(db, run, spec)
    return run


async def advance_flow_run(
    db: AsyncSession, *, run: m.FlowRun, spec: FlowSpec, completed_stage_id: str
) -> m.FlowRun:
    """Record that a stage completed on a run the caller already holds."""
    stage = next((s for s in spec.stages if s.id == completed_stage_id), None)
    if stage is not None and run.status == "running" and _status(run, stage.id) not in SETTLED:
        await _apply_outcome(db, run, spec, stage, "completed")
    return run


async def _on_handoff_outcome(db: AsyncSession, handoff: m.Handoff, outcome: str) -> None:
    if handoff.flow_run_id is None:
        return
    run = await db.get(m.FlowRun, handoff.flow_run_id)
    if run is None:
        return
    stage_id = run.context.get("__handoff_stage", {}).get(str(handoff.id))
    if stage_id is None:
        return
    await record_outcome(db, flow_run_id=run.id, stage_id=stage_id, outcome=outcome)


async def on_handoff_completed(db: AsyncSession, handoff: m.Handoff) -> None:
    """If a completed handoff belongs to a flow run, settle its stage."""
    await _on_handoff_outcome(db, handoff, "completed")


async def on_handoff_rejected(db: AsyncSession, handoff: m.Handoff) -> None:
    """If a rejected handoff belongs to a flow run, settle its stage as
    `rejected`. Called by the reject route only: a cancel's own rejections
    must not drive the flow."""
    await _on_handoff_outcome(db, handoff, "rejected")


#: The flow run statuses a cancel may still stop.
CANCELLABLE: frozenset[str] = frozenset({"running", "suspended"})


async def cancel_flow_run(
    db: AsyncSession, run: m.FlowRun, *, principal: Principal | None = None
) -> m.FlowRun:
    """Stop a flow run and the steps it still has open.

    Every handoff of the run that has not finished is rejected (the same
    transition a person's reject makes, so its status events fire), and an
    agent run working an accepted handoff's task is cancelled through the
    operator cancel the run screen uses. Completed steps keep their history.
    A run that already ended raises `FlowError`; the caller commits.
    """
    from oc8.runtime.cancellation import record_operator_cancel
    from oc8.runtime.states import TERMINAL

    if run.status not in CANCELLABLE:
        raise FlowError(f"flow run is already {run.status}")
    handoffs = (
        (await db.execute(select(m.Handoff).where(m.Handoff.flow_run_id == run.id))).scalars().all()
    )
    terminal_runs = [s.value for s in TERMINAL]
    for handoff in handoffs:
        if handoff.status not in ("pending", "accepted", "in_progress"):
            continue
        if handoff.target_task_id is not None:
            agent_runs = (
                (
                    await db.execute(
                        select(m.AgentRun).where(
                            m.AgentRun.task_id == handoff.target_task_id,
                            m.AgentRun.state.not_in(terminal_runs),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for agent_run in agent_runs:
                await record_operator_cancel(
                    db,
                    run=agent_run,
                    principal=principal,
                    actor_id=None,
                    resource_extra={"flow_run_id": str(run.id)},
                )
        await reject_handoff(db, handoff)
    run.status = "cancelled"
    run.current_stages = []
    await db.flush()
    from oc8.realtime.bus import get_event_bus

    await get_event_bus().publish_event(
        run.tenant_id,
        "flow_run.status",
        {"flow_run_id": str(run.id), "status": run.status},
        source=f"oc8/flow_run/{run.id}",
    )
    return run
