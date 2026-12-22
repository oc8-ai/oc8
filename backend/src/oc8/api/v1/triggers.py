"""CRUD for cron/event Triggers (§8.4): backs the frontend schedule editor
and (future) event-trigger UI."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select

from oc8 import models as m
from oc8.api.deps import (
    CurrentPrincipal,
    DbSession,
    authorize_in_department,
    refuse_personal_agent_content,
    refuse_personal_agent_write,
    require_departmental,
)
from oc8.authz.permissions import DEPARTMENT_OWN, MANAGE, TRIGGER, VIEW, perm
from oc8.authz.scope import scope_for_principal
from oc8.automation.catalogue import CORE_I18N, list_installed_automation_events
from oc8.capas.i18n import translations_for
from oc8.config import get_settings
from oc8.connections.confirmation import (
    clear_trigger_stamp,
    save_may_stamp,
    stamp_trigger,
    trigger_confirmed,
    trigger_held,
)
from oc8.events.sources import LoginTarget
from oc8.modelrouter.subscription_guard import (
    SubscriptionModelNotManualOnly,
    assert_manual_only_compatible,
)
from oc8.schemas.dto import (
    TriggerDTO,
    TriggerEventConfigFieldDTO,
    TriggerEventConfigOptionDTO,
    TriggerEventDTO,
    TriggerPollStatusDTO,
    TriggerSettingOptionDTO,
    TriggerSettingOptionsDTO,
)
from oc8.schemas.requests import CreateTriggerRequest, UpdateTriggerRequest
from oc8.triggers.service import (
    InvalidTriggerConfig,
    clean_precondition,
    create_trigger,
    delete_trigger,
    get_trigger,
    list_triggers_for_agent,
    polled_event_target,
    polled_settings,
    saved_settings,
    update_trigger,
)

router = APIRouter()


def _webhook_url(token: str) -> str:
    base = get_settings().oauth_redirect_base_url.rstrip("/")
    return f"{base}/api/v1/webhooks/{token}"


async def _owner_names(db: DbSession, triggers: list[m.Trigger]) -> dict[uuid.UUID, str]:
    ids = {t.created_by_member_id for t in triggers if t.created_by_member_id is not None}
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(
                m.OrgMember.id, m.OrgMember.display_name, m.OrgMember.email, m.OrgMember.subject
            ).where(m.OrgMember.id.in_(ids))
        )
    ).all()
    # A member without a display name (the dev admin's is empty) is named by
    # their email, else their login: "Created by" with no name says nothing.
    return {r.id: (r.display_name or r.email or r.subject) for r in rows}


async def _needs_confirmation(
    db: DbSession, triggers: list[m.Trigger], caller: uuid.UUID | None
) -> set[uuid.UUID]:
    """The caller's own triggers that act through their account and whose
    agent changed since they last saved them (the runtime rule:
    connections.access.schedule_confirmed). Nobody else is asked."""
    out: set[uuid.UUID] = set()
    for t in triggers:
        if caller is None or t.created_by_member_id != caller:
            continue
        if t.kind in ("webhook", "event") and not t.acts_for_creator:
            continue
        if not await trigger_confirmed(db, t):
            out.add(t.id)
    return out


async def _owned_agents(db: DbSession, triggers: list[m.Trigger]) -> set[uuid.UUID]:
    """The agents of `triggers` whose department has an owner: their
    triggers are confirmed on the owner's confirmation card (Ruling FR-C1)."""
    ids = {t.agent_id for t in triggers}
    if not ids:
        return set()
    rows = await db.execute(
        select(m.Agent.id)
        .join(m.Department, m.Department.id == m.Agent.department_id)
        .where(m.Agent.id.in_(ids), m.Department.owner_member_id.is_not(None))
    )
    return set(rows.scalars())


