"""A flow's triggers (`oc8.collab.flow_triggers`): the flow editor's "Starts"
section. A flow starts on a schedule, through a secret webhook URL, on a
capa's event (heard through one of its agents' logins) or when another agent
run or flow finishes, each time as the member who set the trigger up.

Who may, by the flow's owning department `D` (`oc8.authz.flow_access`):
reading needs sight of the flow (`may_view_flow`: tenant-wide `flow:view`, or
a seat in `D`); every write tenant-wide `flow:manage` + `trigger:manage`, or a
seat in `D` whose `flow_manage` toggle is on (`may_manage_flow_triggers`). A
flow the caller does not see answers 404, one they see but may not manage
403. A webhook's URL is shown once, on creating it and on rotating it."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from sqlalchemy import select

from oc8 import models as m
from oc8.api.deps import CurrentPrincipal, DbSession, require_flow_read, require_flow_write
from oc8.api.v1._trigger_names import TriggerNames
from oc8.api.v1.flows import _may_not_manage_here
from oc8.api.v1.triggers import (
    _caller_member_id,
    _owner_names,
    _poll_status,
    _poll_statuses,
    _webhook_url,
    setting_options_through_agent,
    trigger_event_catalogue,
)
from oc8.authz.authority import Authority, authority_for_principal
from oc8.authz.flow_access import (
    TRIGGER_MANAGE,
    flow_department,
    may_listen_through,
    may_manage_flow_triggers,
    may_manage_flow_triggers_anywhere,
    may_view_flow,
)
from oc8.authz.permissions import RUN, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.collab.flow_finished import (
    AGENT_RUN_FINISHED,
    CORE_SOURCE,
    FINISHED_EVENT_TYPES,
)
from oc8.collab.flow_triggers import SOURCE_AGENT_KEY, SOURCE_FLOW_KEY, START_DATA_KEY
from oc8.connections.confirmation import (
    clear_trigger_stamp,
    save_may_stamp,
    stamp_trigger,
    trigger_held,
)
from oc8.events.sources import LoginTarget
from oc8.ids import uuid_or_none
from oc8.modelrouter.subscription_guard import SubscriptionModelNotManualOnly, spec_agent_ids
from oc8.schemas.base import CamelModel
from oc8.schemas.dto import TriggerEventDTO, TriggerSettingOptionsDTO
from oc8.triggers.service import (
    InvalidTriggerConfig,
    capa_settings,
    create_flow_trigger,
    delete_trigger,
    flow_creator_refusal,
    flow_trigger_on_refusal,
    rotate_webhook_token,
    update_flow_trigger,
)

router = APIRouter()

#: The coarse doors (`api.deps`): sight of SOME flow, management of SOME
#: flow. Each route then judges the flow's own department.
_Reader = Annotated[HumanActor, Depends(require_flow_read())]
_Manager = Annotated[HumanActor, Depends(require_flow_write())]


class FlowTriggerSourceDTO(CamelModel):
    """The agent or flow whose finished runs start the flow."""

    kind: Literal["agent", "flow"]
    id: str
    #: None when it is gone.
    name: str | None = None


class StartDataDTO(CamelModel):
    #: Start field <- a path into the event (`$.event...`).
    map: dict[str, str] = {}
    #: Start field <- a fixed value.
    fixed: dict[str, Any] = {}


class FlowTriggerDTO(CamelModel):
    id: str
    flow_id: str
    kind: str  # cron | webhook | event
    name: str | None = None
    enabled: bool
    #: `active` (on), `paused` (switched off by the system, see
    #: `last_skip_reason`) or `off` (switched off by a person).
    status: Literal["active", "paused", "off"]
    cron_expression: str | None = None
    timezone: str | None = None
    next_run_at: str | None = None
    #: When it last started a run.
    last_run_at: str | None = None
    #: Why the last fire started nothing, or why it was paused.
    last_skip_reason: str | None = None
    #: The event it listens on: a capa's, or `core` for a finished run.
    event_source: str | None = None
    event_type: str | None = None
    #: A capa's event: the flow's agent whose login hears it.
    listening_agent_id: str | None = None
    listening_agent_name: str | None = None
    #: A capa's polled event: the login it listens on, the listener's fixed
    #: login when it was saved.
    event_target_credential_id: str | None = None
    event_target_oauth_connection_id: str | None = None
    #: A capa's settings, or a finished-event's source and filters; the
    #: start-data mapping is `start_data`.
    event_config: dict[str, Any] = {}
    start_data: StartDataDTO = StartDataDTO()
    #: A finished-event: whose finished runs start the flow.
    source: FlowTriggerSourceDTO | None = None
    #: A webhook's URL: only in the answer that created or rotated it.
    webhook_url: str | None = None
    created_by_member_id: str | None = None
    created_by_name: str | None = None
    acts_for_creator: bool = False
    #: A webhook that delivers what people outside wrote.
    carries_messages: bool = False
    #: How polling goes, for a capa's polled event only.
    poll_status: Any = None


class CreateFlowTriggerRequest(CamelModel):
    kind: Literal["cron", "webhook", "event"]
    name: str | None = Field(default=None, max_length=200)
    enabled: bool = True
    cron_expression: str | None = Field(default=None, max_length=200)
    #: The zone the schedule is read in; the organisation's when omitted.
    timezone: str | None = Field(default=None, max_length=64)
    event_source: str | None = Field(default=None, max_length=200)
    event_type: str | None = Field(default=None, max_length=200)
    #: A capa's event: the listening agent, one of the flow's agents.
    agent_id: uuid.UUID | None = None
    event_config: dict[str, Any] | None = Field(default=None, max_length=16)
    start_data: dict[str, Any] | None = Field(default=None, max_length=2)
    #: A capa's event only: its runs may act through the creator's account.
    acts_for_creator: bool = False
    #: A webhook only: it delivers what people outside wrote, so the flow
    #: answers to an outsider instead of running as automatic work.
    carries_messages: bool = False


class UpdateFlowTriggerRequest(CamelModel):
    enabled: bool | None = None
    #: A new name; empty removes it, omitted keeps it.
    name: str | None = Field(default=None, max_length=200)
    cron_expression: str | None = Field(default=None, max_length=200)
    timezone: str | None = Field(default=None, max_length=64)
    event_config: dict[str, Any] | None = Field(default=None, max_length=16)
    #: Replaces the mapping; `{}` removes it, omitted keeps it.
    start_data: dict[str, Any] | None = Field(default=None, max_length=2)
    acts_for_creator: bool | None = None
    carries_messages: bool | None = None
    #: A capa's event: another listening agent, one of the published flow's
    #: agents with a login for the capa. Its event never changes.
    agent_id: uuid.UUID | None = None
    #: A capa's polled event: the login its listener is fixed to now (one
    #: of the two), as an agent's trigger takes it.
    event_target_credential_id: uuid.UUID | None = None
    event_target_oauth_connection_id: uuid.UUID | None = None


class TriggerAgentDTO(CamelModel):
    id: str
    name: str


# ------------------------------------------------------------------ DTOs


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _finished(t: m.Trigger) -> bool:
    return t.event_source == CORE_SOURCE and t.event_type in FINISHED_EVENT_TYPES


def _source_ref(t: m.Trigger) -> tuple[Literal["agent", "flow"], uuid.UUID | None] | None:
    if not _finished(t):
        return None
    config = t.event_config or {}
    if t.event_type == AGENT_RUN_FINISHED:
        return "agent", uuid_or_none(config.get(SOURCE_AGENT_KEY))
    return "flow", uuid_or_none(config.get(SOURCE_FLOW_KEY))


def _start_data(config: dict[str, Any] | None) -> StartDataDTO:
    stored = (config or {}).get(START_DATA_KEY)
    if not isinstance(stored, dict):
        return StartDataDTO()
    mapped = stored.get("map")
    fixed = stored.get("fixed")
    return StartDataDTO(
        map={k: v for k, v in mapped.items() if isinstance(v, str)}
        if isinstance(mapped, dict)
        else {},
        fixed=dict(fixed) if isinstance(fixed, dict) else {},
    )


async def _dtos(
    db: DbSession, rows: list[m.Trigger], names: TriggerNames, *, writer: bool
) -> list[FlowTriggerDTO]:
    """The triggers as the editor shows them. A source or listener is named
    only when the reader may see it (`TriggerNames`), as the Copilot card
    names them; the login a polled one listens on only to a `writer`, who
    may change it (`_WRITE`)."""
    owners = await _owner_names(db, rows)
    # A finished-event's cursor row is the sweep's, not a poll's.
    cursors = await _poll_statuses(db, [t for t in rows if t.event_source != CORE_SOURCE])
    out: list[FlowTriggerDTO] = []
    for t in rows:
        ref = _source_ref(t)
        source = None
        if ref is not None:
            kind, ref_id = ref
            name = (
                await (names.source_agent if kind == "agent" else names.flow)(ref_id)
                if ref_id
                else None
            )
            source = FlowTriggerSourceDTO(kind=kind, id=str(ref_id) if ref_id else "", name=name)
        settings = capa_settings(t.event_config)
        out.append(
            FlowTriggerDTO(
                id=str(t.id),
                flow_id=str(t.flow_id),
                kind=t.kind,
                name=t.name,
                enabled=t.enabled,
                status="active" if t.enabled else "paused" if t.last_skip_reason else "off",
                cron_expression=t.cron_expression,
                timezone=t.timezone,
                next_run_at=_iso(t.next_run_at),
                last_run_at=_iso(t.last_run_at),
                last_skip_reason=t.last_skip_reason,
                event_source=t.event_source,
                event_type=t.event_type,
                listening_agent_id=str(t.agent_id) if t.agent_id else None,
                listening_agent_name=await names.listener(t.agent_id) if t.agent_id else None,
                event_target_credential_id=str(t.event_target_credential_id)
                if writer and t.event_target_credential_id
                else None,
                event_target_oauth_connection_id=str(t.event_target_oauth_connection_id)
                if writer and t.event_target_oauth_connection_id
                else None,
                event_config=settings,
                start_data=_start_data(t.event_config),
                source=source,
                created_by_member_id=str(t.created_by_member_id)
                if t.created_by_member_id
                else None,
                created_by_name=owners.get(t.created_by_member_id)
                if t.created_by_member_id
                else None,
                acts_for_creator=t.acts_for_creator,
                carries_messages=t.carries_messages,
                poll_status=_poll_status(t, cursors) if t.event_source != CORE_SOURCE else None,
            )
        )
    return out


async def _writer(request: Request, db: DbSession, actor: HumanActor, flow_id: uuid.UUID) -> bool:
    """Whether the caller may change this flow's triggers -- and so may see
    and change the login a polled one listens on (`may_manage_flow_triggers`
    in the flow's department)."""
    flow = await db.get(m.Flow, flow_id)
    if flow is None or flow.tenant_id != actor.principal.tenant_id:
        return False
    return may_manage_flow_triggers(
        await _authority(request, db, actor), actor.scope, await flow_department(db, flow)
    )


async def _names(request: Request, db: DbSession, actor: HumanActor) -> TriggerNames:
    """What the caller may see of trigger sources and listeners."""
    return await TriggerNames.for_reader(
        db,
        tenant_id=actor.principal.tenant_id,
        scope=actor.scope,
        authority=await _authority(request, db, actor),
    )


async def _dto(
    request: Request,
    db: DbSession,
    actor: HumanActor,
    t: m.Trigger,
    *,
    webhook_url: str | None = None,
) -> FlowTriggerDTO:
    [dto] = await _dtos(
        db,
        [t],
        await _names(request, db, actor),
        writer=await _writer(request, db, actor, t.flow_id),
    )
    if webhook_url is not None:
        dto.webhook_url = webhook_url
    return dto


# ------------------------------------------------------------------ lookups

_FLOW_NOT_FOUND = "flow not found"
_TRIGGER_NOT_FOUND = "trigger not found"


async def _flow(db: DbSession, principal: CurrentPrincipal, flow_id: uuid.UUID) -> m.Flow:
    flow = await db.get(m.Flow, flow_id)
    if flow is None or flow.tenant_id != principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _FLOW_NOT_FOUND)
    return flow


