"""A solution flow part's triggers: what starts the proposed flow.

The flow part may carry `triggers[]`, each in the flow trigger API's own shape
(`POST /flows/{id}/triggers`): `kind` (cron, webhook, event -- or the
shorthand `agent_run.finished` / `flow_run.finished` for a core finished-event),
`name`, `cronExpression` and `timezone`, `eventSource` and `eventType`,
`agentId` (a capa event's listening agent: an id or `new:<key>` of an agent
part the flow runs), `eventConfig` (a capa's settings, or a finished-event's
source -- `source_agent_id` may be `new:<key>` -- and filters) and `startData`.

Checked when proposed with the API's rules (`triggers.service.plan_flow_trigger`,
`start_data_refusal`, `finished_trigger_refusal`, the creator's assigned
role), as far as they can be judged before the flow and its new agents exist;
what names a `new:` agent is checked again once it does. A trigger that fails
refuses only itself: the card lists it as "cannot be created" with the reason,
and the rest of the solution stands.

Every trigger is created switched off -- nothing fires until a person has
switched it on in the editor. A flow's trigger needs a published flow, and a
solution never publishes one, so:

- an edit of a published flow gets its triggers on apply, on the flow as it
  is now -- except a capa event whose listening agent the published version
  does not run yet, which waits as below;
- a new flow keeps its triggers in the draft (resolved, never `new:`), and
  the first publish of that draft from the editor creates them
  (`create_draft_triggers`, `POST /flows` with `copilotDraftId`), once.

Writing a flow's triggers needs what the trigger routes ask
(`flow_access.may_manage_flow_triggers`): `trigger:manage` and `flow:manage`
tenant-wide, or the `flow_manage` seat toggle in the flow's owning
department -- the draft spec's, and for an edit the flow's current one too.
Without it a trigger is skipped and says what it needs.
"""

from __future__ import annotations

import copy
import datetime as dt
import uuid
from collections.abc import Collection, Mapping
from typing import Any, Final

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import Principal
from oc8.authz.authority import Authority, authority_for_member
from oc8.authz.flow_access import flow_department, may_manage_flow_triggers
from oc8.authz.permissions import FLOW, MANAGE, TRIGGER, perm
from oc8.authz.scope import DepartmentScope, scope_for_member
from oc8.collab.flow_finished import (
    AGENT_RUN_FINISHED,
    CORE_SOURCE,
    FINISHED_EVENT_TYPES,
    finished_config_refusal,
    finished_trigger_refusal,
)
from oc8.collab.flow_triggers import SOURCE_AGENT_KEY, start_data_refusal
from oc8.collab.flow_validation import NEW_AGENT_PREFIX
from oc8.ids import uuid_or_none
from oc8.modelrouter.subscription_guard import SubscriptionModelNotManualOnly, spec_agent_ids
from oc8.triggers.service import (
    TRIGGER_NAME_MAX,
    InvalidTriggerConfig,
    create_flow_trigger,
    flow_creator_refusal,
    plan_flow_trigger,
)

#: The most triggers one flow part may carry.
MAX_FLOW_TRIGGERS: Final = 5
KINDS: Final = ("cron", "webhook", "event")
FIELDS: Final = frozenset(
    {
        "name",
        "kind",
        "cronExpression",
        "timezone",
        "eventSource",
        "eventType",
        "agentId",
        "eventConfig",
        "startData",
    }
)
_TEXT_FIELDS: Final = ("name", "cronExpression", "timezone", "eventSource", "eventType", "agentId")
_OBJECT_FIELDS: Final = ("eventConfig", "startData")

#: What applying did with one trigger.
CREATED: Final = "created"
ON_PUBLISH: Final = "on_publish"
REFUSED: Final = "refused"
SKIPPED: Final = "skipped"

#: The key of the draft's waiting triggers, and of the proposal's per-trigger
#: refusals from the proposal's checks.
TRIGGERS_KEY: Final = "triggers"
TRIGGER_REFUSALS_KEY: Final = "flowTriggerRefusals"
_NOT_A_NEW_AGENT = "{ref} must name an agent part of this solution"