async def _poll_statuses(
    db: DbSession, triggers: list[m.Trigger]
) -> dict[uuid.UUID, m.EventSourceCursor]:
    """The cursor rows of the polled triggers among `triggers`."""
    ids = [t.id for t in triggers if t.kind == "event"]
    if not ids:
        return {}
    rows = (
        (
            await db.execute(
                select(m.EventSourceCursor).where(m.EventSourceCursor.trigger_id.in_(ids))
            )
        )
        .scalars()
        .all()
    )
    return {row.trigger_id: row for row in rows}


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _polled(t: m.Trigger, cursors: dict[uuid.UUID, m.EventSourceCursor]) -> bool:
    """A trigger that listens on a login (a credential or an OAuth
    connection), or did until that login was deleted or revoked: it keeps its
    cursor row, so it still shows its status and settings and can be switched
    on again with the agent's new login."""
    return (
        t.event_target_credential_id is not None
        or t.event_target_oauth_connection_id is not None
        or t.id in cursors
    )


def _poll_status(
    t: m.Trigger, cursors: dict[uuid.UUID, m.EventSourceCursor]
) -> TriggerPollStatusDTO | None:
    if not _polled(t, cursors):
        return None
    row = cursors.get(t.id)
    if row is None:
        return TriggerPollStatusDTO()
    return TriggerPollStatusDTO(
        last_polled_at=_iso(row.last_polled_at),
        last_ok_at=_iso(row.last_ok_at),
        last_error=row.last_error,
        last_error_at=_iso(row.last_error_at),
        last_skipped=row.last_skipped,
        last_skipped_at=_iso(row.last_skipped_at),
    )


async def _to_dto(db: DbSession, t: m.Trigger, caller: uuid.UUID | None) -> TriggerDTO:
    flagged = await _needs_confirmation(db, [t], caller)
    return _dto_with(
        t,
        await _owner_names(db, [t]),
        needs_confirmation=flagged,
        cursors=await _poll_statuses(db, [t]),
        owned=await _owned_agents(db, [t]),
    )


def _dto_with(
    t: m.Trigger,
    names: dict[uuid.UUID, str],
    *,
    needs_confirmation: set[uuid.UUID],
    cursors: dict[uuid.UUID, m.EventSourceCursor],
    owned: set[uuid.UUID],
) -> TriggerDTO:
    return TriggerDTO(
        id=str(t.id),
        agent_id=str(t.agent_id),
        kind=t.kind,
        task_text=t.task_text,
        name=t.name,
        enabled=t.enabled,
        cron_expression=t.cron_expression,
        timezone=t.timezone,
        next_run_at=t.next_run_at.isoformat() if t.next_run_at else None,
        last_run_at=t.last_run_at.isoformat() if t.last_run_at else None,
        event_source=t.event_source,
        event_type=t.event_type,
        webhook_url=_webhook_url(t.webhook_token) if t.webhook_token else None,
        created_by_member_id=str(t.created_by_member_id) if t.created_by_member_id else None,
        created_by_name=names.get(t.created_by_member_id) if t.created_by_member_id else None,
        acts_for_creator=t.acts_for_creator,
        carries_messages=t.carries_messages,
        needs_confirmation=t.id in needs_confirmation,
        owner_confirms=t.agent_id in owned,
        event_target_credential_id=(
            str(t.event_target_credential_id) if t.event_target_credential_id else None
        ),
        event_target_oauth_connection_id=(
            str(t.event_target_oauth_connection_id) if t.event_target_oauth_connection_id else None
        ),
        event_config=dict(t.event_config or {}),
        precondition=t.precondition,
        poll_status=_poll_status(t, cursors),
        last_skip_reason=t.last_skip_reason,
    )


async def _caller_member_id(db: DbSession, principal: CurrentPrincipal) -> uuid.UUID | None:
    """Whose account the trigger's runs act through in "user" mode."""
    try:
        member, _scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError:
        return None
    return member.id if member is not None else None