async def _live_flow(db: DbSession, principal: CurrentPrincipal, flow_id: uuid.UUID) -> m.Flow:
    flow = await _flow(db, principal, flow_id)
    if flow.archived_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _FLOW_NOT_FOUND)
    return flow


async def _trigger(db: DbSession, principal: CurrentPrincipal, trigger_id: uuid.UUID) -> m.Trigger:
    trigger = await db.get(m.Trigger, trigger_id)
    if (
        trigger is None
        or trigger.flow_id is None
        or trigger.tenant_id != principal.tenant_id
        or trigger.chat_session_id is not None
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, _TRIGGER_NOT_FOUND)
    return trigger


async def _authority(request: Request, db: DbSession, actor: HumanActor) -> Authority:
    return await authority_for_principal(request, db, actor.principal)


async def _seen_flow(
    request: Request, db: DbSession, actor: HumanActor, flow_id: uuid.UUID
) -> m.Flow:
    """The flow, where the caller may see it (`may_view_flow` in its owning
    department); 404 -- as a missing one -- where they may not."""
    flow = await _flow(db, actor.principal, flow_id)
    authority = await _authority(request, db, actor)
    if not may_view_flow(authority, actor.scope, await flow_department(db, flow)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, _FLOW_NOT_FOUND)
    return flow


