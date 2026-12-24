"""Flow triggers: the one start every trigger with a `flow_id` goes through.

A schedule, a webhook, a capa event or a finished agent or flow run starts a
flow with `start_flow_from_trigger`. It starts the flow's current published
version as the member who created the trigger, so its agent stages act with
that member's reach, checked again at every fire, never with a token's.

Start data (`Trigger.event_config["startData"]`, optional)::

    {
        "map":   {"kunde": "$.event.from"},   # start field <- path into the event
        "fixed": {"quelle": "mail"},          # start field <- a fixed JSON value
    }

The run's start data is the event itself under `event` (`{{event.x}}`,
`$.event.x`), then each `fixed` value, then each `map` field whose path
resolves in the event (`$.event.a.b` or `event.a.b`; nothing outside `event`
is readable). A mapped field whose path the event lacks keeps its fixed
value, if it has one, and is left out otherwise. A field the engine owns
(`stages`, every `__` key) or `event` itself is never set by either.
`start_data_refusal` says why a mapping is malformed; a malformed one is
ignored at fire time, so a stored mistake never stops the event arriving.

At most `MAX_FIXED_VALUES` fixed values, and the whole start context at most
`MAX_START_DATA_BYTES` JSON-encoded (else `START_DATA_TOO_LARGE`).

Exactly-once: a start with a `key` records it as `FlowRun.trigger_key`,
unique per tenant. The key is checked first, then the run is inserted in a
SAVEPOINT, so a race with another fire of the same key ends as `DUPLICATE`
without touching the caller's transaction. No key never dedupes.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth.principal import Principal
from oc8.collab.flow_context import (
    ENGINE_KEYS,
    EVENT_FIELDS_KEY,
    FLOW_ASKER_KEY,
    TRIGGER_DEPTH_KEY,
    TRIGGER_ID_KEY,
    read_path,
)
from oc8.collab.flow_context import (
    EVENT_KEY as FLOW_EVENT_KEY,
)
from oc8.collab.flow_engine import CANCELLABLE, FlowError, start_flow_run
from oc8.collab.flow_spec import parse_flow_spec
from oc8.collab.flow_validation import AGENT_NOT_STARTABLE, validate_flow_spec
from oc8.data_rights.asker import ASKER_KEY, UNIDENTIFIED, Asker, asker_stamp
from oc8.data_rights.touched import FLOW_AREAS_KEY, NO_MARK, OUTSIDE_WORDS, Mark
from oc8.models.triggers import START_DATA_KEY
from oc8.tenants.activity import TenantInactive, tenant_may_run

logger = logging.getLogger(__name__)

#: `event_config` keys of the core finished-events: the agent or flow whose
#: finished runs a trigger listens to (indexed by migration 0180).
SOURCE_AGENT_KEY = "source_agent_id"
SOURCE_FLOW_KEY = "source_flow_id"
#: The start-data key the event arrives under (`flow_context.EVENT_KEY`).
EVENT_KEY = FLOW_EVENT_KEY

#: At most this many runs a trigger started may be open (running or
#: suspended) at once; a fire above it is skipped.
MAX_OPEN_RUNS = 5
#: The deepest chain of finished-triggers a start may be part of: a run a
#: schedule, webhook or capa event starts is depth 0, one a finished run of
#: depth d starts is d + 1.
MAX_TRIGGER_DEPTH = 5
#: At most this many fixed start values a mapping may set.
MAX_FIXED_VALUES = 20
#: The largest start context (JSON-encoded, the event included) a fire may
#: start a run with; a bigger event is skipped rather than stored.
MAX_START_DATA_BYTES = 64 * 1024

# Why a fire started nothing (`Skip.reason`, and `Trigger.last_skip_reason`
# for every one but DUPLICATE).
FLOW_MISSING = "flow_missing"
FLOW_ARCHIVED = "flow_archived"
FLOW_NOT_PUBLISHED = "flow_not_published"
FLOW_NOT_STARTABLE = "flow_not_startable"
CREATOR_GONE = "creator_gone"
CREATOR_TOKEN_ONLY = "creator_token_only"
CREATOR_REACH_LOST = "creator_reach_lost"
#: The creator no longer manages the triggers of flows in the flow's owning
#: department (`authz.flow_access.may_manage_flow_triggers`): their seat's
#: `flow_manage` toggle went, or the flow moved to another department.
CREATOR_FLOW_RIGHTS_LOST = "creator_flow_rights_lost"
#: The creator may no longer read the runs a finished-event listens on
#: (`collab.flow_finished`): the event would hand them what they cannot see.
SOURCE_NOT_VISIBLE = "source_not_visible"
#: A capa event's listening agent is no longer one of the agents the flow's
#: published version runs: it would hear for a flow it is not part of.
LISTENER_NOT_IN_FLOW = "listener_not_in_flow"
TOO_MANY_OPEN_RUNS = "too_many_open_runs"
#: One of the flow's stage agents is paused (by a person or its budget): the
#: flow cannot run now, but will once it resumes. The event is skipped; the
#: trigger stays on and nobody is told.
AGENT_PAUSED = "agent_paused"
TOO_DEEP = "trigger_depth_exceeded"
START_DATA_TOO_LARGE = "start_data_too_large"
#: Not written to the trigger either: it is off (perhaps paused for a reason
#: its `last_skip_reason` still shows) or gone.
TRIGGER_DISABLED = "trigger_disabled"
#: The key already started a run: not news, so not recorded on the trigger.
DUPLICATE = "duplicate"

#: Reasons that pause the trigger (switch it off) and tell the creator and
#: the flow's managers: no later fire can succeed until a person acts.
PAUSING: frozenset[str] = frozenset(
    {
        CREATOR_GONE,
        CREATOR_TOKEN_ONLY,
        CREATOR_REACH_LOST,
        CREATOR_FLOW_RIGHTS_LOST,
        SOURCE_NOT_VISIBLE,
        LISTENER_NOT_IN_FLOW,
    }
)

TRIGGER_PAUSED_KIND: Final = "trigger.paused"

#: The token role of the principal a fire checks the flow with: there is no
#: token behind a trigger, and an unknown role holds nothing (fail closed).
_NO_TOKEN_ROLE = ""


@dataclass(frozen=True)
class Skip:
    """A fire that started no run, and why (one of the reasons above)."""

    reason: str


# ------------------------------------------------------------------ start data


def _event_path(path: str) -> bool:
    cleaned = path[2:] if path.startswith("$.") else path
    return cleaned == EVENT_KEY or cleaned.startswith(f"{EVENT_KEY}.")


def _settable(field: str) -> bool:
    return field != EVENT_KEY and field not in ENGINE_KEYS and not field.startswith("__")


def start_data_refusal(value: Any) -> str | None:
    """Why `value` is not a start-data mapping (module docstring); None when
    it is one, or is absent."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        return "start data must be an object with 'map' and 'fixed'"
    unknown = sorted(set(value) - {"map", "fixed"})
    if unknown:
        return f"start data takes no {unknown[0]!r}"
    mapped = value.get("map", {})
    fixed = value.get("fixed", {})
    if not isinstance(mapped, Mapping) or not isinstance(fixed, Mapping):
        return "'map' and 'fixed' must be objects"
    if len(fixed) > MAX_FIXED_VALUES:
        return f"at most {MAX_FIXED_VALUES} fixed start values"
    for field in (*mapped, *fixed):
        if not isinstance(field, str) or not _settable(field):
            return f"start field {field!r} is reserved"
    for field, path in mapped.items():
        if not isinstance(path, str) or not _event_path(path):
            return f"start field {field!r} must read a path in the event ($.event...)"
    return None