def normalized(raw: Mapping[str, Any]) -> dict[str, Any]:
    """A trigger as stored: a copy, the finished-event shorthand spelled out
    as the API's shape (`kind` event on `core`)."""
    trigger = copy.deepcopy(dict(raw))
    if trigger.get("kind") in FINISHED_EVENT_TYPES:
        trigger["eventType"] = trigger["kind"]
        trigger["kind"] = "event"
        trigger.setdefault("eventSource", CORE_SOURCE)
    return trigger


def _new_key(value: object) -> str | None:
    if isinstance(value, str) and value.startswith(NEW_AGENT_PREFIX):
        return value.removeprefix(NEW_AGENT_PREFIX)
    return None


def _config(trigger: Mapping[str, Any]) -> dict[str, Any]:
    config = trigger.get("eventConfig")
    return dict(config) if isinstance(config, Mapping) else {}


def is_finished(trigger: Mapping[str, Any]) -> bool:
    return (
        trigger.get("kind") == "event"
        and trigger.get("eventSource") == CORE_SOURCE
        and trigger.get("eventType") in FINISHED_EVENT_TYPES
    )


def spec_department(spec: Mapping[str, Any]) -> uuid.UUID | None:
    """The owning department a flow spec names (`trigger.from_department_id`),
    as publishing would record it; None when it names none readable."""
    trigger = spec.get("trigger")
    raw = trigger.get("from_department_id") if isinstance(trigger, Mapping) else None
    return uuid_or_none(raw) if isinstance(raw, str) else None


async def part_departments(
    db: AsyncSession,
    spec: Mapping[str, Any],
    flow_id: uuid.UUID | None,
    tenant_id: uuid.UUID,
) -> list[uuid.UUID | None]:
    """The departments a flow part is judged in: the draft spec's owner, and
    for an edit of an existing flow also the department owning it now --
    publishing a move needs management rights in both."""
    departments = [spec_department(spec)]
    if flow_id is not None:
        flow = await db.get(m.Flow, flow_id)
        if flow is not None and flow.tenant_id == tenant_id:
            current = await flow_department(db, flow)
            if current != departments[0]:
                departments.append(current)
    return departments


def missing_permissions(
    authority: Authority,
    scope: DepartmentScope,
    departments: Collection[uuid.UUID | None],
) -> str | None:
    """What writing a flow's trigger in `departments` asks that the caller
    lacks, as the trigger routes ask it (`may_manage_flow_triggers`: both
    rights tenant-wide, or the flow toggle in each department); None when
    they may. Named as the tenant-wide rights, which the card words."""
    if all(may_manage_flow_triggers(authority, scope, d) for d in departments):
        return None
    missing = [
        p for p in (perm(TRIGGER, MANAGE), perm(FLOW, MANAGE)) if p not in authority.tenant_wide
    ]
    return ", ".join(missing) or perm(FLOW, MANAGE)


def needs_message(needs: str) -> str:
    return f"needs someone with {needs}"


async def _flow_events(db: AsyncSession) -> set[tuple[str, str]]:
    """The events a flow's trigger may listen on: the installed capas' and
    core's finished-events (`GET /trigger-events`' catalogue)."""
    from oc8.automation import catalogue

    return {
        (event.source, event.type)
        for event in await catalogue.list_installed_automation_events(db)
        if event.source != CORE_SOURCE or event.type in FINISHED_EVENT_TYPES
    }


def _shape_refusal(trigger: object) -> str | None:
    if not isinstance(trigger, Mapping):
        return "a trigger is an object"
    unknown = sorted(str(k) for k in trigger if k not in FIELDS)
    if unknown:
        return f"'{unknown[0]}' is not a trigger field"
    if trigger.get("kind") not in KINDS:
        return "kind is cron, webhook, event, agent_run.finished or flow_run.finished"
    for name in _TEXT_FIELDS:
        if trigger.get(name) is not None and not isinstance(trigger[name], str):
            return f"'{name}' is a text"
    for name in _OBJECT_FIELDS:
        if trigger.get(name) is not None and not isinstance(trigger[name], Mapping):
            return f"'{name}' is an object"
    if trigger.get("agentId") is not None and trigger["kind"] != "event":
        return "only an event's trigger names a listening agent (agentId)"
    name = trigger.get("name")
    if isinstance(name, str) and len(name.strip()) > TRIGGER_NAME_MAX:
        return f"a name has at most {TRIGGER_NAME_MAX} characters"
    return None