async def _authorize_triggers(
    request: Request, db: DbSession, actor: HumanActor, flow: m.Flow, *, not_found: str
) -> None:
    """May `actor` change `flow`'s triggers (`may_manage_flow_triggers` in
    its owning department)? `flows._authorize_manage`'s shape: 404 where they
    may not even see the flow, so the refusal confirms nothing; 403 where
    they see it but may not manage its triggers."""
    authority = await _authority(request, db, actor)
    owner = await flow_department(db, flow)
    if may_manage_flow_triggers(authority, actor.scope, owner):
        return
    if not may_view_flow(authority, actor.scope, owner):
        raise HTTPException(status.HTTP_404_NOT_FOUND, not_found)
    raise _may_not_manage_here()


async def _managed_flow(
    request: Request, db: DbSession, actor: HumanActor, flow_id: uuid.UUID
) -> m.Flow:
    """A live flow whose triggers the caller may change."""
    flow = await _live_flow(db, actor.principal, flow_id)
    await _authorize_triggers(request, db, actor, flow, not_found=_FLOW_NOT_FOUND)
    return flow


async def _managed_trigger(
    request: Request, db: DbSession, actor: HumanActor, trigger_id: uuid.UUID
) -> m.Trigger:
    """A flow's trigger the caller may change, judged by its flow's owning
    department."""
    trigger = await _trigger(db, actor.principal, trigger_id)
    flow = await db.get(m.Flow, trigger.flow_id)
    if flow is None or flow.tenant_id != actor.principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _TRIGGER_NOT_FOUND)
    await _authorize_triggers(request, db, actor, flow, not_found=_TRIGGER_NOT_FOUND)
    return trigger