def build_start_data(
    event_config: Mapping[str, Any] | None, payload: Any
) -> tuple[dict[str, Any], list[str]]:
    """The start data of a fire carrying `payload` (module docstring), and
    the fields whose value came from the event. Read field by field: a
    malformed entry is left out, never the event."""
    fields: dict[str, Any] = {}
    from_event: list[str] = []
    mapping = (event_config or {}).get(START_DATA_KEY)
    if isinstance(mapping, Mapping):
        fixed = mapping.get("fixed")
        if isinstance(fixed, Mapping):
            # Capped: a stored mapping past the limit sets its first ones only.
            for field, value in list(fixed.items())[:MAX_FIXED_VALUES]:
                if isinstance(field, str) and _settable(field):
                    fields[field] = value
        mapped = mapping.get("map")
        if isinstance(mapped, Mapping):
            event_only = {EVENT_KEY: payload}
            for field, path in mapped.items():
                if not (isinstance(field, str) and _settable(field)):
                    continue
                if not (isinstance(path, str) and _event_path(path)):
                    continue
                value = read_path(event_only, path)
                if value is not None:
                    fields[field] = value
                    from_event.append(field)
    return {**fields, EVENT_KEY: payload}, from_event


def normalised_event(payload: Any) -> Any:
    """The event a start carries: an absent or empty one (no payload, a JSON
    `null`, an empty body or string) is `{}`, so `{{event.x}}` and `$.event.x`
    read nothing rather than fail on a scalar."""
    if payload is None or payload == "" or payload == b"":
        return {}
    return payload


