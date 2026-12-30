"""Trigger Service (§8.4): cron-schedule, source-specific event, and generic
webhook trigger rows."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, Text, UniqueConstraint, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base, TimestampMixin
from oc8.models._mixins import PkMixin, TenantMixin

#: `Trigger.event_config` key of a flow trigger's start-data mapping
#: (`oc8.collab.flow_triggers`): the flow's, not a capa setting.
START_DATA_KEY = "startData"
#: ... and of a follow-up: whether its words, or the title they are told with, may hold
#: restricted content (`data_rights.pins.words_restricted`). Kept with the plan, so that it
#: outlasts the runs that wrote it. Missing on one planned before this was kept.
HOLDS_RESTRICTED_KEY = "holdsRestricted"
#: ... and that the person was told that it needs a local model: not again until it had one.
TOLD_LOCAL_MODEL_KEY = "toldLocalModelNeeded"


class Trigger(Base, PkMixin, TenantMixin, TimestampMixin):
    """Discriminated union: kind='cron' rows carry cron_expression and
    nothing else; kind='event' rows carry event_source/event_type (a signed,
    source-specific push -- GitHub today) and no cron_expression/
    webhook_token; kind='webhook' rows carry webhook_token (a generic,
    n8n-Webhook-node-style trigger -- ANY caller that can POST JSON to its
    one unguessable URL fires it, no per-source adapter code, no signature);
    kind='once' rows carry next_run_at only (a Copilot follow-up's single instant).
    Enforced by ck_trigger_kind_fields below."""

    __tablename__ = "trigger"

    #: The agent the trigger starts; for a flow target (`flow_id`) of kind
    #: 'event', the flow's agent that listens on the capa (its login, owner
    #: confirmation and fingerprint), and NULL for a flow's schedule, webhook
    #: or core finished-event (`event_source = 'core'`). Enforced by
    #: ck_trigger_target below.
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    #: The flow the trigger starts (`oc8.collab.flow_triggers`) instead of an
    #: agent run. No foreign key, like `agent_id`: archiving a flow switches
    #: its triggers off.
    flow_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    #: What the agent is told; NULL only for a flow target, which gets start
    #: data instead (`event_config["startData"]`).
    task_text: Mapped[str | None] = mapped_column(Text)
    #: What a person calls it, to tell an agent's several triggers on one
    #: event apart; NULL for one never named.
    name: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(nullable=False, default=True)

    cron_expression: Mapped[str | None] = mapped_column(Text)
    next_run_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    event_source: Mapped[str | None] = mapped_column(Text)
    event_type: Mapped[str | None] = mapped_column(Text)

    # The entire auth boundary for a kind='webhook' row: a high-entropy
    # (32-byte urlsafe, ~256 bits) random token, unique across every tenant
    # so POST /webhooks/{token} can look a row up with no tenant context yet
    # (mirrors handle_inbound_event's own all-tenant discovery loop, since
    # RLS means no unbound query can filter by tenant first).
    webhook_token: Mapped[str | None] = mapped_column(Text, unique=True)

    #: Set only on a Copilot follow-up (design §7a.4): the member's conversation
    #: it fires into, and the responsibility it serves.
    chat_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    responsibility_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    #: A follow-up's: the run that wrote `task_text`. NULL where nobody can tell (from
    #: before migration 0202).
    written_by_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: IANA zone the cron expression is read in. Required for a follow-up.
    timezone: Mapped[str | None] = mapped_column(Text)
    ends_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: Why the last due fire did not run ("paused", "busy", ...); None after a
    #: real fire. Lets a resume catch up exactly what the pause skipped.
    last_skip_reason: Mapped[str | None] = mapped_column(Text)
    #: The member who created (or last re-saved) this trigger: whose own
    #: account a tool runs through when the agent's access is "in the user's
    #: context". NULL for triggers made before migration 0107.
    created_by_member_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    #: kind='webhook'/'event' only: the creator chose to let this trigger act
    #: through their account (anyone who can reach the URL fires it, so this is
    #: never the default). A schedule needs no such flag. Reset when someone
    #: else edits the trigger.
    acts_for_creator: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default="false"
    )
    #: kind='webhook' only: the caller delivers what people outside wrote (a
    #: forwarded mail, a form), so the runs and flows it starts answer to an
    #: outsider, not to nobody (`oc8.data_rights.asker.webhook_asker`). Core
    #: cannot tell from the body; whoever sets the webhook up says so.
    carries_messages: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default="false"
    )
    #: The agent's access fingerprint (connections.access.trigger_fingerprint)
    #: when the creator last created or saved this trigger. Its runs act
    #: through the creator's own account only while it still matches; NULL
    #: (saved before migration 0110) never does.
    access_fingerprint: Mapped[str | None] = mapped_column(Text)
    #: The split (`core`, `grant`) of what the creator confirmed
    #: (`connections.confirmation`). Every stamp records one; NULL is a legacy
    #: row stamped before the split existed, judged by its digest alone.
    access_split: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    #: kind='event' on a polled event only (`oc8.events.sources`): the
    #: organisation login the event is polled from. It is always the login the
    #: agent is fixed to for the event capa's tools, so the run's tools reach
    #: the same account; the trigger is switched off when that changes. A
    #: deleted login leaves it NULL (ON DELETE SET NULL) and the tick switches
    #: the trigger off.
    event_target_credential_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    #: The same for a login that is an OAuth connection (an app registration,
    #: a service account): a trigger names at most one of the two, as
    #: `AgentToolAccess` holds either kind (`oc8.events.sources.LoginTarget`).
    event_target_oauth_connection_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    #: The poller's settings for this trigger, handed to it unread by core.
    event_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    #: kind='event' on a polled or pushed event only: "Only start if ...",
    #: judged by `oc8.decide` on each event's summary before its run starts
    #: (`oc8.events.sources.precondition_holds`). Only a confident "no" skips
    #: the event; NULL is no condition.
    precondition: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("kind IN ('cron','event','webhook','once')", name="ck_trigger_kind"),
        CheckConstraint(
            "(kind = 'cron' AND cron_expression IS NOT NULL "
            "AND event_source IS NULL AND event_type IS NULL AND webhook_token IS NULL) "
            "OR (kind = 'event' AND event_source IS NOT NULL AND event_type IS NOT NULL "
            "AND cron_expression IS NULL AND webhook_token IS NULL) "
            "OR (kind = 'webhook' AND webhook_token IS NOT NULL "
            "AND cron_expression IS NULL AND event_source IS NULL AND event_type IS NULL) "
            "OR (kind = 'once' AND next_run_at IS NOT NULL AND cron_expression IS NULL "
            "AND event_source IS NULL AND event_type IS NULL AND webhook_token IS NULL)",
            name="ck_trigger_kind_fields",
        ),
        CheckConstraint(
            "(flow_id IS NULL AND agent_id IS NOT NULL AND task_text IS NOT NULL) "
            "OR (flow_id IS NOT NULL AND chat_session_id IS NULL AND ("
            "(kind IN ('cron','webhook') AND agent_id IS NULL) "
            "OR (kind = 'event' AND agent_id IS NOT NULL) "
            "OR (kind = 'event' AND event_source = 'core' AND agent_id IS NULL "
            "AND event_target_credential_id IS NULL "
            "AND event_target_oauth_connection_id IS NULL)))",
            name="ck_trigger_target",
        ),
        CheckConstraint(
            "chat_session_id IS NULL OR (responsibility_id IS NOT NULL AND timezone IS NOT NULL "
            "AND (kind <> 'cron' OR ends_at IS NOT NULL) AND kind IN ('cron','once'))",
            name="ck_trigger_followup_fields",
        ),
        CheckConstraint(
            "NOT (event_target_credential_id IS NOT NULL "
            "AND event_target_oauth_connection_id IS NOT NULL)",
            name="ck_trigger_event_target_one",
        ),
        CheckConstraint(
            "NOT carries_messages OR kind = 'webhook'", name="ck_trigger_carries_messages"
        ),
        # For the hits of one that is a watch: they are its creator's (`WorldWatchHit`).
        Index("uq_trigger_creator", "id", "created_by_member_id", unique=True),
        # An agent's triggers on one polled event (oc8.events.sources); several
        # are allowed, the service caps them.
        Index(
            "ix_trigger_polled_event",
            "agent_id",
            "event_source",
            "event_type",
            postgresql_where=text(
                "event_target_credential_id IS NOT NULL "
                "OR event_target_oauth_connection_id IS NOT NULL"
            ),
        ),
        Index("ix_trigger_flow_id", "flow_id", postgresql_where=text("flow_id IS NOT NULL")),
        # The core finished-events by what they listen to
        # (`oc8.collab.flow_triggers.SOURCE_AGENT_KEY` / `SOURCE_FLOW_KEY`).
        Index(
            "ix_trigger_core_source_agent",
            text("(event_config->>'source_agent_id')"),
            postgresql_where=text("event_source = 'core' AND event_type = 'agent_run.finished'"),
        ),
        Index(
            "ix_trigger_core_source_flow",
            text("(event_config->>'source_flow_id')"),
            postgresql_where=text("event_source = 'core' AND event_type = 'flow_run.finished'"),
        ),
    )


class EventSourceCursor(Base, PkMixin, TenantMixin, TimestampMixin):
    """Where a polled trigger's poller left off (`oc8.events.sources`), one row
    per trigger. `cursor` is the poller's own opaque state; NULL means "take a
    baseline": the next poll records where the source is now and fires
    nothing, so a backlog is never caught up. Reset on creating and on
    re-enabling the trigger.

    The poll outcome lives here too, shown on the trigger: `last_error` is the
    exception class and a short message with the login's secrets removed.
    `failures` drives the back-off, `next_poll_at` when the tick may poll the
    trigger again. Never backed up (`oc8.backup.tables.EXCLUDED_TABLES`)."""

    __tablename__ = "event_source_cursor"

    trigger_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    cursor: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    last_polled_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_ok_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    last_error_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_poll_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: Drawn anew with each baseline; part of every fired event's idempotency
    #: key (`oc8.events.sources.event_key`). NULL for a baseline taken before
    #: it existed.
    baseline_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: Why the source last left an event out (`PollResult.skipped`), and when.
    last_skipped: Mapped[str | None] = mapped_column(Text)
    last_skipped_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: The idempotency keys of the latest events the trigger's precondition
    #: skipped, newest last (`oc8.events.sources.record_condition_skip`): a
    #: skip starts no run whose key would mark the event handled, so a source
    #: that hands one back is neither asked about nor fired again.
    skipped_event_keys: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )

    __table_args__ = (UniqueConstraint("trigger_id", name="uq_event_source_cursor_trigger"),)