def _refused(exc: Exception) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))


# ------------------------------------------------------------------ routes


@router.get("/flows/{flow_id}/triggers", response_model=list[FlowTriggerDTO])
async def list_flow_triggers(
    flow_id: uuid.UUID, request: Request, db: DbSession, actor: _Reader
) -> list[FlowTriggerDTO]:
    """The flow's triggers, oldest first, for whoever sees the flow. An
    archived flow's are listed too: they were switched off with it."""
    principal = actor.principal
    await _seen_flow(request, db, actor, flow_id)
    rows = (
        (
            await db.execute(
                select(m.Trigger)
                .where(m.Trigger.flow_id == flow_id, m.Trigger.tenant_id == principal.tenant_id)
                .order_by(m.Trigger.created_at, m.Trigger.id)
            )
        )
        .scalars()
        .all()
    )
    return await _dtos(
        db,
        list(rows),
        await _names(request, db, actor),
        writer=await _writer(request, db, actor, flow_id),
    )


@router.post(
    "/flows/{flow_id}/triggers",
    response_model=FlowTriggerDTO,
    status_code=status.HTTP_201_CREATED,
)
async def create_flow_trigger_route(
    flow_id: uuid.UUID,
    body: CreateFlowTriggerRequest,
    request: Request,
    db: DbSession,
    actor: _Manager,
) -> FlowTriggerDTO:
    """Add a trigger, as the caller: the flow starts as them at every fire. A
    webhook's URL is in this answer only."""
    principal = actor.principal
    await _managed_flow(request, db, actor, flow_id)
    caller = await _caller_member_id(db, principal)
    try:
        trigger = await create_flow_trigger(
            db,
            tenant_id=principal.tenant_id,
            flow_id=flow_id,
            kind=body.kind,
            created_by_member_id=caller,
            name=body.name,
            enabled=body.enabled,
            cron_expression=body.cron_expression,
            timezone=body.timezone,
            event_source=body.event_source,
            event_type=body.event_type,
            agent_id=body.agent_id,
            event_config=body.event_config,
            start_data=body.start_data,
            acts_for_creator=body.acts_for_creator,
            carries_messages=body.carries_messages,
        )
    # Raised after the flush: the caller's transaction rolls the row back.
    except (InvalidTriggerConfig, SubscriptionModelNotManualOnly) as exc:
        raise _refused(exc) from exc
    url = _webhook_url(trigger.webhook_token) if trigger.webhook_token else None
    return await _dto(request, db, actor, trigger, webhook_url=url)


