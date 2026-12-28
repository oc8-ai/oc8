"""Trigger Service (§8.4): CRUD + cron-schedule computation."""

from __future__ import annotations

import logging
import random
import secrets
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from croniter import CroniterBadCronError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.connections.confirmation import save_may_stamp, stamp_trigger
from oc8.modelrouter.subscription_guard import (
    assert_flow_manual_only_compatible,
    assert_manual_only_compatible,
)
from oc8.models.core import Agent
from oc8.models.credentials import Credential
from oc8.models.oauth import OAuthConnection
from oc8.models.triggers import START_DATA_KEY, Trigger
from oc8.triggers.zones import (
    UnknownTimezone,
    next_fire_utc,
    organisation_timezone,
    valid_timezone,
)

if TYPE_CHECKING:
    from oc8.events.sources import LoginTarget, PolledEventSpec

#: 256 bits of CSPRNG entropy, URL-safe -- for a kind='webhook' row this
#: token is the ENTIRE auth boundary (no signature, no header, per the
#: n8n-Webhook-node model this trigger kind copies), so it needs to be
#: unguessable on its own, not just unique.
_WEBHOOK_TOKEN_BYTES = 32


logger = logging.getLogger(__name__)

#: How many triggers one agent may have on the same polled event.
MAX_TRIGGERS_PER_POLLED_EVENT = 10
_TOO_MANY_POLLED_TRIGGERS = (
    f"the agent already has {MAX_TRIGGERS_PER_POLLED_EVENT} triggers on this event, "
    "which is the most it may have: change or remove one instead"
)
#: The longest name a trigger may be given.
TRIGGER_NAME_MAX = 80
#: The longest precondition ("Only start if ...") an event trigger may have.
MAX_PRECONDITION_CHARS: Final = 1000
_PRECONDITION_EVENTS_ONLY = "only a trigger on an event a capa polls or pushes can have a condition"
_ORGANISATION_OR_OWN_LOGIN = (
    "a polled event listens on an organisation login, "
    "or on the department owner's own login acting for them"
)
_CAPA_NOT_ENABLED = "the event's capa is not enabled"


class InvalidTriggerConfig(ValueError):
    """Raised for a bad cron expression, an unknown kind, or a kind whose
    required fields (cron_expression, or event_source+event_type) are
    missing -- always raised before any row reaches the database, so the
    caller never sees a raw IntegrityError from ck_trigger_kind_fields."""


class TriggerSettingsRefused(InvalidTriggerConfig):
    """What is wrong is the trigger's settings (`event_config`), not its
    event, its login or how many triggers the agent has."""


class IncompleteTriggerSettings(TriggerSettingsRefused):
    """A polled trigger's settings are well-formed but not enough to listen
    with yet: a required one is empty, or the capa says that together they
    watch nothing. `config` is what they come to as far as they go."""

    def __init__(self, reason: str, config: dict[str, Any]) -> None:
        super().__init__(reason)
        self.config = config


#: `Trigger.last_skip_reason` of a polled trigger created switched off because
#: its settings were incomplete (`create_trigger(incomplete_off=True)`). It is
#: switched on only once they are complete (`update_trigger`).
SETTINGS_INCOMPLETE: Final = "settings_incomplete"


class PolledTargetMissing(InvalidTriggerConfig):
    """A polled event listens on the login the agent is fixed to for the
    event capa's tools, and the agent has none (`polled_event_target`)."""


def compute_next_run(
    cron_expression: str,
    *,
    after: datetime,
    timezone: str | None = None,
    jitter_seconds: int = 60,
) -> datetime:
    """Next fire time for `cron_expression` after `after`, read in `timezone`
    (an IANA name; None = UTC, what every trigger saved before triggers carried
    a zone fires in), plus a random 0..jitter_seconds offset to avoid a
    thundering herd across tenants sharing common cron patterns (e.g. every
    hour on the hour). Returned in UTC. DST edges: `triggers.zones`."""
    try:
        base = next_fire_utc(cron_expression, timezone=timezone, after=after)
    except UnknownTimezone as exc:
        raise InvalidTriggerConfig(str(exc)) from exc
    except (CroniterBadCronError, ValueError) as exc:
        raise InvalidTriggerConfig(f"invalid cron expression: {exc}") from exc
    return base + timedelta(seconds=random.randint(0, jitter_seconds))


async def _cron_timezone(db: AsyncSession, tenant_id: uuid.UUID, timezone: str | None) -> str:
    """The zone a new schedule is read in: the one given, else the
    organisation's own."""
    if timezone:
        try:
            return valid_timezone(timezone)
        except UnknownTimezone as exc:
            raise InvalidTriggerConfig(str(exc)) from exc
    return await organisation_timezone(db, tenant_id)


async def _check_polled_target(
    db: AsyncSession,
    *,
    agent_id: uuid.UUID,
    event_source: str,
    event_type: str,
    target: LoginTarget | None,
    creator: uuid.UUID | None,
    acts_for_creator: bool,
    existing: bool = False,
) -> PolledEventSpec | None:
    """For an event this tenant's capas declare as polled
    (`oc8.events.sources`): refuse a target that is not the login the agent
    is fixed to for the capa's tools -- a credential of the poller's type, or
    an OAuth connection of the capa's provider -- of the organisation, or
    owned by `creator` when the trigger acts for them (`acts_for_creator`)
    and they own the agent's department (`fixed_login`). Returns the polled
    event, None for a pushed one, which takes no target. `existing`:
    re-checking a polled trigger already saved, whose capa may have been
    switched off since."""
    from oc8.departments.personal import live_department_owner
    from oc8.events.sources import fixed_login, polled_event_spec

    async def own_login_refused(owner: uuid.UUID | None) -> bool:
        if owner is None:
            return False
        return (
            owner != creator
            or not acts_for_creator
            or await live_department_owner(db, agent_id) != creator
        )

    spec = await polled_event_spec(db, event_source, event_type)
    if spec is None:
        if existing and target is not None:
            raise InvalidTriggerConfig(_CAPA_NOT_ENABLED)
        if target is not None:
            raise InvalidTriggerConfig("only a polled event listens on a login")
        return None
    if spec.registered is None:
        raise InvalidTriggerConfig("no poller is available for this event")
    if spec.tool_key is None:
        raise InvalidTriggerConfig("the event's capa has no login tool")
    if target is None:
        raise InvalidTriggerConfig("a polled event needs the login it listens on")
    if target.kind == "credential":
        credential = await db.get(Credential, target.id)
        if credential is None:
            raise InvalidTriggerConfig("the login it listens on does not exist")
        if spec.webhook and credential.owner_member_id is not None:
            # A pushed event is only ever verified against the organisation's
            # own logins (`oc8.events.webhooks`): a person's would never hear.
            raise InvalidTriggerConfig("an event of this kind listens on an organisation login")
        if await own_login_refused(credential.owner_member_id):
            raise InvalidTriggerConfig(_ORGANISATION_OR_OWN_LOGIN)
        wanted = spec.registered.credential_type
        if wanted is None or credential.credential_type != wanted:
            raise InvalidTriggerConfig(
                f"a polled event of this kind listens on a {wanted} login"
                if wanted
                else "a polled event of this kind listens on an OAuth connection"
            )
    else:
        conn = await db.get(OAuthConnection, target.id)
        if conn is None:
            raise InvalidTriggerConfig("the login it listens on does not exist")
        if await own_login_refused(conn.owner_member_id):
            raise InvalidTriggerConfig(_ORGANISATION_OR_OWN_LOGIN)
        if spec.webhook:
            # A pushed event is verified with a credential (`oc8.events.webhooks`).
            raise InvalidTriggerConfig(
                "an event of this kind listens on a login, not an OAuth connection"
            )
        if spec.provider is None or conn.provider != spec.provider:
            raise InvalidTriggerConfig(
                f"a polled event of this kind listens on a {spec.provider} connection"
                if spec.provider
                else "a polled event of this kind listens on a login, not an OAuth connection"
            )
    listener = creator if acts_for_creator else None
    if await fixed_login(db, agent_id, spec.tool_key, creator=listener) != target:
        raise InvalidTriggerConfig(
            "a polled event listens on the login the agent is fixed to for its tools"
        )
    return spec