async def _changes_what_runs(db: DbSession, trigger: m.Trigger, body: UpdateTriggerRequest) -> bool:
    named = (
        body.event_target_credential_id is not None
        or body.event_target_oauth_connection_id is not None
    )
    if body.event_config is not None or named:
        # Compared as they would be stored (stripped, filled): whitespace
        # alone changes nothing. A refusal surfaces from update_trigger.
        try:
            target, config = await polled_settings(
                db,
                trigger,
                event_config=body.event_config,
                target=LoginTarget.of(
                    credential_id=body.event_target_credential_id,
                    oauth_connection_id=body.event_target_oauth_connection_id,
                ),
            )
        except (InvalidTriggerConfig, ValueError):
            return True
        if target != LoginTarget.of_trigger(trigger) or config != await saved_settings(db, trigger):
            return True
    if body.precondition is not None:
        # Which events start a run under the owner's account changes too.
        try:
            if clean_precondition(body.precondition) != trigger.precondition:
                return True
        except InvalidTriggerConfig:
            return True
    return (
        (body.task_text is not None and body.task_text != trigger.task_text)
        or (
            body.cron_expression is not None
            and trigger.kind == "cron"
            and body.cron_expression != trigger.cron_expression
        )
        or (bool(body.timezone) and trigger.kind == "cron" and body.timezone != trigger.timezone)
        # Whose data rights its runs have.
        or (body.carries_messages is not None and body.carries_messages != trigger.carries_messages)
        or body.enabled is True
    )


def _translations(i18n: dict[str, dict[str, str]], text: str) -> dict[str, str]:
    return translations_for(i18n, text) if text else {}


@router.get(
    "/trigger-events",
    response_model=list[TriggerEventDTO],
    # Departmental: the trigger editor on a personal department owner's agent
    # page reads it too. It is the catalogue of events this organisation's
    # capas offer -- no department's data -- so admitting the owner's seat at
    # the door needs no narrowing behind it.
    dependencies=[Depends(require_departmental(perm(TRIGGER, VIEW)))],
)
async def list_trigger_events(db: DbSession, principal: CurrentPrincipal) -> list[TriggerEventDTO]:
    """The events a trigger may listen on, from core and this organisation's
    enabled capas, with how the trigger editor shows them: a polled event's
    settings and the tool key whose fixed login it listens on."""
    return await trigger_event_catalogue(db)


async def trigger_event_catalogue(db: DbSession) -> list[TriggerEventDTO]:
    """`GET /trigger-events`' answer, for whichever door admitted the caller
    (here, and a flow's Starts form: `flow_triggers`)."""
    from oc8.capas.discovery import find_plugin
    from oc8.events.sources import polled_event_spec

    out: list[TriggerEventDTO] = []
    catalogs: dict[str, tuple[dict[str, dict[str, str]], str]] = {}
    for event in await list_installed_automation_events(db):
        if event.source not in catalogs:
            found = find_plugin(event.source) if event.source != "core" else None
            label = (found.manifest or {}).get("label") if found is not None else None
            catalogs[event.source] = (
                CORE_I18N if event.source == "core" else dict(found.i18n) if found else {},
                label if isinstance(label, str) and label else event.source,
            )
        i18n, source_label = catalogs[event.source]
        tool_key: str | None = None
        if event.polled:
            spec = await polled_event_spec(db, event.source, event.type)
            tool_key = spec.tool_key if spec is not None else None
        out.append(
            TriggerEventDTO(
                source=event.source,
                type=event.type,
                label=event.label,
                label_translations=_translations(i18n, event.label),
                description=event.description,
                description_translations=_translations(i18n, event.description),
                polled=event.polled,
                pushed=event.pushed,
                tool_key=tool_key,
                editor_label=event.editor_label,
                editor_label_translations=_translations(i18n, event.editor_label),
                task_default=event.task_default,
                task_default_translations=_translations(i18n, event.task_default),
                source_label=source_label,
                source_label_translations=_translations(i18n, source_label),
                flow_only=event.flow_only,
                config=[
                    TriggerEventConfigFieldDTO(
                        key=field.key,
                        label=field.label,
                        label_translations=_translations(i18n, field.label),
                        kind=field.kind,
                        default=field.default,
                        default_from=field.default_from,
                        help=field.help,
                        help_translations=_translations(i18n, field.help),
                        required=field.required,
                        options=[
                            TriggerEventConfigOptionDTO(
                                value=value,
                                label=label or value,
                                label_translations=_translations(i18n, label),
                            )
                            for value, label in field.options
                        ],
                        options_from=field.options_from,
                        max_items=field.max_items,
                    )
                    for field in event.config
                ],
            )
        )
    return out