def _stored_mapping(value: dict[str, Any] | None) -> dict[str, Any]:
    """A start-data mapping as it is stored: empty parts left out."""
    return {k: v for k, v in (value or {}).items() if v}


def _without_unchanged(trigger: m.Trigger, body: UpdateFlowTriggerRequest) -> None:
    """Leave out of `body` what equals the trigger as it is (compared as
    stored), as the agent route compares (`triggers._changes_what_runs`): a
    rename alone neither takes the trigger over nor redraws its schedule. A
    start-data mapping sent inside `event_config` counts as `start_data`."""
    if body.event_config is not None and START_DATA_KEY in body.event_config:
        settings = dict(body.event_config)
        mapping = settings.pop(START_DATA_KEY)
        if body.start_data is None:
            body.start_data = mapping if isinstance(mapping, dict) else {}
        body.event_config = settings
    if body.cron_expression is not None and body.cron_expression.strip() == (
        trigger.cron_expression or ""
    ):
        body.cron_expression = None
    if body.timezone is not None and body.timezone == (trigger.timezone or ""):
        body.timezone = None
    if body.start_data is not None and _stored_mapping(body.start_data) == _stored_mapping(
        (trigger.event_config or {}).get(START_DATA_KEY)
    ):
        body.start_data = None
    if body.event_config is not None and capa_settings(body.event_config) == capa_settings(
        trigger.event_config
    ):
        body.event_config = None
    if body.enabled is not None and body.enabled == trigger.enabled:
        body.enabled = None
    if body.agent_id is not None and body.agent_id == trigger.agent_id:
        body.agent_id = None
    if body.carries_messages is not None and body.carries_messages == trigger.carries_messages:
        body.carries_messages = None
    if (
        body.event_target_credential_id is not None
        or body.event_target_oauth_connection_id is not None
    ) and (
        body.event_target_credential_id == trigger.event_target_credential_id
        and body.event_target_oauth_connection_id == trigger.event_target_oauth_connection_id
    ):
        body.event_target_credential_id = None
        body.event_target_oauth_connection_id = None