def _target(
    credential_id: uuid.UUID | None, oauth_connection_id: uuid.UUID | None
) -> LoginTarget | None:
    from oc8.events.sources import LoginTarget

    try:
        return LoginTarget.of(credential_id=credential_id, oauth_connection_id=oauth_connection_id)
    except ValueError as exc:
        raise InvalidTriggerConfig("a polled event listens on one login, not two") from exc


async def _event_config(
    db: AsyncSession,
    spec: PolledEventSpec,
    *,
    agent_id: uuid.UUID,
    target: LoginTarget,
    given: dict[str, Any] | None,
) -> dict[str, Any]:
    """The trigger's settings for `spec`: only the keys its event declares,
    each checked against its declared kind (`oc8.triggers.settings`); one left
    out or blank is filled from its `default`, or, for a text setting with
    `default_from`, from that key of the login's connection setup
    (`connection_setup_value`; a person's own login reads only its own setup,
    never the organisation's). A setting with `allowed_from` only takes a
    value of that setup list (`setting_refusal`).

    Settings that are well-formed but not enough yet -- a required one left
    empty, or a whole the capa's `check` refuses -- raise
    `IncompleteTriggerSettings`; everything else `InvalidTriggerConfig`."""
    from oc8.events.sources import connection_setup_value, setting_refusal
    from oc8.triggers.settings import SettingMissing, SettingRefused, clean_value

    given = dict(given or {})
    declared = {field.key: field for field in spec.config}
    unknown = sorted(set(given) - set(declared))
    if unknown:
        raise TriggerSettingsRefused(f"the event takes no setting {unknown[0]!r}")
    out: dict[str, Any] = {}
    missing: str | None = None
    for key, field in declared.items():
        value = given.get(key)
        try:
            # A setting filled from the connection's setup has no "emptied on
            # purpose": empty means "what the setup says".
            if field.default_from and (value is None or isinstance(value, str)):
                if not (value or "").strip():
                    value = (
                        await connection_setup_value(
                            db, spec, agent_id=agent_id, target=target, key=field.default_from
                        )
                        or None
                    )
            out[key] = clean_value(field, value)
        except SettingMissing as exc:
            out[key] = [] if field.kind == "list" else ""
            missing = missing or str(exc)
        except SettingRefused as exc:
            raise TriggerSettingsRefused(str(exc)) from exc
    _allowed, refused = await setting_refusal(
        db, spec, agent_id=agent_id, target=target, config=out
    )
    if refused is not None:
        raise TriggerSettingsRefused(refused)
    if missing is not None:
        raise IncompleteTriggerSettings(missing, out)
    # What only the capa can judge: the settings as a whole (a trigger that
    # watches nothing, two settings that exclude each other).
    check = spec.registered.check if spec.registered is not None else None
    if check is not None:
        try:
            reason = check(dict(out))
        except Exception as exc:
            # A capa's bug is a refused save, not a server error; what it
            # raised may quote settings or internals, so only its class is
            # logged and nothing of it is shown.
            logger.warning(
                "trigger settings check of %s/%s failed (%s)",
                spec.source,
                spec.event_type,
                type(exc).__name__,
            )
            raise TriggerSettingsRefused(
                "the settings could not be checked: try again, or change them"
            ) from None
        if reason:
            raise IncompleteTriggerSettings(" ".join(str(reason).split())[:300], out)
    return out


async def saved_settings(db: AsyncSession, trigger: Trigger) -> dict[str, Any]:
    """The trigger's stored settings as its event's declaration reads them
    now (`triggers.settings.stored_config`): what a poll is handed. Lets a
    caller tell a real change from settings a newer capa version only added
    a default to. The stored ones as they are when the event is gone or one
    no longer fits."""
    from oc8.events.sources import polled_event_spec
    from oc8.triggers.settings import stored_config

    stored = dict(trigger.event_config or {})
    if trigger.event_source is None or trigger.event_type is None:
        return stored
    spec = await polled_event_spec(db, trigger.event_source, trigger.event_type)
    if spec is None:
        return stored
    config, refused = stored_config(spec.config, stored)
    return stored if refused is not None else config


def capa_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """`config` without a flow trigger's start-data mapping (the flow's, not
    a capa setting): what the event's declared settings are checked against,
    and what the trigger's editor shows as its settings."""
    return {k: v for k, v in (config or {}).items() if k != START_DATA_KEY}


def _with_start_data(config: dict[str, Any], stored: dict[str, Any] | None) -> dict[str, Any]:
    """`config` with the start-data mapping `stored` holds, if any, kept."""
    if stored and START_DATA_KEY in stored:
        return {**config, START_DATA_KEY: stored[START_DATA_KEY]}
    return config


async def settings_refusal(db: AsyncSession, trigger: Trigger) -> str | None:
    """Why the polled trigger's stored settings are not enough to listen
    with, as its event's declaration and its capa's `check` judge them now;
    None when they stand (or it is no polled trigger with a login)."""
    from oc8.events.sources import LoginTarget, polled_event_spec

    target = LoginTarget.of_trigger(trigger)
    if trigger.event_source is None or trigger.event_type is None or target is None:
        return None
    spec = await polled_event_spec(db, trigger.event_source, trigger.event_type)
    if spec is None:
        return None
    if trigger.agent_id is None:
        return None  # a flow's core event: no capa settings to judge
    try:
        await _event_config(
            db,
            spec,
            agent_id=trigger.agent_id,
            target=target,
            given=capa_settings(trigger.event_config),
        )
    except InvalidTriggerConfig as exc:
        return str(exc)
    return None


