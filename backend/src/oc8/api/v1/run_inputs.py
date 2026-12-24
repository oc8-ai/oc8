"""Writing to and stopping a running run from the chat (spec §3.2).

A member-facing door beside the admin `/runs/{id}/message` and `/cancel`
(both `run:control`): the gate here is the run's own authority -- the member
who steers it, told by id (`person.Whose.steered_by`), or the agent's managers
for an autonomous run (`may_steer_run`). `/message` asks whose run it is too.
Stop asks less (`may_stop_run`): whoever's run it is may always stop it, also
where somebody else's words went into it and it takes none of theirs. "Not
yours" and "no such run" are the same 404.

An input queued for after the run (`delivery="next_turn"`, spec §5.5) may be
edited or withdrawn by its author while it still waits.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select

from oc8 import models as m
from oc8.api.deps import DbSession, require_departmental
from oc8.authz.authority import authority_for_principal
from oc8.authz.permissions import AGENT, COPILOT_USE, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.runtime.cancellation import stop_fields, stop_requests
from oc8.runtime.run_inputs import (
    CANCELLED_STEP,
    ConsumedInput,
    InputRefused,
    add_run_input,
    cancel_queued_input,
    edit_queued_input,
    may_steer_run,
    may_stop_run,
    publish_inputs_consumed,
    request_stop,
    run_accepts_inputs,
)
from oc8.runtime.states import TERMINAL, RunState
from oc8.schemas.dto import RunInputDTO, RunSteeringDTO
from oc8.schemas.requests import EditRunInputRequest, RunInputRequest, StopRunRequest

router = APIRouter()

_Actor = Annotated[
    HumanActor, Depends(require_departmental(perm(AGENT, VIEW), or_tenant_wide=COPILOT_USE))
]
_NOT_FOUND = "run not found"
_NO_INPUTS = "This run doesn't take messages — you can stop it."
_INPUT_NOT_FOUND = "message not found"


async def _steerable(
    request: Request,
    run_id: uuid.UUID,
    db: DbSession,
    actor: HumanActor,
    may: Callable[..., Awaitable[bool]] = may_steer_run,
) -> m.AgentRun:
    """The run, read fresh, if this caller may steer it (`may`) -- by the
    request's own authority and seat scope, never a cached one."""
    run = (
        await db.execute(
            select(m.AgentRun)
            .where(m.AgentRun.id == run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if run is None or run.tenant_id != actor.principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND)
    authority = await authority_for_principal(request, db, actor.principal)
    if not await may(db, run=run, member=actor.member, authority=authority, scope=actor.scope):
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND)
    return run


async def _accepts(db: DbSession, run: m.AgentRun) -> bool:
    return await run_accepts_inputs(db, run)


def _is_terminal(run: m.AgentRun) -> bool:
    return _is_terminal_state(run.state)


def _is_terminal_state(state: str) -> bool:
    return RunState(state) in TERMINAL


def input_dto(row: m.RunInput, author_name: str) -> RunInputDTO:
    return RunInputDTO(
        id=str(row.id),
        text=row.text,
        author_name=author_name,
        created_at=row.created_at.isoformat(),
        consumed_at=row.consumed_at.isoformat() if row.consumed_at else None,
        consumed_step=row.consumed_step,
        delivery="next_turn" if row.delivery == "next_turn" else "steer",
        web=bool(row.web),
    )


def _name(member: m.OrgMember | None) -> str:
    return (member.display_name or member.subject) if member is not None else "a colleague"


@router.get("/runs/{run_id}/steering", response_model=RunSteeringDTO)
async def get_steering(
    request: Request, run_id: uuid.UUID, db: DbSession, actor: _Actor
) -> RunSteeringDTO:
    """For whoever may stop the run. One who may not write to it as well -- her
    chat's run, but a colleague's words (R63) -- learns that alone: no inputs,
    which are the colleague's."""
    run = await _steerable(request, run_id, db, actor, may_stop_run)
    running = not _is_terminal(run)
    authority = await authority_for_principal(request, db, actor.principal)
    if not await may_steer_run(
        db, run=run, member=actor.member, authority=authority, scope=actor.scope
    ):
        return RunSteeringDTO(may_write=False, may_stop=running, accepts_inputs=False)
    rows = list(
        (
            await db.execute(
                select(m.RunInput).where(m.RunInput.run_id == run.id).order_by(m.RunInput.seq)
            )
        ).scalars()
    )
    names: dict[uuid.UUID, str] = {}
    for row in rows:
        if row.author_member_id not in names:
            names[row.author_member_id] = _name(await db.get(m.OrgMember, row.author_member_id))
    return RunSteeringDTO(
        may_write=running,
        may_stop=running,
        accepts_inputs=await _accepts(db, run),
        inputs=[input_dto(row, names[row.author_member_id]) for row in rows],
    )


@router.post(
    "/runs/{run_id}/inputs", response_model=RunInputDTO, status_code=status.HTTP_201_CREATED
)
async def post_input(
    request: Request, run_id: uuid.UUID, body: RunInputRequest, db: DbSession, actor: _Actor
) -> RunInputDTO:
    run = await _steerable(request, run_id, db, actor)
    # A queued input never reaches the runtime: any run takes one.
    if body.delivery == "steer" and not _is_terminal(run) and not await _accepts(db, run):
        raise HTTPException(status.HTTP_409_CONFLICT, _NO_INPUTS)
    try:
        row = await add_run_input(
            db,
            run=run,
            member=actor.member,
            text=body.text,
            delivery=body.delivery,
            web=body.web,
        )
    except InputRefused as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    await db.refresh(row)
    dto = input_dto(row, _name(actor.member))
    await db.commit()
    return dto


@router.patch("/runs/{run_id}/inputs/{input_id}", response_model=RunInputDTO)
async def edit_input(
    request: Request,
    run_id: uuid.UUID,
    input_id: uuid.UUID,
    body: EditRunInputRequest,
    db: DbSession,
    actor: _Actor,
) -> RunInputDTO:
    """Change a queued input while it waits: its author only."""
    run = await _steerable(request, run_id, db, actor)
    try:
        row = await edit_queued_input(
            db, run=run, member=actor.member, input_id=input_id, text=body.text, web=body.web
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _INPUT_NOT_FOUND) from exc
    except InputRefused as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    await db.refresh(row)
    dto = input_dto(row, _name(actor.member))
    changed = ConsumedInput(id=row.id, author_name="", text=row.text, step=0)
    await db.commit()
    # After commit: other open composers refetch the waiting list. The same
    # `run.input_consumed` event as a cancel -- the composer refetches the
    # run's steering on it -- with `step` 0: nothing was read.
    await publish_inputs_consumed(run.tenant_id, run_id=run.id, consumed=[changed])
    return dto


@router.delete("/runs/{run_id}/inputs/{input_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_input(
    request: Request, run_id: uuid.UUID, input_id: uuid.UUID, db: DbSession, actor: _Actor
) -> None:
    """Withdraw a queued input while it waits: its author only. It stays as
    a row, stamped `CANCELLED_STEP`, and never becomes a turn."""
    run = await _steerable(request, run_id, db, actor)
    try:
        row = await cancel_queued_input(db, run=run, member=actor.member, input_id=input_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _INPUT_NOT_FOUND) from exc
    except InputRefused as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    gone = ConsumedInput(id=row.id, author_name="", text=row.text, step=CANCELLED_STEP)
    await db.commit()
    # After commit: other open composers drop it.
    await publish_inputs_consumed(run.tenant_id, run_id=run.id, consumed=[gone])


@router.post("/runs/{run_id}/stop", status_code=status.HTTP_202_ACCEPTED)
async def stop_run(
    request: Request,
    run_id: uuid.UUID,
    db: DbSession,
    actor: _Actor,
    body: StopRunRequest | None = None,
) -> dict[str, str | bool | None]:
    """Cooperative, like the admin cancel: the run stops at its next step
    boundary, so the answer is the run's CURRENT state, not `interrupted`,
    and `stopping` says it is still on its way there (`Wird gestoppt …`).
    A run waiting for input is woken and ends on its next start.

    `force` (`Stopp erzwingen`, the same permission as the stop): the call in
    flight is aborted by whichever executor owns the run; a run nothing owns
    any more ends here, at once (`stopping` false)."""
    run = await _steerable(request, run_id, db, actor, may_stop_run)
    if _is_terminal(run):
        raise HTTPException(status.HTTP_409_CONFLICT, "run has already finished")
    await request_stop(
        db,
        run=run,
        actor_member_id=actor.member.id,
        principal=actor.principal,
        force=body is not None and body.force,
    )
    # Read back under this transaction's tenant binding: a parked run was
    # re-queued, an ownerless forced one ended.
    await db.refresh(run)
    state = run.state
    stopping = not _is_terminal_state(state)
    # When the stop was first asked: the force offer counts from then.
    stop = (await stop_requests(db, [run.id])).get(run.id) if stopping else None
    await db.commit()
    fields = stop_fields(stop)
    return {
        "state": state,
        "stopping": stopping,
        "stopRequestedAt": fields["stop_requested_at"],
        "forceRequested": fields["force_requested"],
    }