# ------------------------------------------------------------------ the start


async def _key_taken(db: AsyncSession, tenant_id: uuid.UUID, key: str) -> bool:
    return (
        await db.scalar(
            select(m.FlowRun.id)
            .where(m.FlowRun.tenant_id == tenant_id, m.FlowRun.trigger_key == key)
            .limit(1)
        )
    ) is not None


async def _open_runs(db: AsyncSession, tenant_id: uuid.UUID, trigger_id: uuid.UUID) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(m.FlowRun)
            .where(
                m.FlowRun.tenant_id == tenant_id,
                m.FlowRun.started_by_trigger_id == trigger_id,
                m.FlowRun.status.in_(CANCELLABLE),
            )
        )
        or 0
    )


async def _creator_refusal(
    db: AsyncSession,
    trigger: m.Trigger,
    version: m.FlowVersion,
    *,
    paused: frozenset[uuid.UUID] = frozenset(),
) -> tuple[str, m.OrgMember | None]:
    """Why the trigger's creator may not start `version` now (`""` when they
    may), and the creator's live row. Checked on the creator's stored role
    only: no token stands behind a fire.

    On purpose the stricter publish-time check (`validate_flow_spec`: the
    spec parsed as for publishing, its departments, agents and handoff
    types), not only the start route's department and agent checks: nobody
    watches a fire, so a flow that would no longer publish does not start
    unattended."""
    if trigger.created_by_member_id is None:
        return CREATOR_GONE, None
    member = await db.get(m.OrgMember, trigger.created_by_member_id, populate_existing=True)
    if member is None or member.deleted_at is not None or member.tenant_id != trigger.tenant_id:
        return CREATOR_GONE, None
    if member.role_id is None:
        return CREATOR_TOKEN_ONLY, member
    if not await creator_manages_flow_triggers(db, member, version.department_id):
        return CREATOR_FLOW_RIGHTS_LOST, member
    principal = Principal(subject=member.subject, tenant_id=trigger.tenant_id, role=_NO_TOKEN_ROLE)
    issues = [
        issue
        for issue in await validate_flow_spec(db, version.spec, principal=principal, member=member)
        # A paused agent starts for nobody: no lost reach, only a wait
        # (`AGENT_PAUSED`), judged again once it resumes.
        if not (issue.code == AGENT_NOT_STARTABLE and _ref_id(issue.ref) in paused)
    ]
    if any(issue.code == AGENT_NOT_STARTABLE for issue in issues):
        return CREATOR_REACH_LOST, member
    if issues:
        return FLOW_NOT_STARTABLE, member
    return "", member


async def creator_manages_flow_triggers(
    db: AsyncSession, member: m.OrgMember, department_id: uuid.UUID | None
) -> bool:
    """Whether `member` still manages the triggers of flows owned by
    `department_id` (a flow's current version's), as the trigger routes judge it: tenant-wide
    `flow:manage` + `trigger:manage`, or the `flow_manage` toggle on a seat
    there. On the stored role only, as every other check of a fire."""
    from oc8.authz.authority import authority_for_member
    from oc8.authz.flow_access import may_manage_flow_triggers
    from oc8.authz.scope import scope_for_member

    authority = await authority_for_member(db, member, token_role=_NO_TOKEN_ROLE)
    scope = await scope_for_member(db, member, token_role=_NO_TOKEN_ROLE)
    return may_manage_flow_triggers(authority, scope, department_id)


def _ref_id(ref: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(ref))
    except ValueError:
        return None