def _name(name: str | None) -> str | None:
    """A trigger's name on one line, or None for none."""
    text = " ".join((name or "").split())
    if len(text) > TRIGGER_NAME_MAX:
        raise InvalidTriggerConfig(f"a trigger's name is at most {TRIGGER_NAME_MAX} characters")
    return text or None


def clean_precondition(text: str | None) -> str | None:
    """A precondition as stored: stripped, None for none. Raises
    `InvalidTriggerConfig` past `MAX_PRECONDITION_CHARS`. The one rule for
    the trigger API and the Copilot (`copilot.capabilities.TriggerCreate`)."""
    cleaned = (text or "").strip()
    if len(cleaned) > MAX_PRECONDITION_CHARS:
        raise InvalidTriggerConfig(
            f"a trigger's condition is at most {MAX_PRECONDITION_CHARS} characters"
        )
    return cleaned or None


async def _takes_precondition(db: AsyncSession, trigger: Trigger) -> bool:
    """Whether `trigger` is on an event a capa polls or pushes: the events
    `oc8.events.sources._fire` starts, where a precondition is checked."""
    if trigger.kind != "event" or trigger.event_source is None or trigger.event_type is None:
        return False
    if _saved_target(trigger) is not None:
        return True
    from oc8.events.sources import polled_event_spec

    return await polled_event_spec(db, trigger.event_source, trigger.event_type) is not None


async def polled_event_target(
    db: AsyncSession,
    *,
    agent_id: uuid.UUID,
    event_source: str,
    event_type: str,
    creator: uuid.UUID | None = None,
) -> LoginTarget | None:
    """The login a trigger of the agent on this event, created by `creator`,
    listens on: the login the agent is fixed to for the event capa's tools,
    the organisation's or -- for the department's owner as `creator` alone --
    the owner's own (`fixed_login`). None for an event that is not polled;
    `PolledTargetMissing` when the agent has no such login. For callers that
    do not name the target themselves (the Copilot, and a trigger API request
    without one)."""
    from oc8.events.sources import fixed_login, polled_event_spec

    spec = await polled_event_spec(db, event_source, event_type)
    if spec is None or spec.tool_key is None:
        return None
    target = await fixed_login(db, agent_id, spec.tool_key, creator=creator)
    if target is None:
        raise PolledTargetMissing(
            "this event listens on the login the agent is fixed to for the "
            f"{spec.tool_key!r} tools, and the agent has none: choose one in its tool settings"
        )
    return target


def _refuse_messages(kind: str, carries_messages: bool | None) -> None:
    if carries_messages and kind != "webhook":
        raise InvalidTriggerConfig("only a webhook can be marked as delivering messages")


async def create_trigger(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    kind: str,
    task_text: str,
    cron_expression: str | None = None,
    timezone: str | None = None,
    event_source: str | None = None,
    event_type: str | None = None,
    declared_events: set[tuple[str, str]] | None = None,
    jitter_seconds: int = 60,
    created_by_member_id: uuid.UUID | None = None,
    acts_for_creator: bool = False,
    event_target_credential_id: uuid.UUID | None = None,
    event_target_oauth_connection_id: uuid.UUID | None = None,
    event_target: LoginTarget | None = None,
    event_config: dict[str, Any] | None = None,
    name: str | None = None,
    incomplete_off: bool = False,
    precondition: str | None = None,
    carries_messages: bool = False,
) -> Trigger:
    """The event target and `event_config` are for a polled event only: the
    login the agent is fixed to for the event capa's tools -- the
    organisation's, or the department owner's own when they create it acting
    for themselves (`_check_polled_target`) -- required, named by its id
    (`event_target_credential_id` or `event_target_oauth_connection_id`) or
    as `event_target`; and the poller's settings. An agent may have up to
    `MAX_TRIGGERS_PER_POLLED_EVENT` triggers on one polled event, told apart
    by `name`; one incoming event still starts one run (`events.sources`).

    `incomplete_off`: settings that are incomplete (`IncompleteTriggerSettings`)
    do not refuse the trigger; it is created switched off, marked
    `SETTINGS_INCOMPLETE`, for a person to complete (a hire from a template,
    whose settings nobody may have filled in yet). `settings_refusal` says
    what is missing.

    `precondition` ("Only start if ...", `clean_precondition`) is for an
    event a capa polls or pushes only: each event's summary is checked
    against it before the run starts (`oc8.events.sources`).

    `carries_messages` is for a webhook only (`Trigger.carries_messages`)."""
    _refuse_messages(kind, carries_messages)
    condition = clean_precondition(precondition)
    target = event_target or _target(event_target_credential_id, event_target_oauth_connection_id)
    next_run_at = None
    polled = False
    incomplete = False
    config: dict[str, Any] = {}
    zone: str | None = None
    if kind == "cron":
        if cron_expression is None:
            raise InvalidTriggerConfig("cron_expression is required for kind='cron'")
        # Without a zone named, the organisation's: a person writes "7:00"
        # meaning their own clock, not UTC.
        zone = await _cron_timezone(db, tenant_id, timezone)
        next_run_at = compute_next_run(
            cron_expression,
            after=datetime.now(tz=UTC),
            timezone=zone,
            jitter_seconds=jitter_seconds,
        )
    elif kind == "event":
        if event_source is None or event_type is None:
            raise InvalidTriggerConfig("event_source and event_type are required for kind='event'")
        from oc8.collab.flow_finished import CORE_SOURCE, FINISHED_EVENT_TYPES
        from oc8.world.watch.contract import WORLD_CHANGED

        if event_source == CORE_SOURCE and event_type in FINISHED_EVENT_TYPES:
            # Only a flow listens on another run's end (`collab.flow_finished`).
            raise InvalidTriggerConfig("only a flow's trigger can start when a run finishes")
        if event_source == CORE_SOURCE and event_type == WORLD_CHANGED:
            # Whoever makes one has to see what it is on (`world.watch`).
            raise InvalidTriggerConfig("a watch on the company overview is made there")
        if declared_events is not None and (event_source, event_type) not in declared_events:
            raise InvalidTriggerConfig("event_source and event_type must name a declared event")
        spec = await _check_polled_target(
            db,
            agent_id=agent_id,
            event_source=event_source,
            event_type=event_type,
            target=target,
            creator=created_by_member_id,
            acts_for_creator=acts_for_creator and created_by_member_id is not None,
        )
        polled = spec is not None
        if spec is not None:
            assert target is not None  # _check_polled_target
            try:
                config = await _event_config(
                    db, spec, agent_id=agent_id, target=target, given=event_config
                )
            except IncompleteTriggerSettings as exc:
                if not incomplete_off:
                    raise
                config, incomplete = exc.config, True
        if polled:
            # Serialised on the agent's row, so two creates at once cannot
            # both slip under the cap.
            await db.execute(select(Agent.id).where(Agent.id == agent_id).with_for_update())
            held = await db.scalar(
                select(func.count())
                .select_from(Trigger)
                .where(
                    Trigger.agent_id == agent_id,
                    Trigger.kind == "event",
                    Trigger.event_source == event_source,
                    Trigger.event_type == event_type,
                )
            )
            if (held or 0) >= MAX_TRIGGERS_PER_POLLED_EVENT:
                raise InvalidTriggerConfig(_TOO_MANY_POLLED_TRIGGERS)
    elif kind != "webhook":
        raise InvalidTriggerConfig(f"unknown trigger kind: {kind!r}")
    if not polled and (target is not None or event_config):
        raise InvalidTriggerConfig("only a polled event listens on a login")
    if condition is not None and not polled:
        raise InvalidTriggerConfig(_PRECONDITION_EVENTS_ONLY)

    # Generated here, never client-supplied -- a caller naming its own token
    # would defeat the "unguessable" half of the auth model. Collision odds
    # at 256 bits are cryptographically negligible; retrying past the
    # unique constraint on IntegrityError isn't worth the complexity.
    webhook_token = secrets.token_urlsafe(_WEBHOOK_TOKEN_BYTES) if kind == "webhook" else None
    # Ruling FR-C1: whether the creator's stamp may confirm the agent, decided
    # before the new trigger exists.
    may_stamp = False
    if created_by_member_id is not None:
        agent = await db.get(Agent, agent_id)
        may_stamp = agent is not None and await save_may_stamp(db, agent, held=None)

    trigger = Trigger(
        tenant_id=tenant_id,
        agent_id=agent_id,
        created_by_member_id=created_by_member_id,
        acts_for_creator=acts_for_creator and created_by_member_id is not None,
        kind=kind,
        task_text=task_text,
        name=_name(name),
        cron_expression=cron_expression,
        timezone=zone,
        next_run_at=next_run_at,
        event_source=event_source,
        event_type=event_type,
        webhook_token=webhook_token,
        event_config=config,
        precondition=condition,
        carries_messages=carries_messages,
    )
    if incomplete:
        trigger.enabled = False
        trigger.last_skip_reason = SETTINGS_INCOMPLETE
    if polled and target is not None:
        target.put_on(trigger)
    db.add(trigger)
    await db.flush()
    # A trigger created switched off takes its baseline when it is switched on.
    if polled and not incomplete:
        from oc8.events.sources import reset_cursor

        # The first poll only records where the source is now.
        await reset_cursor(db, trigger)
    if may_stamp:
        # Its creator saves it: their own account may serve it while the
        # agent stays as they see it now (connections.access.schedule_confirmed)
        # -- in a department with an owner only while nothing waits for the
        # owner's confirmation card, which confirms it otherwise.
        await stamp_trigger(db, trigger, confirmed_by=created_by_member_id)
    # The manual-trigger-only check for ChatGPT-subscription-backed models
    # (`oc8.modelrouter.subscription_guard`) lives HERE, not in the HTTP route,
    # because this function is the one funnel every trigger creation goes
    # through -- `POST /agents/{id}/triggers` and the Copilot's
    # `trigger.create` operation (`oc8.copilot.capabilities.apply_operation`)
    # both land here, and the Copilot path had no guard at all while it lived
    # in the route. Same "one funnel" reasoning as `RunRepository.transition`
    # being the single place a run is closed.
    #
    # It runs AFTER the flush above, deliberately: a new Trigger is always
    # created enabled, so checking first would find zero enabled triggers on a
    # brand-new agent and wave a lone, freshly-created trigger straight
    # through. Every caller's transaction rolls back on the raised exception
    # (`tenant_session`), so a rejected trigger is flushed but never committed.
    agent = await db.get(Agent, agent_id)
    await assert_manual_only_compatible(
        db,
        agent_id=agent_id,
        model_config_id=agent.model_config_id if agent is not None else None,
    )
    return trigger