@router.get(
    "/agents/{agent_id}/trigger-events/{event_source}/{event_type}/options/{key}",
    response_model=TriggerSettingOptionsDTO,
    dependencies=[Depends(require_departmental(perm(TRIGGER, MANAGE)))],
)
async def list_trigger_setting_options(
    agent_id: uuid.UUID,
    event_source: str,
    event_type: str,
    key: str,
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
) -> TriggerSettingOptionsDTO:
    """The choices of one trigger setting that come from the connection
    (`options_from`), read through the agent's fixed login for the event
    capa's tools (`oc8.triggers.options`). For whoever may change the agent's
    triggers. `available = false` means: type the value."""
    agent = await db.get(m.Agent, agent_id)
    not_found = HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    if agent is None or agent.deleted_at is not None:
        raise not_found
    await _authorize_trigger_write(request, db, principal, agent.department_id, not_found)
    return await setting_options_through_agent(
        db,
        principal,
        agent_id=agent_id,
        event_source=event_source,
        event_type=event_type,
        key=key,
    )


async def setting_options_through_agent(
    db: DbSession,
    principal: CurrentPrincipal,
    *,
    agent_id: uuid.UUID,
    event_source: str,
    event_type: str,
    key: str,
) -> TriggerSettingOptionsDTO:
    """A setting's choices read through `agent_id`'s fixed login, for a
    caller already allowed to ask (the agent's triggers here, a flow's in
    `flow_triggers`). Commits the session before asking the far system."""
    from oc8.triggers.options import Question, ask, prepare

    found = await prepare(
        db,
        tenant_id=principal.tenant_id,
        agent_id=agent_id,
        event_source=event_source,
        event_type=event_type,
        key=key,
        creator=await _caller_member_id(db, principal),
    )
    if isinstance(found, Question):
        # Everything the database knows is read: end the transaction, so no
        # connection is held while the far system is asked. Nothing below
        # touches the session again.
        await db.commit()
        found = await ask(found)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this setting has no options to list")
    return TriggerSettingOptionsDTO(
        options=[TriggerSettingOptionDTO(value=v, label=label or v) for v, label in found.options],
        available=found.available,
        truncated=found.truncated,
    )