async def flow_managers(
    db: AsyncSession, tenant_id: uuid.UUID, department_id: uuid.UUID | None
) -> list[uuid.UUID]:
    """Who manages a flow owned by `department_id` -- whom to tell, never who
    may act: the live members holding `flow:manage` tenant-wide, then the live
    members whose live seat in `department_id` has the `flow_manage` toggle on.
    A flow with no owner has only the former. Two queries, whatever the
    number of members.

    Tenant-wide is resolved as `authz.authority` resolves it, in SQL: an
    assigned built-in human role whose code grants `flow:manage`, or -- without
    an assigned role -- the role of the last token the member was seen with
    (`OrgMember.last_token_role`). A tenant-defined role never counts:
    `flow:manage` is NEVER_DELEGATABLE, so the resolve-time intersection drops
    it from any such role."""
    from oc8.authz.permissions import BUILTIN_ROLE_PERMISSIONS, FLOW, MANAGE, perm

    wanted = perm(FLOW, MANAGE)
    holding = sorted(
        name for name, granted in BUILTIN_ROLE_PERMISSIONS.items() if wanted in granted
    )
    tenant_wide = (
        await db.execute(
            select(m.OrgMember.id)
            .outerjoin(
                m.Role,
                (m.Role.id == m.OrgMember.role_id) & (m.Role.tenant_id == m.OrgMember.tenant_id),
            )
            .where(
                m.OrgMember.tenant_id == tenant_id,
                m.OrgMember.deleted_at.is_(None),
                or_(
                    and_(
                        m.OrgMember.role_id.is_not(None),
                        m.Role.builtin.is_(True),
                        m.Role.deleted_at.is_(None),
                        m.Role.kind == "human",
                        m.Role.name.in_(holding),
                    ),
                    and_(
                        m.OrgMember.role_id.is_(None),
                        m.OrgMember.last_token_role.in_(holding),
                    ),
                ),
            )
            .order_by(m.OrgMember.id)
        )
    ).scalars()
    out: list[uuid.UUID] = list(tenant_wide)
    if department_id is not None:
        seated = (
            await db.execute(
                select(m.OrgMemberDepartment.member_id)
                .join(m.OrgMember, m.OrgMember.id == m.OrgMemberDepartment.member_id)
                .join(m.Department, m.Department.id == m.OrgMemberDepartment.department_id)
                .where(
                    m.OrgMemberDepartment.tenant_id == tenant_id,
                    m.OrgMemberDepartment.department_id == department_id,
                    m.OrgMemberDepartment.flow_manage.is_(True),
                    m.OrgMemberDepartment.revoked_at.is_(None),
                    m.OrgMember.tenant_id == tenant_id,
                    m.OrgMember.deleted_at.is_(None),
                    m.Department.deleted_at.is_(None),
                )
                .order_by(m.OrgMemberDepartment.member_id)
            )
        ).scalars()
        known = set(out)
        out.extend(member_id for member_id in seated if member_id not in known)
    return out


_PAUSE_WHY: dict[str, tuple[str, str]] = {
    CREATOR_GONE: (
        "The person who set it up is no longer a member.",
        "Die Person, die ihn eingerichtet hat, ist kein Mitglied mehr.",
    ),
    CREATOR_TOKEN_ONLY: (
        "The person who set it up has no assigned role, so it cannot act for them.",
        "Die Person, die ihn eingerichtet hat, hat keine zugewiesene Rolle; "
        "er kann nicht für sie handeln.",
    ),
    CREATOR_REACH_LOST: (
        "The person who set it up may no longer start every agent of the flow.",
        "Die Person, die ihn eingerichtet hat, darf nicht mehr jeden Agenten des Flows starten.",
    ),
    CREATOR_FLOW_RIGHTS_LOST: (
        "The person who set it up may no longer manage this flow's triggers in its department.",
        "Die Person, die ihn eingerichtet hat, darf die Auslöser dieses Flows in seiner "
        "Abteilung nicht mehr verwalten.",
    ),
    SOURCE_NOT_VISIBLE: (
        "The person who set it up may no longer see the runs it listens to.",
        "Die Person, die ihn eingerichtet hat, darf die Läufe nicht mehr sehen, auf die er hört.",
    ),
    LISTENER_NOT_IN_FLOW: (
        "The agent it listens through is no longer part of the flow.",
        "Der Agent, über den er zuhört, gehört nicht mehr zum Flow.",
    ),
}


def pause_why(reason: str) -> str | None:
    """Why `reason` pauses a trigger, in English; None for any other."""
    why = _PAUSE_WHY.get(reason)
    return why[0] if why else None