async def add_flow_trigger(db: AsyncSession, trigger: Trigger) -> Trigger:
    """The one funnel a flow's trigger (`flow_id`) is created through, as
    `create_trigger` is for an agent's: the flow's trigger routes and any
    other creator build the row and add it here. An enabled one is checked
    against the manual-only guard (`assert_flow_manual_only_compatible`)
    after the flush, as `create_trigger` does; the caller's transaction rolls
    back on the raise. A finished-event's settings are checked first
    (`InvalidTriggerConfig`). Switching one on later goes through `update_trigger`,
    which checks the same."""
    from oc8.collab.flow_finished import finished_trigger_refusal

    if trigger.flow_id is None:
        raise ValueError("a flow's trigger names its flow")
    # A finished-event's settings: its source, filters and condition, and
    # never the flow itself (`collab.flow_finished`).
    refusal = await finished_trigger_refusal(db, trigger)
    if refusal is not None:
        raise InvalidTriggerConfig(refusal)
    db.add(trigger)
    await db.flush()
    if trigger.enabled:
        await assert_flow_manual_only_compatible(db, flow_id=trigger.flow_id)
    return trigger


#: Why a flow's trigger may not be switched on while its flow has no
#: published version (or is archived): a fire would only skip.
_FLOW_NOT_LIVE = "publish the flow before switching a trigger on"


async def _flow_live_refusal(db: AsyncSession, flow_id: uuid.UUID) -> str | None:
    """Why a trigger of `flow_id` may not be on now; None when it may."""
    from oc8.models.flow import Flow

    flow = await db.get(Flow, flow_id)
    if flow is None or flow.archived_at is not None or flow.current_version_id is None:
        return _FLOW_NOT_LIVE
    return None


async def _start_refusal_text(db: AsyncSession, trigger: Trigger) -> str | None:
    """Why a fire of the trigger would start nothing now, the way a fire
    judges it (`collab.flow_triggers.start_refusal`: the listener still part
    of the flow, the creator still able to start its published version),
    readable; None when it would start."""
    from oc8.collab.flow_triggers import pause_why, start_refusal

    reason = await start_refusal(db, trigger)
    if reason is None:
        return None
    return pause_why(reason) or f"the flow cannot start now ({reason})"


async def flow_trigger_on_refusal(db: AsyncSession, trigger: Trigger) -> str | None:
    """Why the flow's trigger may not be on as it stands (switched on, or
    taken over while on), readable; None when it may: a published, live
    flow, started as a member it can start as, and a finished-event that
    still stands (its source, and that the creator may read its runs)."""
    from oc8.collab.flow_finished import finished_trigger_refusal

    assert trigger.flow_id is not None
    return (
        await _flow_live_refusal(db, trigger.flow_id)
        or await flow_creator_refusal(db, trigger.created_by_member_id)
        or await _start_refusal_text(db, trigger)
        or await finished_trigger_refusal(db, trigger)
    )


async def flow_creator_refusal(db: AsyncSession, member_id: uuid.UUID | None) -> str | None:
    """Why `member_id` cannot be the member a flow's trigger starts it as;
    None when they can. A fire starts the flow with the creator's assigned
    role only (`collab.flow_triggers`): without one it could never start."""
    from oc8.models.identity import OrgMember

    if member_id is None:
        return "a flow's trigger needs the member who sets it up"
    member = await db.get(OrgMember, member_id)
    if member is None or member.deleted_at is not None:
        return "a flow's trigger needs the member who sets it up"
    if member.role_id is None:
        return (
            "you have no assigned role, so a trigger you set up could never start the "
            "flow: ask an administrator to assign you one"
        )
    return None