def _target(body: UpdateFlowTriggerRequest) -> LoginTarget | None:
    try:
        return LoginTarget.of(
            credential_id=body.event_target_credential_id,
            oauth_connection_id=body.event_target_oauth_connection_id,
        )
    except ValueError as exc:
        raise _refused(exc) from exc


def _changes_what_runs(body: UpdateFlowTriggerRequest) -> bool:
    """Whether the update (`_without_unchanged`) changes what the trigger
    starts, or switches it on: whoever does that becomes the member the flow
    starts as."""
    return (
        body.enabled is True
        or body.cron_expression is not None
        or bool(body.timezone)
        or body.event_config is not None
        or body.start_data is not None
        or body.agent_id is not None
        or body.carries_messages is not None
        or body.event_target_credential_id is not None
        or body.event_target_oauth_connection_id is not None
    )


async def _take_over(
    db: DbSession, trigger: m.Trigger, caller: uuid.UUID | None, *, stays_on: bool
) -> None:
    """`caller` becomes the member the flow starts as; the trigger no longer
    acts through the previous creator's account. 422 when they cannot be,
    and, for a trigger that `stays_on`, when it could not be on as theirs
    (`flow_trigger_on_refusal`, as switching it on judges it): the request
    rolls back, so the trigger is left as it was."""
    trigger.created_by_member_id = caller
    trigger.acts_for_creator = False
    refusal = await flow_creator_refusal(db, caller)
    if refusal is None and stays_on:
        refusal = await flow_trigger_on_refusal(db, trigger)
    if refusal is not None:
        raise _refused(ValueError(refusal))


@router.patch("/flow-triggers/{trigger_id}", response_model=FlowTriggerDTO)
async def update_flow_trigger_route(
    trigger_id: uuid.UUID,
    body: UpdateFlowTriggerRequest,
    request: Request,
    db: DbSession,
    actor: _Manager,
) -> FlowTriggerDTO:
    """Change a trigger. Whoever changes what it starts, or switches it on,
    becomes the member the flow starts as, and its runs no longer act
    through the previous creator's account. A capa's event may get another
    listening agent or login, checked as on create; its event stays."""
    principal = actor.principal
    trigger = await _managed_trigger(request, db, actor, trigger_id)
    caller = await _caller_member_id(db, principal)
    owner = trigger.created_by_member_id
    _without_unchanged(trigger, body)
    target = _target(body)
    moved = await db.get(m.Agent, body.agent_id) if body.agent_id is not None else None
    if body.agent_id is not None and (
        moved is None or moved.tenant_id != principal.tenant_id or moved.deleted_at is not None
    ):
        raise _refused(ValueError("the listening agent does not exist"))
    listener = moved or (await db.get(m.Agent, trigger.agent_id) if trigger.agent_id else None)
    # Decided before the save changes anything (Ruling FR-C1). Another
    # listener holds no confirmation of the trigger yet, as on create.
    held = (
        None if listener is None or moved is not None else await trigger_held(db, trigger, listener)
    )
    may_stamp = listener is not None and await save_may_stamp(db, listener, held=held)
    if body.acts_for_creator is True:
        if owner is not None and caller != owner:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "only the trigger's creator can let it act for them"
            )
        if trigger.agent_id is None:
            raise _refused(ValueError("only a capa's event can act through your account"))
    if (
        listener is not None
        and (moved is not None or _changes_what_runs(body))
        and not await may_listen_through(
            db, await _authority(request, db, actor), actor.scope, listener.id
        )
    ):
        # It would listen through that agent's login as the caller from now.
        raise _refused(ValueError("you may not listen through an agent you cannot see"))
    if owner is None or (caller != owner and _changes_what_runs(body)):
        # Switched on by this request, `update_trigger` judges it; switched
        # off, nothing will fire; listening otherwise, `update_flow_trigger`
        # judges it once it does.
        stays_on = (
            trigger.enabled and body.enabled is None and body.agent_id is None and target is None
        )
        await _take_over(db, trigger, caller, stays_on=stays_on)
    if body.acts_for_creator is not None:
        trigger.acts_for_creator = (
            body.acts_for_creator
            and trigger.agent_id is not None
            and trigger.created_by_member_id is not None
        )
    try:
        updated = await update_flow_trigger(
            db,
            trigger,
            enabled=body.enabled,
            name=body.name,
            cron_expression=body.cron_expression,
            timezone=body.timezone,
            event_config=body.event_config,
            start_data=body.start_data,
            agent_id=body.agent_id,
            target=target,
            carries_messages=body.carries_messages,
        )
    except (InvalidTriggerConfig, SubscriptionModelNotManualOnly) as exc:
        raise _refused(exc) from exc
    if listener is not None and caller is not None and updated.created_by_member_id == caller:
        if may_stamp:
            await stamp_trigger(db, updated, confirmed_by=caller)
        elif held is None or owner != caller:
            clear_trigger_stamp(updated)
        await db.flush()
    return await _dto(request, db, actor, updated)