@router.get(
    "/trigger-events/{event_source}/{event_type}/options/{key}",
    response_model=TriggerSettingOptionsDTO,
    # `department:own` too: a member before their first hire holds no seat
    # anywhere yet, and may still ask their own login (checked below).
    dependencies=[
        Depends(require_departmental(perm(TRIGGER, MANAGE), or_tenant_wide=DEPARTMENT_OWN))
    ],
)
async def list_trigger_setting_options_for_login(
    event_source: str,
    event_type: str,
    key: str,
    credential_id: Annotated[uuid.UUID, Query(alias="credentialId")],
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
    department_id: Annotated[uuid.UUID | None, Query(alias="departmentId")] = None,
) -> TriggerSettingOptionsDTO:
    """The same choices before the agent exists: read through a login the
    hire wizard has chosen for the event capa's tools. The login is the
    caller's own (owning it is the right to ask it, department or not), or an
    organisation login enabled for `departmentId`, where the caller may change
    triggers and the capa's tools are not switched off -- what a hire into
    that department may bind. Anything else answers as if the login did not
    exist."""
    from oc8.credentials.enablement import enabled_credentials
    from oc8.departments.repo import live_department
    from oc8.events.sources import LoginTarget, polled_event_spec
    from oc8.triggers.options import Question, ask, prepare_for_login

    not_found = HTTPException(status.HTTP_404_NOT_FOUND, "login not found")
    spec = await polled_event_spec(db, event_source, event_type)
    wanted = spec.registered.credential_type if spec and spec.registered else None
    credential = await db.get(m.Credential, credential_id)
    if (
        wanted is None
        or credential is None
        or credential.tenant_id != principal.tenant_id
        or credential.credential_type != wanted
    ):
        raise not_found
    caller = await _caller_member_id(db, principal)
    if credential.owner_member_id is None:
        if department_id is None:
            raise not_found
        await _authorize_trigger_write(request, db, principal, department_id, not_found)
        department = await live_department(
            db, tenant_id=principal.tenant_id, department_id=department_id
        )
        frame_tools = (department.frame or {}).get("tools") if department is not None else None
        policy = frame_tools.get(spec.tool_key) if isinstance(frame_tools, dict) and spec else None
        if department is None or (isinstance(policy, dict) and policy.get("enabled") is not True):
            # A hire into it could not bind the login either.
            raise not_found
        enabled = await enabled_credentials(db, credential_type=wanted, department_id=department_id)
        if credential.id not in {c.id for c in enabled}:
            raise not_found
    elif caller is None or credential.owner_member_id != caller:
        raise not_found
    found = await prepare_for_login(
        db,
        tenant_id=principal.tenant_id,
        target=LoginTarget("credential", credential.id),
        event_source=event_source,
        event_type=event_type,
        key=key,
        owner=caller,
    )
    if isinstance(found, Question):
        # As above: no connection is held while the far system is asked.
        await db.commit()
        found = await ask(found)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this setting has no options to list")
    return TriggerSettingOptionsDTO(
        options=[TriggerSettingOptionDTO(value=v, label=label or v) for v, label in found.options],
        available=found.available,
        truncated=found.truncated,
    )


async def _authorize_trigger_write(
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
    department_id: uuid.UUID | None,
    not_found: HTTPException,
) -> None:
    """May this caller change a trigger of an agent in `department_id`?
    `trigger:manage` for that department -- tenant-wide, or the owner's seat in
    this personal department (`authorize_in_department`); and in a personal
    department only the owner (`refuse_personal_agent_write`)."""
    await authorize_in_department(
        request, db, principal, perm(TRIGGER, MANAGE), department_id, not_found=not_found
    )
    await refuse_personal_agent_write(db, principal, department_id, not_found=not_found)


async def _refuse_foreign_personal_trigger(
    request: Request, db: DbSession, principal: CurrentPrincipal, trigger: m.Trigger
) -> None:
    """A trigger is part of its agent: changed by whoever may change that
    agent's triggers (`_authorize_trigger_write`)."""
    agent = await db.get(m.Agent, trigger.agent_id)
    await _authorize_trigger_write(
        request,
        db,
        principal,
        agent.department_id if agent is not None else None,
        HTTPException(status.HTTP_404_NOT_FOUND, "trigger not found"),
    )