async def flow_rights_refusal(
    db: AsyncSession, member_id: uuid.UUID | None, flow_id: uuid.UUID
) -> str | None:
    """Why `member_id` may not be the member `flow_id`'s trigger starts it as
    by the flow's owning department: they do not manage its triggers
    (`collab.flow_triggers.creator_manages_flow_triggers`, as a fire judges
    it). None when they may, or when something else refuses first (no such
    member, no such flow)."""
    from oc8.collab.flow_triggers import creator_manages_flow_triggers
    from oc8.models.flow import Flow, FlowVersion
    from oc8.models.identity import OrgMember

    member = await db.get(OrgMember, member_id) if member_id is not None else None
    flow = await db.get(Flow, flow_id)
    if member is None or member.deleted_at is not None or flow is None:
        return None
    version = (
        await db.get(FlowVersion, flow.current_version_id)
        if flow.current_version_id is not None
        else None
    )
    owner = version.department_id if version is not None else None
    if await creator_manages_flow_triggers(db, member, owner):
        return None
    return "you may not manage this flow's triggers in its department"


async def listener_refusal(
    db: AsyncSession, member_id: uuid.UUID | None, agent_id: uuid.UUID
) -> str | None:
    """Why `member_id` may not have a flow's trigger listen through `agent_id`
    (`authz.flow_access.may_listen_through`, on their stored role): only a
    tenant-wide trigger manager listens through an agent they cannot see, so
    a `flow_manage` seat never reads through another department's login.
    None when they may, or when no such member is left to judge."""
    from oc8.authz.authority import authority_for_member
    from oc8.authz.flow_access import may_listen_through
    from oc8.authz.scope import scope_for_member
    from oc8.models.identity import OrgMember

    member = await db.get(OrgMember, member_id) if member_id is not None else None
    if member is None or member.deleted_at is not None:
        return None
    authority = await authority_for_member(db, member, token_role="")
    scope = await scope_for_member(db, member, token_role="")
    if await may_listen_through(db, authority, scope, agent_id):
        return None
    return "you may not listen through an agent you cannot see"


def _start_data_config(config: dict[str, Any], start_data: dict[str, Any] | None) -> dict[str, Any]:
    """`config` with the start-data mapping `start_data` (checked by
    `start_data_refusal`): an empty one, with neither field nor value, is
    stored as none."""
    from oc8.collab.flow_triggers import start_data_refusal

    refusal = start_data_refusal(start_data)
    if refusal is not None:
        raise InvalidTriggerConfig(refusal)
    out = capa_settings(config)
    mapping = {k: dict(v) for k, v in (start_data or {}).items() if v}
    if mapping:
        out[START_DATA_KEY] = mapping
    return out


@dataclass(frozen=True)
class FlowTriggerPlan:
    """What a flow's trigger is, checked (`plan_flow_trigger`), before its row
    is built: its settings, schedule and the login a polled event listens on."""

    config: dict[str, Any]
    zone: str | None
    next_run_at: datetime | None
    target: LoginTarget | None
    polled: bool
    agent_id: uuid.UUID | None
    acts_for_creator: bool
    #: Its settings are not enough to listen with yet (`incomplete_off`):
    #: `config` is what they come to as far as they go.
    incomplete: bool = False


async def plan_flow_trigger(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    flow_id: uuid.UUID | None,
    kind: str,
    created_by_member_id: uuid.UUID | None,
    cron_expression: str | None = None,
    timezone: str | None = None,
    event_source: str | None = None,
    event_type: str | None = None,
    agent_id: uuid.UUID | None = None,
    event_config: dict[str, Any] | None = None,
    acts_for_creator: bool = False,
    jitter_seconds: int = 60,
    listeners: Collection[uuid.UUID] | None = None,
    incomplete_off: bool = False,
) -> FlowTriggerPlan:
    """The kind's own checks of a flow's trigger (`create_flow_trigger`'s),
    raising `InvalidTriggerConfig`. `listeners` are the agents a capa's event
    may listen through; None reads them from the flow's published version.
    The Copilot passes the agents of the spec it proposes (`copilot.solutions`).
    `incomplete_off`: settings not enough to listen with yet are planned as
    far as they go (`incomplete`), as `create_trigger(incomplete_off=True)`
    takes them, instead of refused."""
    from oc8.collab.flow_finished import CORE_SOURCE, FINISHED_EVENT_TYPES
    from oc8.modelrouter.subscription_guard import spec_agent_ids
    from oc8.models.flow import Flow, FlowVersion

    config: dict[str, Any] = {}
    zone: str | None = None
    next_run_at = None
    target: LoginTarget | None = None
    polled = False
    incomplete = False
    if kind == "cron":
        if cron_expression is None:
            raise InvalidTriggerConfig("cron_expression is required for kind='cron'")
        zone = await _cron_timezone(db, tenant_id, timezone)
        next_run_at = compute_next_run(
            cron_expression,
            after=datetime.now(tz=UTC),
            timezone=zone,
            jitter_seconds=jitter_seconds,
        )
    elif kind == "event":
        if event_source is None or event_type is None:
            raise InvalidTriggerConfig("event_source and event_type are required for kind='event'")
        if event_source == CORE_SOURCE:
            if event_type not in FINISHED_EVENT_TYPES:
                raise InvalidTriggerConfig(
                    "a flow starts on a capa's event or when another run finishes"
                )
            # The source and filters are checked by `add_flow_trigger`.
            config = dict(event_config or {})
            agent_id = None
            acts_for_creator = False
        else:
            if agent_id is None:
                raise InvalidTriggerConfig(
                    "a capa's event listens through one of the flow's agents"
                )
            if listeners is None:
                flow = await db.get(Flow, flow_id) if flow_id is not None else None
                version = (
                    await db.get(FlowVersion, flow.current_version_id)
                    if flow is not None and flow.current_version_id is not None
                    else None
                )
                listeners = spec_agent_ids(version.spec) if version is not None else set()
            if agent_id not in listeners:
                raise InvalidTriggerConfig(
                    "the listening agent must be one of the agents the published flow runs"
                )
            if (refusal := await listener_refusal(db, created_by_member_id, agent_id)) is not None:
                raise InvalidTriggerConfig(refusal)
            acts = acts_for_creator and created_by_member_id is not None
            target = await polled_event_target(
                db,
                agent_id=agent_id,
                event_source=event_source,
                event_type=event_type,
                creator=created_by_member_id,
            )
            spec = await _check_polled_target(
                db,
                agent_id=agent_id,
                event_source=event_source,
                event_type=event_type,
                target=target,
                creator=created_by_member_id,
                acts_for_creator=acts,
            )
            polled = spec is not None
            if spec is not None:
                assert target is not None  # _check_polled_target
                try:
                    config = await _event_config(
                        db,
                        spec,
                        agent_id=agent_id,
                        target=target,
                        given=capa_settings(event_config),
                    )
                except IncompleteTriggerSettings as exc:
                    if not incomplete_off:
                        raise
                    config, incomplete = exc.config, True
            elif capa_settings(event_config):
                raise InvalidTriggerConfig("only a polled event takes settings")
    elif kind != "webhook":
        raise InvalidTriggerConfig(
            f"a flow's trigger is a schedule, a webhook or an event: {kind!r}"
        )
    if kind != "event" and (agent_id is not None or capa_settings(event_config)):
        raise InvalidTriggerConfig("only an event's trigger names an agent or settings")
    return FlowTriggerPlan(
        config=config,
        zone=zone,
        next_run_at=next_run_at,
        target=target,
        polled=polled,
        agent_id=agent_id,
        acts_for_creator=acts_for_creator and kind == "event" and agent_id is not None,
        incomplete=incomplete,
    )