def listener_left_flow(trigger: m.Trigger, version: m.FlowVersion) -> bool:
    """Whether a capa event's listening agent is no longer one of the
    agents `version` runs."""
    from oc8.modelrouter.subscription_guard import spec_agent_ids

    return (
        trigger.kind == "event"
        and trigger.agent_id is not None
        and trigger.agent_id not in spec_agent_ids(version.spec)
    )


async def start_refusal(db: AsyncSession, trigger: m.Trigger) -> str | None:
    """Why the trigger could not start its flow now, as a fire would judge
    it (a reason of this module), checked before switching it on; None when
    it could: the flow live and published, its listener still part of it,
    and its creator able to start the published version."""
    flow = await db.get(m.Flow, trigger.flow_id) if trigger.flow_id is not None else None
    if flow is None or flow.tenant_id != trigger.tenant_id:
        return FLOW_MISSING
    if flow.archived_at is not None:
        return FLOW_ARCHIVED
    version = (
        await db.get(m.FlowVersion, flow.current_version_id)
        if flow.current_version_id is not None
        else None
    )
    if version is None:
        return FLOW_NOT_PUBLISHED
    if listener_left_flow(trigger, version):
        return LISTENER_NOT_IN_FLOW
    # A paused agent is no refusal: switched on, the trigger waits for it.
    refusal, _creator = await _creator_refusal(
        db, trigger, version, paused=await _paused_stage_agents(db, version)
    )
    return refusal or None


async def _paused_stage_agents(db: AsyncSession, version: m.FlowVersion) -> frozenset[uuid.UUID]:
    """The agents the version runs that are paused (`agents.pause.is_paused`)."""
    from oc8.agents.pause import paused_agent_ids
    from oc8.modelrouter.subscription_guard import spec_agent_ids

    return frozenset(await paused_agent_ids(db, spec_agent_ids(version.spec)))


async def _pause(
    db: AsyncSession, trigger: m.Trigger, flow: m.Flow, reason: str, creator: m.OrgMember | None
) -> None:
    """Switch the trigger off and tell its creator (while a member) and the
    flow's managers (`flow_managers`, by the flow's owning department) --
    only as it goes from on to off, so a repeat fire never tells anyone
    twice. The notice is written in a SAVEPOINT: a failure to tell is logged
    and never undoes the pause."""
    from oc8.authz.flow_access import flow_department
    from oc8.notifications.service import notify

    if not trigger.enabled:
        return
    trigger.enabled = False
    logger.info("flow trigger %s paused: %s", trigger.id, reason)
    try:
        async with db.begin_nested():
            recipients = await flow_managers(db, trigger.tenant_id, await flow_department(db, flow))
            if creator is not None and creator.id not in recipients:
                recipients.insert(0, creator.id)
            await notify(
                db,
                tenant_id=trigger.tenant_id,
                member_ids=recipients,
                kind=TRIGGER_PAUSED_KIND,
                subject_id=trigger.id,
                title=(
                    f"Trigger of flow '{flow.name}' paused",
                    f"Auslöser von Flow '{flow.name}' pausiert",
                ),
                body=_PAUSE_WHY[reason],
                link=f"/flows/{flow.id}/edit",
            )
    except Exception:
        logger.warning("flow trigger %s: could not notify about the pause", trigger.id)


async def _skip(
    db: AsyncSession,
    trigger: m.Trigger,
    reason: str,
    *,
    flow: m.Flow | None = None,
    creator: m.OrgMember | None = None,
) -> Skip:
    trigger.last_skip_reason = reason
    if reason in PAUSING and flow is not None:
        await _pause(db, trigger, flow, reason, creator)
    await db.flush()
    logger.info("flow trigger %s skipped: %s", trigger.id, reason)
    return Skip(reason)