async def trigger_refusal(
    db: AsyncSession,
    trigger: object,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    flow_id: uuid.UUID | None,
    spec: Mapping[str, Any],
    agent_keys: Collection[str],
    events: set[tuple[str, str]] | None = None,
) -> str | None:
    """Why the trigger cannot be created for the flow `spec` (of `flow_id`,
    None for a new flow) with `member_id` as its creator; None when it can,
    as far as it can be told before apply. `agent_keys` are the solution's
    agent parts."""
    refusal = _shape_refusal(trigger)
    if refusal is not None:
        return refusal
    assert isinstance(trigger, Mapping)
    if (refusal := start_data_refusal(trigger.get("startData"))) is not None:
        return refusal
    if (refusal := await flow_creator_refusal(db, member_id)) is not None:
        return refusal
    kind = trigger["kind"]
    source, event_type = trigger.get("eventSource"), trigger.get("eventType")
    if kind == "event" and source and event_type:
        known = events if events is not None else await _flow_events(db)
        if (source, event_type) not in known:
            return (
                "no installed capa offers this event; pick one from "
                "solution_options, section triggers"
            )
    config = _config(trigger)
    listener: uuid.UUID | None = None
    ref = trigger.get("agentId")
    if ref is not None and kind == "event" and source != CORE_SOURCE:
        key = _new_key(ref)
        if key is not None:
            if key not in agent_keys:
                return _NOT_A_NEW_AGENT.format(ref=ref)
            runs = {body.get("agent_id") for body in _agent_bodies(spec)}
            if ref not in runs:
                return "the listening agent must be one of the agents the flow runs"
            # Its login and the event's settings are judged once it exists.
            return None
        listener = uuid_or_none(ref)
        if listener is None:
            return "agentId is an agent's id or new:<key> of an agent part"
    if is_finished(trigger):
        source_ref = config.get(SOURCE_AGENT_KEY)
        key = _new_key(source_ref)
        if key is not None:
            if event_type != AGENT_RUN_FINISHED:
                return "only an agent run's end may name a new agent"
            if key not in agent_keys:
                return _NOT_A_NEW_AGENT.format(ref=source_ref)
            # Whether the creator may read its runs is judged once it exists.
            config[SOURCE_AGENT_KEY] = str(uuid.uuid4())
            return finished_config_refusal(str(event_type), config, flow_id=flow_id)
    try:
        await plan_flow_trigger(
            db,
            tenant_id=tenant_id,
            flow_id=flow_id,
            kind=kind,
            created_by_member_id=member_id,
            cron_expression=trigger.get("cronExpression"),
            timezone=trigger.get("timezone"),
            event_source=source,
            event_type=event_type,
            agent_id=listener,
            event_config=config,
            listeners=spec_agent_ids(spec),
        )
    except InvalidTriggerConfig as exc:
        return str(exc)
    if is_finished(trigger):
        probe = m.Trigger(
            tenant_id=tenant_id,
            flow_id=flow_id,
            kind="event",
            event_source=CORE_SOURCE,
            event_type=event_type,
            event_config=config,
            created_by_member_id=member_id,
        )
        return await finished_trigger_refusal(db, probe)
    return None