async def create_flow_trigger(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    flow_id: uuid.UUID,
    kind: str,
    created_by_member_id: uuid.UUID | None,
    name: str | None = None,
    enabled: bool = True,
    cron_expression: str | None = None,
    timezone: str | None = None,
    event_source: str | None = None,
    event_type: str | None = None,
    agent_id: uuid.UUID | None = None,
    event_config: dict[str, Any] | None = None,
    start_data: dict[str, Any] | None = None,
    acts_for_creator: bool = False,
    jitter_seconds: int = 60,
    carries_messages: bool = False,
) -> Trigger:
    """A flow's trigger, checked and added through `add_flow_trigger`.

    - cron: a schedule in `timezone` (the organisation's when None);
    - webhook: a fresh secret URL token, never the caller's;
    - event on `core`: a finished-event (`collab.flow_finished`), with no agent;
    - event of a capa: `agent_id` is the listening agent, one of the agents
      the flow's current version runs; a polled event listens on its fixed
      login, with the capa's settings (as `create_trigger` checks them), and
      is stamped so that acting for its creator can hold.

    `start_data` is the start-data mapping (`collab.flow_triggers`). The
    creator must have an assigned role; an enabled trigger needs a published,
    live flow. `carries_messages` is for a webhook only."""
    _refuse_messages(kind, carries_messages)
    refusal = await flow_creator_refusal(db, created_by_member_id) or await flow_rights_refusal(
        db, created_by_member_id, flow_id
    )
    if refusal is not None:
        raise InvalidTriggerConfig(refusal)
    if enabled and (refusal := await _flow_live_refusal(db, flow_id)) is not None:
        raise InvalidTriggerConfig(refusal)
    plan = await plan_flow_trigger(
        db,
        tenant_id=tenant_id,
        flow_id=flow_id,
        kind=kind,
        created_by_member_id=created_by_member_id,
        cron_expression=cron_expression,
        timezone=timezone,
        event_source=event_source,
        event_type=event_type,
        agent_id=agent_id,
        event_config=event_config,
        acts_for_creator=acts_for_creator,
        jitter_seconds=jitter_seconds,
    )
    agent_id = plan.agent_id
    may_stamp = False
    if kind == "event" and agent_id is not None:
        agent = await db.get(Agent, agent_id)
        may_stamp = agent is not None and await save_may_stamp(db, agent, held=None)
    trigger = Trigger(
        tenant_id=tenant_id,
        flow_id=flow_id,
        agent_id=agent_id,
        created_by_member_id=created_by_member_id,
        acts_for_creator=plan.acts_for_creator,
        kind=kind,
        task_text=None,
        name=_name(name),
        enabled=enabled,
        cron_expression=cron_expression if kind == "cron" else None,
        timezone=plan.zone,
        next_run_at=plan.next_run_at,
        event_source=event_source if kind == "event" else None,
        event_type=event_type if kind == "event" else None,
        webhook_token=(secrets.token_urlsafe(_WEBHOOK_TOKEN_BYTES) if kind == "webhook" else None),
        event_config=_start_data_config(plan.config, start_data),
        carries_messages=carries_messages,
    )
    if plan.target is not None:
        plan.target.put_on(trigger)
    await add_flow_trigger(db, trigger)
    if plan.polled and enabled:
        from oc8.events.sources import reset_cursor

        # The first poll only records where the source is now.
        await reset_cursor(db, trigger)
    if may_stamp:
        # As an agent's event trigger: the creator's own account may serve
        # its runs only while the listening agent stays as they saw it.
        await stamp_trigger(db, trigger, confirmed_by=created_by_member_id)
    return trigger


async def update_flow_trigger(
    db: AsyncSession,
    trigger: Trigger,
    *,
    enabled: bool | None = None,
    name: str | None = None,
    cron_expression: str | None = None,
    timezone: str | None = None,
    event_config: dict[str, Any] | None = None,
    start_data: dict[str, Any] | None = None,
    agent_id: uuid.UUID | None = None,
    target: LoginTarget | None = None,
    carries_messages: bool | None = None,
) -> Trigger:
    """Change a flow's trigger: `start_data` replaces its mapping; a
    finished-event's `event_config` is checked again
    (`finished_trigger_refusal`) and listens from now; a capa's settings are
    checked as `update_trigger` checks an agent's. Switching it on goes
    through `update_trigger`. None keeps each.

    A capa's event may get another listening agent (`agent_id`), checked as
    on create (`plan_flow_trigger`), or the login its listener is fixed to
    now (`target`), checked as `update_trigger` checks an agent's; either
    listens from a fresh baseline. Its event stays: another event is another
    trigger. A trigger that stays on must then still be able to start the
    flow (`flow_trigger_on_refusal`)."""
    from oc8.collab.flow_finished import (
        CORE_SOURCE,
        FINISHED_EVENT_TYPES,
        finished_trigger_refusal,
    )

    if trigger.flow_id is None:
        raise ValueError("not a flow's trigger")
    finished = trigger.event_source == CORE_SOURCE and trigger.event_type in FINISHED_EVENT_TYPES
    moves = agent_id is not None and agent_id != trigger.agent_id
    if (moves or target is not None) and (
        finished or trigger.kind != "event" or trigger.agent_id is None
    ):
        raise InvalidTriggerConfig("only a capa's event listens through an agent and its login")
    if moves:
        assert agent_id is not None
        await _move_listener(
            db,
            trigger,
            agent_id,
            event_config=event_config,
            target=target,
        )
        # Its settings were checked for the new listener; its login is the
        # new listener's.
        event_config = None
        target = None
    if start_data is not None:
        trigger.event_config = _start_data_config(dict(trigger.event_config or {}), start_data)
    capa_config: dict[str, Any] | None = None
    if event_config is not None:
        if finished:
            settings = capa_settings(event_config)
            if settings != capa_settings(trigger.event_config):
                trigger.event_config = _with_start_data(settings, trigger.event_config)
                refusal = await finished_trigger_refusal(db, trigger)
                if refusal is not None:
                    raise InvalidTriggerConfig(refusal)
                if trigger.enabled:
                    # Another source or filter listens from now on.
                    from oc8.events.sources import reset_cursor

                    await reset_cursor(db, trigger)
        elif trigger.kind == "event":
            capa_config = capa_settings(event_config)
            if trigger.agent_id is not None and (
                refusal := await listener_refusal(
                    db, trigger.created_by_member_id, trigger.agent_id
                )
            ):
                raise InvalidTriggerConfig(refusal)
        elif capa_settings(event_config):
            raise InvalidTriggerConfig("only an event's trigger takes settings")
    if trigger.kind != "cron" and (cron_expression is not None or timezone):
        raise InvalidTriggerConfig("only a schedule has a cron expression and a zone")
    updated = await update_trigger(
        db,
        trigger,
        enabled=enabled,
        name=name,
        cron_expression=cron_expression,
        timezone=timezone,
        event_config=capa_config,
        event_target_credential_id=target.id if target and target.kind == "credential" else None,
        event_target_oauth_connection_id=target.id if target and target.kind == "oauth" else None,
        carries_messages=carries_messages,
    )
    if (moves or target is not None) and updated.enabled and enabled is not True:
        # Still on, and listening otherwise: it must still start the flow
        # (`update_trigger` judged it when this switched it on).
        refusal = await flow_trigger_on_refusal(db, updated)
        if refusal is not None:
            raise InvalidTriggerConfig(refusal)
    return updated