async def pause_triggers_without_flow_rights(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    member_id: uuid.UUID | None = None,
    flow_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """`_pause_unmanaged`, isolated from the caller's action: it runs in a
    SAVEPOINT, and any failure is logged and rolled back to it, so an
    administrator's seat, role, member or publish change never fails for
    it. A trigger it could not pause (failed, or its row locked by a fire)
    is caught by its next fire, which re-checks the creator itself."""
    if member_id is None and flow_id is None:
        raise ValueError("name a member or a flow")
    try:
        async with db.begin_nested():
            return await _pause_unmanaged(db, tenant_id, member_id=member_id, flow_id=flow_id)
    except Exception:
        logger.warning(
            "could not pause the flow triggers of member %s / flow %s; their next fire will",
            member_id,
            flow_id,
            exc_info=True,
        )
        return []


async def _pause_unmanaged(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    member_id: uuid.UUID | None = None,
    flow_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """Pause, now, the enabled flow triggers -- of `member_id` as creator, or
    of `flow_id` -- whose creator no longer manages the triggers of the
    flow's owning department, rather than wait for their next fire: called
    in the transaction that switches a seat's `flow_manage` off, revokes a
    seat, removes a member or moves a flow to another department. Each is
    paused as its fire would pause it (`_skip`: the reason recorded, the
    notice sent once): `creator_gone` for a removed creator,
    `creator_flow_rights_lost` otherwise. Anything else a fire would refuse
    (an archived flow, lost reach, and a creator cleared to no role, whom
    the fire pauses as `CREATOR_TOKEN_ONLY`) is left to the fire. A trigger
    whose row a fire holds is skipped (`skip_locked`): that fire judges it.
    Returns the ids paused."""
    query = select(m.Trigger).where(
        m.Trigger.tenant_id == tenant_id,
        m.Trigger.flow_id.is_not(None),
        m.Trigger.chat_session_id.is_(None),
        m.Trigger.enabled.is_(True),
    )
    if member_id is not None:
        query = query.where(m.Trigger.created_by_member_id == member_id)
    if flow_id is not None:
        query = query.where(m.Trigger.flow_id == flow_id)
    locked = query.order_by(m.Trigger.id).with_for_update(skip_locked=True)
    triggers = (await db.execute(locked)).scalars().all()
    paused: list[uuid.UUID] = []
    for trigger in triggers:
        flow = await db.get(m.Flow, trigger.flow_id)
        if flow is None or flow.archived_at is not None or flow.current_version_id is None:
            continue
        version = await db.get(m.FlowVersion, flow.current_version_id)
        if version is None:
            continue
        creator = (
            await db.get(m.OrgMember, trigger.created_by_member_id, populate_existing=True)
            if trigger.created_by_member_id is not None
            else None
        )
        if creator is None or creator.deleted_at is not None or creator.tenant_id != tenant_id:
            reason, creator = CREATOR_GONE, None
        elif creator.role_id is None:
            continue
        elif not await creator_manages_flow_triggers(db, creator, version.department_id):
            reason = CREATOR_FLOW_RIGHTS_LOST
        else:
            continue
        await _skip(db, trigger, reason, flow=flow, creator=creator)
        paused.append(trigger.id)
    return paused


async def skip_fire(db: AsyncSession, trigger: m.Trigger, reason: str) -> Skip:
    """Skip this one fire for `reason`, recorded on the trigger, which stays
    on and tells nobody: a check made before the start (`flow_finished`)
    that refuses this event, not the trigger."""
    return await _skip(db, trigger, reason)


async def pause_trigger(
    db: AsyncSession, trigger: m.Trigger, reason: str, creator: m.OrgMember | None
) -> Skip:
    """Skip a fire for `reason` (one of `PAUSING`) and pause the trigger,
    telling its creator and the flow's managers once, as a start refused for
    its creator does. For a check made before the start (`flow_finished`);
    the caller holds the trigger's row lock."""
    if reason not in PAUSING:
        raise ValueError(f"{reason!r} does not pause a trigger")
    flow = await db.get(m.Flow, trigger.flow_id) if trigger.flow_id is not None else None
    if flow is None or flow.tenant_id != trigger.tenant_id:
        return await _skip(db, trigger, FLOW_MISSING)
    return await _skip(db, trigger, reason, flow=flow, creator=creator)


async def start_flow_from_trigger(
    db: AsyncSession,
    trigger: m.Trigger,
    payload: Any,
    key: str | None,
    depth: int = 0,
    *,
    asker: Asker = UNIDENTIFIED,
    mark: Mark = NO_MARK,
) -> m.FlowRun | Skip:
    """Start the trigger's flow for one event carrying `payload`, or say why
    not. `key` makes the start exactly-once (None: never deduped); `depth`
    is the new run's place in a chain of finished-triggers. `asker` is who is
    behind the event, whom everything the flow starts answers to
    (`data_rights.asker`): a caller that knows of nobody must say `AUTOMATIC`.
    `mark` is what the payload holds of data runs read (`data_rights.touched`);
    that somebody outside may have written it goes by `asker`.

    Never commits. The trigger's row is locked for the caller's transaction,
    so fires of one trigger are counted against its cap one at a time. The
    run starts as the trigger's creator; a creator who left, holds a role
    only through a token, or lost the reach to start the flow's agents
    pauses the trigger (`PAUSING`). Raises `TenantInactive` when the
    organisation may not run, as the agent intake does."""
    if trigger.flow_id is None:
        raise ValueError(f"trigger {trigger.id} starts no flow")
    if not await tenant_may_run(trigger.tenant_id):
        raise TenantInactive(trigger.tenant_id)
    # Serialise this trigger's fires, and read the row as it is under the
    # lock: a fire that waited may find it paused or edited by the one before.
    locked = await db.get(m.Trigger, trigger.id, with_for_update=True, populate_existing=True)
    if locked is None or not locked.enabled:
        return Skip(TRIGGER_DISABLED)
    trigger = locked
    if trigger.flow_id is None:
        raise ValueError(f"trigger {trigger.id} starts no flow")
    if depth > MAX_TRIGGER_DEPTH:
        return await _skip(db, trigger, TOO_DEEP)
    if key is not None and await _key_taken(db, trigger.tenant_id, key):
        return Skip(DUPLICATE)
    flow = await db.get(m.Flow, trigger.flow_id)
    if flow is None or flow.tenant_id != trigger.tenant_id:
        return await _skip(db, trigger, FLOW_MISSING)
    if flow.archived_at is not None:
        return await _skip(db, trigger, FLOW_ARCHIVED)
    version = (
        await db.get(m.FlowVersion, flow.current_version_id)
        if flow.current_version_id is not None
        else None
    )
    if version is None:
        return await _skip(db, trigger, FLOW_NOT_PUBLISHED)
    if listener_left_flow(trigger, version):
        creator_row = (
            await db.get(m.OrgMember, trigger.created_by_member_id)
            if trigger.created_by_member_id is not None
            else None
        )
        live = creator_row if creator_row is not None and creator_row.deleted_at is None else None
        return await _skip(db, trigger, LISTENER_NOT_IN_FLOW, flow=flow, creator=live)
    paused = await _paused_stage_agents(db, version)
    refusal, creator = await _creator_refusal(db, trigger, version, paused=paused)
    if refusal:
        return await _skip(db, trigger, refusal, flow=flow, creator=creator)
    if paused:
        # Temporary, and nothing else stands in the way: skip this event,
        # but never pause the trigger or tell anyone.
        return await _skip(db, trigger, AGENT_PAUSED)
    assert creator is not None
    if await _open_runs(db, trigger.tenant_id, trigger.id) >= MAX_OPEN_RUNS:
        return await _skip(db, trigger, TOO_MANY_OPEN_RUNS)

    context, from_event = build_start_data(trigger.event_config, normalised_event(payload))
    # Fenced wherever a stage writes them (`flow_context.render`).
    context[EVENT_FIELDS_KEY] = from_event
    context[TRIGGER_DEPTH_KEY] = depth
    context[TRIGGER_ID_KEY] = str(trigger.id)
    context[FLOW_ASKER_KEY] = asker_stamp(asker)[ASKER_KEY]
    if asker.kind == "unidentified":
        mark |= Mark(frozenset({OUTSIDE_WORDS}))
    if mark.entries:
        context[FLOW_AREAS_KEY] = mark.stored()
    if len(json.dumps(context, default=str).encode()) > MAX_START_DATA_BYTES:
        return await _skip(db, trigger, START_DATA_TOO_LARGE)
    try:
        async with db.begin_nested():
            run = await start_flow_run(
                db,
                tenant_id=trigger.tenant_id,
                flow_version=version,
                spec=parse_flow_spec(version.spec),
                context=context,
                started_by=creator.id,
                trigger_key=key,
                started_by_trigger_id=trigger.id,
            )
    except IntegrityError as exc:
        if "uq_flow_run_trigger_key" not in str(exc.orig):
            raise
        return Skip(DUPLICATE)
    except FlowError:
        # A stage the engine cannot fire (a handoff type gone since publishing).
        return await _skip(db, trigger, FLOW_NOT_STARTABLE)
    trigger.last_run_at = dt.datetime.now(dt.UTC)
    trigger.last_skip_reason = None
    await db.flush()
    return run