@router.delete("/flow-triggers/{trigger_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_flow_trigger_route(
    trigger_id: uuid.UUID, request: Request, db: DbSession, actor: _Manager
) -> None:
    await delete_trigger(db, await _managed_trigger(request, db, actor, trigger_id))


@router.post(
    "/flow-triggers/{trigger_id}/webhook-token",
    response_model=FlowTriggerDTO,
)
async def rotate_flow_trigger_webhook(
    trigger_id: uuid.UUID, request: Request, db: DbSession, actor: _Manager
) -> FlowTriggerDTO:
    """A new secret URL for a webhook trigger, shown in this answer only; the
    old one stops working at once. Whoever rotates it holds the URL, so the
    flow then starts as them."""
    principal = actor.principal
    trigger = await _managed_trigger(request, db, actor, trigger_id)
    if trigger.kind == "webhook":
        caller = await _caller_member_id(db, principal)
        if trigger.created_by_member_id is None or caller != trigger.created_by_member_id:
            await _take_over(db, trigger, caller, stays_on=trigger.enabled)
    try:
        token = await rotate_webhook_token(db, trigger)
    except InvalidTriggerConfig as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return await _dto(request, db, actor, trigger, webhook_url=_webhook_url(token))


@router.get(
    "/flows/{flow_id}/trigger-listeners",
    response_model=list[TriggerAgentDTO],
)
async def list_trigger_listeners(
    flow_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _Manager,
    event_source: Annotated[str, Query(alias="eventSource", max_length=200)],
    event_type: Annotated[str, Query(alias="eventType", max_length=200)],
) -> list[TriggerAgentDTO]:
    """The agents a capa's event may listen through: those the flow's
    published version runs that have a login for the event's capa (the one
    they are fixed to for its tools, as the caller would set it up)."""
    from oc8.events.sources import fixed_login, polled_event_spec

    principal = actor.principal
    flow = await _managed_flow(request, db, actor, flow_id)
    version = (
        await db.get(m.FlowVersion, flow.current_version_id) if flow.current_version_id else None
    )
    ids = spec_agent_ids(version.spec) if version is not None else set()
    if not ids:
        return []
    agents = (
        (
            await db.execute(
                select(m.Agent)
                .where(m.Agent.id.in_(ids), m.Agent.deleted_at.is_(None))
                .order_by(m.Agent.name, m.Agent.id)
            )
        )
        .scalars()
        .all()
    )
    from oc8.automation.catalogue import list_installed_automation_events

    known = {
        (e.source, e.type)
        for e in await list_installed_automation_events(db)
        if e.source != CORE_SOURCE
    }
    if (event_source, event_type) not in known:
        return []  # no capa of this organisation offers it
    spec = await polled_event_spec(db, event_source, event_type)
    caller = await _caller_member_id(db, principal)
    out: list[TriggerAgentDTO] = []
    authority = await _authority(request, db, actor)
    for agent in agents:
        if not await may_listen_through(db, authority, actor.scope, agent.id):
            continue  # another department's login: not for a seat to read
        if spec is not None:
            if spec.tool_key is None:
                continue
            if await fixed_login(db, agent.id, spec.tool_key, creator=caller) is None:
                continue
        out.append(TriggerAgentDTO(id=str(agent.id), name=agent.name))
    return out