async def _move_listener(
    db: AsyncSession,
    trigger: Trigger,
    agent_id: uuid.UUID,
    *,
    event_config: dict[str, Any] | None,
    target: LoginTarget | None,
) -> None:
    """`agent_id` becomes the flow trigger's listener, checked as creating
    the trigger checks it (`plan_flow_trigger`: one of the agents the
    published flow runs, with a login for the capa that the trigger may
    listen on), with the settings `event_config` or, None, its own. A named
    `target` must be that login. A polled one listens from a fresh
    baseline. Settings not enough for the new listener yet move with it as
    far as they go, and the trigger is switched off until they are complete
    (`SETTINGS_INCOMPLETE`), as an agent's trigger created with them is."""
    from oc8.collab.flow_triggers import LISTENER_NOT_IN_FLOW
    from oc8.events.sources import EVENT_TARGET_CHANGED, reset_cursor

    assert trigger.event_source is not None and trigger.event_type is not None
    plan = await plan_flow_trigger(
        db,
        tenant_id=trigger.tenant_id,
        flow_id=trigger.flow_id,
        kind="event",
        created_by_member_id=trigger.created_by_member_id,
        event_source=trigger.event_source,
        event_type=trigger.event_type,
        agent_id=agent_id,
        event_config=capa_settings(
            event_config if event_config is not None else trigger.event_config
        ),
        acts_for_creator=trigger.acts_for_creator,
        incomplete_off=True,
    )
    if target is not None and target != plan.target:
        raise InvalidTriggerConfig(
            "a polled event listens on the login the agent is fixed to for its tools"
        )
    trigger.agent_id = plan.agent_id
    trigger.acts_for_creator = plan.acts_for_creator
    trigger.event_target_credential_id = None
    trigger.event_target_oauth_connection_id = None
    if plan.target is not None:
        plan.target.put_on(trigger)
    trigger.event_config = _with_start_data(plan.config, trigger.event_config)
    if trigger.last_skip_reason in (EVENT_TARGET_CHANGED, LISTENER_NOT_IN_FLOW):
        # What it was paused for was the old listener's.
        trigger.last_skip_reason = None
    if plan.incomplete:
        trigger.enabled = False
        trigger.last_skip_reason = SETTINGS_INCOMPLETE
    await db.flush()
    if plan.polled:
        await reset_cursor(db, trigger)


async def rotate_webhook_token(db: AsyncSession, trigger: Trigger) -> str:
    """A new secret URL token for a webhook trigger; the old URL stops
    working at once. Returns the new token, shown to the caller once."""
    if trigger.kind != "webhook":
        raise InvalidTriggerConfig("only a webhook has a URL")
    trigger.webhook_token = secrets.token_urlsafe(_WEBHOOK_TOKEN_BYTES)
    await db.flush()
    return trigger.webhook_token


async def get_trigger(db: AsyncSession, *, trigger_id: uuid.UUID) -> Trigger | None:
    """An agent's trigger. None for a Copilot follow-up (chat_session_id set):
    those belong to one member and are managed only through /copilot/followups;
    and None for a flow's trigger (`flow_id` set), which the flow's own
    routes manage; nor for a watch, which is its creator's (`triggers.world`)."""
    from oc8.triggers.world import is_watch

    trigger = await db.get(Trigger, trigger_id)
    if trigger is None or trigger.chat_session_id is not None or trigger.flow_id is not None:
        return None
    if is_watch(trigger):
        return None
    return trigger


async def get_trigger_by_webhook_token(db: AsyncSession, *, token: str) -> Trigger | None:
    """Looked up within a session already bound to the right tenant -- the
    caller (POST /webhooks/{token}) has no tenant context yet and tries each
    tenant's session in turn, same all-tenant discovery loop
    handle_inbound_event already uses for kind='event' fan-out."""
    return (
        await db.execute(
            select(Trigger).where(Trigger.kind == "webhook", Trigger.webhook_token == token)
        )
    ).scalar_one_or_none()


async def list_triggers_for_agent(db: AsyncSession, *, agent_id: uuid.UUID) -> list[Trigger]:
    # Copilot follow-ups are a member's own and never listed here (get_trigger),
    # nor is a flow's trigger listening through the agent: it is the flow's, nor a watch.
    from oc8.triggers.world import not_a_watch

    result = await db.execute(
        select(Trigger)
        .where(
            Trigger.agent_id == agent_id,
            Trigger.chat_session_id.is_(None),
            Trigger.flow_id.is_(None),
            not_a_watch(),
        )
        .order_by(Trigger.created_at, Trigger.id)
    )
    return list(result.scalars().all())