def _agent_bodies(spec: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    stages = spec.get("stages")
    bodies = []
    for stage in stages if isinstance(stages, list) else []:
        if isinstance(stage, Mapping):
            for name in ("agent", "for_each"):
                body = stage.get(name)
                if isinstance(body, Mapping):
                    bodies.append(body)
    return bodies


async def check_triggers(
    db: AsyncSession,
    triggers: list[dict[str, Any]],
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    flow_id: uuid.UUID | None,
    spec: Mapping[str, Any],
    agent_keys: Collection[str],
) -> list[str | None]:
    """Each trigger's refusal (`trigger_refusal`), in order."""
    events = await _flow_events(db) if any(t.get("kind") == "event" for t in triggers) else set()
    return [
        await trigger_refusal(
            db,
            trigger,
            tenant_id=tenant_id,
            member_id=member_id,
            flow_id=flow_id,
            spec=spec,
            agent_keys=agent_keys,
            events=events,
        )
        for trigger in triggers
    ]


def resolved(trigger: Mapping[str, Any], created: Mapping[str, uuid.UUID]) -> dict[str, Any] | None:
    """A copy with every `new:<key>` replaced by the created agent's id;
    None when one was not created."""
    out = copy.deepcopy(dict(trigger))
    key = _new_key(out.get("agentId"))
    if key is not None:
        if key not in created:
            return None
        out["agentId"] = str(created[key])
    config = _config(out)
    key = _new_key(config.get(SOURCE_AGENT_KEY))
    if key is not None:
        if key not in created:
            return None
        config[SOURCE_AGENT_KEY] = str(created[key])
        out["eventConfig"] = config
    return out


async def create_switched_off(
    db: AsyncSession,
    trigger: Mapping[str, Any],
    *,
    tenant_id: uuid.UUID,
    flow_id: uuid.UUID,
    member_id: uuid.UUID,
) -> m.Trigger:
    """The resolved trigger on `flow_id`, switched off, through the API's own
    path (`create_flow_trigger`); `InvalidTriggerConfig` when it is refused.
    In a savepoint of its own: a refusal undoes only this trigger."""
    async with db.begin_nested():
        return await create_flow_trigger(
            db,
            tenant_id=tenant_id,
            flow_id=flow_id,
            kind=str(trigger.get("kind")),
            created_by_member_id=member_id,
            name=trigger.get("name"),
            enabled=False,
            cron_expression=trigger.get("cronExpression"),
            timezone=trigger.get("timezone"),
            event_source=trigger.get("eventSource"),
            event_type=trigger.get("eventType"),
            agent_id=uuid_or_none(trigger["agentId"]) if trigger.get("agentId") else None,
            event_config=_config(trigger) or None,
            start_data=dict(trigger["startData"]) if trigger.get("startData") else None,
        )


async def _create_entry(
    db: AsyncSession,
    index: int,
    trigger: Mapping[str, Any],
    *,
    tenant_id: uuid.UUID,
    flow_id: uuid.UUID,
    member_id: uuid.UUID,
) -> dict[str, Any]:
    """`create_switched_off`, as the entry that says what became of it."""
    try:
        made = await create_switched_off(
            db, trigger, tenant_id=tenant_id, flow_id=flow_id, member_id=member_id
        )
    except (InvalidTriggerConfig, SubscriptionModelNotManualOnly, SQLAlchemyError) as exc:
        reason = str(exc) if isinstance(exc, InvalidTriggerConfig) else "it could not be saved"
        return _entry(index, trigger, REFUSED, reason=reason)
    return _entry(index, trigger, CREATED, trigger_id=str(made.id))


def _entry(index: int, trigger: object, status: str, **extra: Any) -> dict[str, Any]:
    raw = trigger if isinstance(trigger, Mapping) else {}
    name = raw.get("name")
    return {
        "index": index,
        "name": name if isinstance(name, str) else None,
        "kind": raw.get("kind") if isinstance(raw.get("kind"), str) else None,
        "status": status,
        "reason": extra.get("reason"),
        "needs": extra.get("needs"),
        "message": extra.get("message"),
        "triggerId": extra.get("trigger_id"),
    }


async def _waits_for_publish(
    db: AsyncSession, trigger: Mapping[str, Any], flow_id: uuid.UUID | None
) -> bool:
    """Whether the trigger cannot be created on the flow as published now:
    no flow, or none published, or a listener its version does not run."""
    if flow_id is None:
        return True
    flow = await db.get(m.Flow, flow_id)
    if flow is None or flow.current_version_id is None or flow.archived_at is not None:
        return True
    listener = uuid_or_none(trigger.get("agentId")) if trigger.get("agentId") else None
    if listener is None:
        return False
    version = await db.get(m.FlowVersion, flow.current_version_id)
    return version is None or listener not in spec_agent_ids(version.spec)


async def apply_triggers(
    db: AsyncSession,
    triggers: list[dict[str, Any]],
    refusals: list[str | None],
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    flow_id: uuid.UUID | None,
    created_agents: Mapping[str, uuid.UUID],
    authority: Authority,
    scope: DepartmentScope,
    departments: Collection[uuid.UUID | None],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The applied flow part's triggers: what became of each, and the ones
    that wait for the draft's first publish (resolved, with their index).
    `departments` are the flow part's (`part_departments`)."""
    needs = missing_permissions(authority, scope, departments)
    outcomes: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for index, trigger in enumerate(triggers):
        refusal = refusals[index] if index < len(refusals) else "not checked"
        if refusal is not None:
            outcomes.append(_entry(index, trigger, REFUSED, reason=refusal))
            continue
        if needs is not None:
            outcomes.append(
                _entry(index, trigger, SKIPPED, needs=needs, message=needs_message(needs))
            )
            continue
        ready = resolved(trigger, created_agents)
        if ready is None:
            outcomes.append(
                _entry(index, trigger, REFUSED, reason="it names a new agent that was not created")
            )
            continue
        if await _waits_for_publish(db, ready, flow_id):
            pending.append({**ready, "index": index})
            outcomes.append(_entry(index, ready, ON_PUBLISH))
            continue
        assert flow_id is not None  # _waits_for_publish
        outcomes.append(
            await _create_entry(
                db, index, ready, tenant_id=tenant_id, flow_id=flow_id, member_id=member_id
            )
        )
    return outcomes, pending


async def create_draft_triggers(
    db: AsyncSession,
    *,
    principal: Principal,
    member: m.OrgMember,
    proposal_id: uuid.UUID,
    flow: m.Flow,
    now: dt.datetime,
) -> list[dict[str, Any]]:
    """The first publish of a Copilot flow draft (`flow`, just published):
    the draft's waiting triggers, created switched off with the publisher as
    their creator -- the draft's owner only, while the draft is open, and
    once. Each entry says what became of one; empty when nothing waited."""
    from oc8.copilot.builder import SOLUTION_KIND, is_blocked, owned_by
    from oc8.copilot.models import CopilotProposal
    from oc8.copilot.solutions import flow_draft_expires_at

    proposal = await db.get(CopilotProposal, proposal_id, with_for_update=True)
    if (
        proposal is None
        or proposal.tenant_id != flow.tenant_id
        or proposal.kind != SOLUTION_KIND
        or not await owned_by(db, proposal, member)
    ):
        return []
    result = dict(proposal.result or {})
    draft = result.get("flowDraft")
    if not isinstance(draft, dict) or not draft.get(TRIGGERS_KEY):
        return []
    if await is_blocked(db, proposal):
        return [
            _entry(
                int(t.get("index", i)),
                {"kind": t.get("kind")},
                SKIPPED,
                reason="an administrator blocks a system it was worded from",
            )
            for i, t in enumerate(draft[TRIGGERS_KEY])
            if isinstance(t, dict)
        ]
    expires_at = flow_draft_expires_at(proposal)
    why_not: str | None = None
    if expires_at is not None and expires_at <= now:
        why_not = "Oscar's draft expired; add the trigger under Starts"
    elif draft.get("flowId") not in (None, str(flow.id)):
        why_not = "Oscar's draft was made for another flow"
    if why_not is not None:
        # Nothing is created; the editor says why.
        return [
            _entry(int(t.get("index", i)), t, SKIPPED, reason=why_not)
            for i, t in enumerate(draft[TRIGGERS_KEY])
            if isinstance(t, dict)
        ]
    token_role = principal.role or None
    needs = missing_permissions(
        await authority_for_member(db, member, token_role=token_role),
        await scope_for_member(db, member, token_role=token_role),
        [await flow_department(db, flow)],
    )
    if needs is not None:
        return [
            _entry(int(t.get("index", i)), t, SKIPPED, needs=needs, message=needs_message(needs))
            for i, t in enumerate(draft[TRIGGERS_KEY])
        ]
    outcomes: list[dict[str, Any]] = []
    for i, trigger in enumerate(draft[TRIGGERS_KEY]):
        index = int(trigger.get("index", i))
        ready = {k: v for k, v in trigger.items() if k != "index"}
        outcomes.append(
            await _create_entry(
                db, index, ready, tenant_id=flow.tenant_id, flow_id=flow.id, member_id=member.id
            )
        )
    # Once: the draft keeps no waiting triggers, and the card shows the outcome.
    result["flowDraft"] = {**draft, TRIGGERS_KEY: []}
    applied = result.get("applied")
    if isinstance(applied, dict) and isinstance(applied.get("triggers"), list):
        by_index = {entry["index"]: entry for entry in outcomes}
        result["applied"] = {
            **applied,
            "triggers": [
                by_index.get(entry.get("index"), entry) if isinstance(entry, dict) else entry
                for entry in applied["triggers"]
            ],
        }
    proposal.result = result
    await db.flush()
    return outcomes