@router.post(
    "/agents/{agent_id}/triggers",
    response_model=TriggerDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_departmental(perm(TRIGGER, MANAGE)))],
)
async def create_agent_trigger(
    agent_id: uuid.UUID,
    body: CreateTriggerRequest,
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
) -> TriggerDTO:
    agent = await db.get(m.Agent, agent_id)
    not_found = HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    if agent is None or agent.deleted_at is not None:
        raise not_found
    await _authorize_trigger_write(request, db, principal, agent.department_id, not_found)
    caller = await _caller_member_id(db, principal)
    named = (
        body.event_target_credential_id is not None
        or body.event_target_oauth_connection_id is not None
    )
    target: LoginTarget | None = None
    try:
        if body.kind == "event" and not named and body.event_source and body.event_type:
            # A polled event listens on the agent's fixed login for its tools.
            target = await polled_event_target(
                db,
                agent_id=agent_id,
                event_source=body.event_source,
                event_type=body.event_type,
                creator=caller,
            )
        trigger = await create_trigger(
            db,
            tenant_id=principal.tenant_id,
            agent_id=agent_id,
            kind=body.kind,
            task_text=body.task_text,
            cron_expression=body.cron_expression,
            timezone=body.timezone,
            event_source=body.event_source,
            event_type=body.event_type,
            created_by_member_id=caller,
            acts_for_creator=body.acts_for_creator,
            carries_messages=body.carries_messages,
            event_target_credential_id=body.event_target_credential_id,
            event_target_oauth_connection_id=body.event_target_oauth_connection_id,
            event_target=target,
            event_config=body.event_config,
            name=body.name,
            precondition=body.precondition,
        )
    except InvalidTriggerConfig as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    # The manual-trigger-only guard is NOT called here: it lives inside
    # `create_trigger` itself, the one funnel every trigger creation shares
    # (this route and the Copilot's `trigger.create` operation). This route
    # only maps its exception onto the HTTP status, exactly as it does for
    # InvalidTriggerConfig. A raised HTTPException propagates out to
    # tenant_session's rollback-on-exception, so the rejected trigger the
    # service flushed before checking never reaches the database.
    except SubscriptionModelNotManualOnly as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    return await _to_dto(db, trigger, caller)


@router.get(
    "/agents/{agent_id}/triggers",
    response_model=list[TriggerDTO],
    dependencies=[Depends(require_departmental(perm(TRIGGER, VIEW)))],
)
async def list_agent_triggers(
    agent_id: uuid.UUID, request: Request, db: DbSession, principal: CurrentPrincipal
) -> list[TriggerDTO]:
    # `trigger:view` for this agent's department (tenant-wide, or the owner's
    # seat). A trigger's task text is the agent's content: a personal agent's
    # triggers are its owner's alone, and anybody else gets the 404 a missing
    # agent would.
    agent = await db.get(m.Agent, agent_id)
    department_id = agent.department_id if agent is not None else None
    not_found = HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    await authorize_in_department(
        request, db, principal, perm(TRIGGER, VIEW), department_id, not_found=not_found
    )
    await refuse_personal_agent_content(db, principal, department_id, not_found=not_found)
    rows = list(await list_triggers_for_agent(db, agent_id=agent_id))
    names = await _owner_names(db, rows)
    flagged = await _needs_confirmation(db, rows, await _caller_member_id(db, principal))
    cursors = await _poll_statuses(db, rows)
    owned = await _owned_agents(db, rows)
    return [
        _dto_with(t, names, needs_confirmation=flagged, cursors=cursors, owned=owned) for t in rows
    ]