async def update_trigger(
    db: AsyncSession,
    trigger: Trigger,
    *,
    task_text: str | None = None,
    enabled: bool | None = None,
    cron_expression: str | None = None,
    timezone: str | None = None,
    jitter_seconds: int = 60,
    event_config: dict[str, Any] | None = None,
    event_target_credential_id: uuid.UUID | None = None,
    event_target_oauth_connection_id: uuid.UUID | None = None,
    name: str | None = None,
    precondition: str | None = None,
    carries_messages: bool | None = None,
) -> Trigger:
    """`name` None keeps the name; an empty one removes it. So does
    `precondition`, for a trigger on an event a capa polls or pushes only.
    `timezone` None keeps the zone the trigger has -- a row saved before triggers carried one
    stays in UTC until someone names a zone.

    `event_config` and the target ids are for a polled trigger only: new
    settings (checked and filled as on create), and a new target, which must
    be the login the agent is fixed to now. A change to either
    starts a fresh baseline, so a different folder or login never replays its
    backlog."""
    _refuse_messages(trigger.kind, carries_messages)
    if carries_messages is not None:
        trigger.carries_messages = carries_messages
    if name is not None:
        trigger.name = _name(name)
    if precondition is not None:
        condition = clean_precondition(precondition)
        if condition is not None and not await _takes_precondition(db, trigger):
            raise InvalidTriggerConfig(_PRECONDITION_EVENTS_ONLY)
        trigger.precondition = condition
    if task_text is not None:
        trigger.task_text = task_text
    target = _target(event_target_credential_id, event_target_oauth_connection_id)
    if event_config is not None or target is not None:
        await _update_polled_settings(db, trigger, event_config=event_config, target=target)
    if trigger.last_skip_reason == SETTINGS_INCOMPLETE and (
        enabled is True or event_config is not None
    ):
        # Created switched off for its settings: it is switched on only once
        # they are complete.
        reason = await settings_refusal(db, trigger)
        if reason is None:
            trigger.last_skip_reason = None
        elif enabled is True:
            raise InvalidTriggerConfig(reason)
    if (
        enabled is True
        and not trigger.enabled
        and trigger.kind == "event"
        and trigger.event_source is not None
        and trigger.event_type is not None
        and trigger.agent_id is not None
        and await _check_polled_target(
            db,
            agent_id=trigger.agent_id,
            event_source=trigger.event_source,
            event_type=trigger.event_type,
            target=_saved_target(trigger),
            creator=trigger.created_by_member_id,
            acts_for_creator=trigger.acts_for_creator,
            existing=True,
        )
    ):
        # Re-enabling a polled trigger: its login is still the agent's (checked
        # above), and it starts from a fresh baseline instead of catching up.
        from oc8.events.sources import EVENT_TARGET_CHANGED, reset_cursor

        await reset_cursor(db, trigger)
        if trigger.last_skip_reason == EVENT_TARGET_CHANGED:
            trigger.last_skip_reason = None
    if enabled is not None:
        if enabled and not trigger.enabled and trigger.flow_id is not None:
            from oc8.collab.flow_finished import CORE_SOURCE, FINISHED_EVENT_TYPES

            # Switching a flow's trigger on starts its agents unattended.
            await assert_flow_manual_only_compatible(db, flow_id=trigger.flow_id)
            refusal = await flow_trigger_on_refusal(db, trigger)
            if refusal is not None:
                raise InvalidTriggerConfig(refusal)
            # Whatever paused it was dealt with by whoever switches it on.
            trigger.last_skip_reason = None

            if trigger.event_source == CORE_SOURCE and trigger.event_type in FINISHED_EVENT_TYPES:
                # A finished-event switched on again listens from now: the
                # sweep never catches up what ended while it was off.
                from oc8.events.sources import reset_cursor

                await reset_cursor(db, trigger)
        elif not enabled and trigger.enabled and trigger.flow_id is not None:
            # A person switched it off: an older skip says nothing any more.
            trigger.last_skip_reason = None
        trigger.enabled = enabled
    if trigger.kind == "cron" and (cron_expression is not None or timezone):
        expression = cron_expression if cron_expression is not None else trigger.cron_expression
        zone = (
            await _cron_timezone(db, trigger.tenant_id, timezone) if timezone else trigger.timezone
        )
        assert expression is not None  # ck_trigger_kind_fields
        # Computed before either column changes: a refused value leaves the row as it was.
        next_run_at = compute_next_run(
            expression, after=datetime.now(tz=UTC), timezone=zone, jitter_seconds=jitter_seconds
        )
        trigger.cron_expression = expression
        trigger.timezone = zone
        trigger.next_run_at = next_run_at
    await db.flush()
    return trigger


def _saved_target(trigger: Trigger) -> LoginTarget | None:
    from oc8.events.sources import LoginTarget

    return LoginTarget.of_trigger(trigger)


async def polled_settings(
    db: AsyncSession,
    trigger: Trigger,
    *,
    event_config: dict[str, Any] | None,
    target: LoginTarget | None,
) -> tuple[LoginTarget, dict[str, Any]]:
    """What a polled trigger's target and settings would be after an update
    naming `event_config` and `target` (None keeps each): checked and filled
    as on create, for the trigger's creator and whether it acts for them as
    they are on it now, without changing the trigger. Lets a caller tell a real
    change from the same settings written differently."""
    saved = _saved_target(trigger)
    if trigger.kind != "event" or trigger.event_source is None or trigger.event_type is None:
        raise InvalidTriggerConfig("only a polled event listens on a login")
    if saved is None:
        # Its login was deleted or revoked (ON DELETE SET NULL): a polled
        # trigger takes the agent's new login, checked below; any other
        # event trigger never names one.
        from oc8.events.sources import polled_event_spec

        if await polled_event_spec(db, trigger.event_source, trigger.event_type) is None:
            raise InvalidTriggerConfig("only a polled event listens on a login")
        if target is None:
            raise InvalidTriggerConfig("a polled event needs the login it listens on")
    new_target = target if target is not None else saved
    assert new_target is not None
    if trigger.agent_id is None:
        raise InvalidTriggerConfig("only a polled event listens on a login")
    spec = await _check_polled_target(
        db,
        agent_id=trigger.agent_id,
        event_source=trigger.event_source,
        event_type=trigger.event_type,
        target=new_target,
        creator=trigger.created_by_member_id,
        acts_for_creator=trigger.acts_for_creator,
        existing=True,
    )
    assert spec is not None  # a saved target on an event no capa polls raised
    try:
        config = await _event_config(
            db,
            spec,
            agent_id=trigger.agent_id,
            target=new_target,
            given=capa_settings(event_config if event_config is not None else trigger.event_config),
        )
    except IncompleteTriggerSettings as exc:
        # A trigger still waiting for its settings may get another login
        # without them: only new settings, or switching it on, need them
        # complete (`update_trigger`).
        if event_config is not None or trigger.last_skip_reason != SETTINGS_INCOMPLETE:
            raise
        config = exc.config
    return new_target, config


async def _update_polled_settings(
    db: AsyncSession,
    trigger: Trigger,
    *,
    event_config: dict[str, Any] | None,
    target: LoginTarget | None,
) -> None:
    from oc8.events.sources import EVENT_TARGET_CHANGED, reset_cursor

    new_target, config = await polled_settings(
        db, trigger, event_config=event_config, target=target
    )
    if new_target == _saved_target(trigger) and config == capa_settings(
        await saved_settings(db, trigger)
    ):
        return
    if new_target != _saved_target(trigger) and trigger.last_skip_reason == EVENT_TARGET_CHANGED:
        trigger.last_skip_reason = None  # it listens on the agent's login again
    new_target.put_on(trigger)
    trigger.event_config = _with_start_data(config, trigger.event_config)
    await reset_cursor(db, trigger)


async def delete_trigger(db: AsyncSession, trigger: Trigger) -> None:
    await db.delete(trigger)
    await db.flush()