@router.get("/flows/{flow_id}/trigger-events", response_model=list[TriggerEventDTO])
async def list_flow_trigger_events(
    flow_id: uuid.UUID, request: Request, db: DbSession, actor: _Manager
) -> list[TriggerEventDTO]:
    """`GET /trigger-events` for this flow's Starts form: the same catalogue,
    for whoever may change this flow's triggers -- a `flow_manage` seat in its
    department holds no `trigger:view` that `/trigger-events` asks for. Its
    own route rather than a widened door there, so nothing changes for an
    agent's triggers."""
    await _managed_flow(request, db, actor, flow_id)
    return await trigger_event_catalogue(db)


@router.get(
    "/flows/{flow_id}/trigger-listeners/{agent_id}/trigger-events/{event_source}/{event_type}"
    "/options/{key}",
    response_model=TriggerSettingOptionsDTO,
)
async def list_flow_trigger_setting_options(
    flow_id: uuid.UUID,
    agent_id: uuid.UUID,
    event_source: str,
    event_type: str,
    key: str,
    request: Request,
    db: DbSession,
    actor: _Manager,
) -> TriggerSettingOptionsDTO:
    """A capa event's setting choices for this flow's Starts form, read
    through `agent_id`'s fixed login as the agent's own route reads them
    (`/agents/{id}/trigger-events/.../options/{key}`). For whoever may change
    this flow's triggers, and only through an agent the flow's published
    version runs that the caller may listen through (`may_listen_through`,
    as `trigger-listeners` lists them); 404 for any other."""
    flow = await _managed_flow(request, db, actor, flow_id)
    version = (
        await db.get(m.FlowVersion, flow.current_version_id) if flow.current_version_id else None
    )
    agent = await db.get(m.Agent, agent_id)
    if (
        version is None
        or agent_id not in spec_agent_ids(version.spec)
        or agent is None
        or agent.tenant_id != actor.principal.tenant_id
        or agent.deleted_at is not None
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    if not await may_listen_through(
        db, await _authority(request, db, actor), actor.scope, agent_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    return await setting_options_through_agent(
        db,
        actor.principal,
        agent_id=agent_id,
        event_source=event_source,
        event_type=event_type,
        key=key,
    )


@router.get("/flow-trigger-sources/agents", response_model=list[TriggerAgentDTO])
async def list_trigger_source_agents(
    request: Request, db: DbSession, actor: _Manager
) -> list[TriggerAgentDTO]:
    """The agents whose finished runs may start a flow: the live ones whose
    runs the caller may read (`run:view` reach), as saving checks again. For
    whoever may change SOME flow's triggers."""
    from oc8.agents.repo import run_reach, run_reachable_agent_ids

    principal = actor.principal
    authority = await _authority(request, db, actor)
    if not may_manage_flow_triggers_anywhere(authority, actor.scope):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"requires permission: {TRIGGER_MANAGE}")
    reach = await run_reach(db, authority=authority, scope=actor.scope, permission=perm(RUN, VIEW))
    rows = (
        await db.execute(
            select(m.Agent.id, m.Agent.name)
            .where(
                m.Agent.tenant_id == principal.tenant_id,
                m.Agent.deleted_at.is_(None),
                m.Agent.is_tenant_assistant.is_(False),
            )
            .order_by(m.Agent.name, m.Agent.id)
        )
    ).all()
    seen = await run_reachable_agent_ids(
        db, reach=reach, tenant_id=principal.tenant_id, agent_ids=[r.id for r in rows]
    )
    return [TriggerAgentDTO(id=str(r.id), name=r.name) for r in rows if r.id in seen]