@router.patch(
    "/triggers/{trigger_id}",
    response_model=TriggerDTO,
    dependencies=[Depends(require_departmental(perm(TRIGGER, MANAGE)))],
)
async def update_agent_trigger(
    trigger_id: uuid.UUID,
    body: UpdateTriggerRequest,
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
) -> TriggerDTO:
    trigger = await get_trigger(db, trigger_id=trigger_id)
    if trigger is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "trigger not found")
    await _refuse_foreign_personal_trigger(request, db, principal, trigger)
    if body.enabled is True:
        # Like creating one: an archived agent gets no live trigger (the next
        # fire would only turn it off again). Restoring the agent comes first.
        agent = await db.get(m.Agent, trigger.agent_id)
        if agent is None or agent.deleted_at is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "the agent is deleted; restore it before enabling"
            )
    caller = await _caller_member_id(db, principal)
    owner = trigger.created_by_member_id
    # Ruling FR-C1: decided before the save changes anything.
    trigger_agent = await db.get(m.Agent, trigger.agent_id)
    held = None if trigger_agent is None else await trigger_held(db, trigger, trigger_agent)
    may_stamp = trigger_agent is not None and await save_may_stamp(db, trigger_agent, held=held)
    if body.acts_for_creator is True and owner is not None and caller != owner:
        # Letting a trigger borrow the creator's account is the creator's
        # decision alone.
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "only the trigger's creator can let it act for them"
        )
    if owner is None:
        # Re-saving a schedule made before triggers recorded a creator.
        trigger.created_by_member_id = caller
    elif caller != owner and await _changes_what_runs(db, trigger, body):
        # Whoever changes what a trigger does becomes the person it acts for,
        # so an edit can never run under the previous owner's account.
        trigger.created_by_member_id = caller
        trigger.acts_for_creator = False
    if body.acts_for_creator is not None:
        trigger.acts_for_creator = (
            body.acts_for_creator and trigger.created_by_member_id is not None
        )
    try:
        updated = await update_trigger(
            db,
            trigger,
            task_text=body.task_text,
            enabled=body.enabled,
            cron_expression=body.cron_expression,
            timezone=body.timezone,
            event_config=body.event_config,
            event_target_credential_id=body.event_target_credential_id,
            event_target_oauth_connection_id=body.event_target_oauth_connection_id,
            name=body.name,
            precondition=body.precondition,
            carries_messages=body.carries_messages,
        )
    except InvalidTriggerConfig as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    if caller is not None and updated.created_by_member_id == caller:
        if may_stamp:
            # Its creator saved it: they confirm the agent as it is now -- in
            # a department with an owner only a confirmation that held before
            # (`save_may_stamp`); the card confirms the rest.
            await stamp_trigger(db, updated, confirmed_by=caller)
        elif held is None or owner != caller:
            # Not stamped, and the stamp it carries was not the caller's own
            # confirmation (another creator's, or nobody's): it must not
            # count as theirs now that the trigger is.
            clear_trigger_stamp(updated)
        await db.flush()
    # The guard only matters when this update is turning the trigger ON
    # (`body.enabled is True`, whether that flips a disabled row or
    # re-affirms an already-enabled one). Disabling it (`enabled=False`), or
    # leaving `enabled` unset entirely -- which never touches the column,
    # whatever its current value -- can never newly violate anything the row
    # doesn't already satisfy, so those cases skip the guard call outright
    # rather than relying on it to be a no-op. Checked after the flush above
    # (mirroring create_agent_trigger) so a fresh enable is visible to the
    # guard's own-agent lookup; a raised HTTPException propagates out to
    # tenant_session's rollback-on-exception, so a rejected enable is never
    # committed.
    if body.enabled is True:
        # `get_trigger` serves agent triggers only (ck_trigger_target).
        assert updated.agent_id is not None
        agent = await db.get(m.Agent, updated.agent_id)
        model_config_id = agent.model_config_id if agent is not None else None
        try:
            await assert_manual_only_compatible(
                db, agent_id=updated.agent_id, model_config_id=model_config_id
            )
        except SubscriptionModelNotManualOnly as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    return await _to_dto(db, updated, caller)


@router.delete(
    "/triggers/{trigger_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_departmental(perm(TRIGGER, MANAGE)))],
)
async def delete_agent_trigger(
    trigger_id: uuid.UUID, request: Request, db: DbSession, principal: CurrentPrincipal
) -> None:
    trigger = await get_trigger(db, trigger_id=trigger_id)
    if trigger is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "trigger not found")
    await _refuse_foreign_personal_trigger(request, db, principal, trigger)
    await delete_trigger(db, trigger)
