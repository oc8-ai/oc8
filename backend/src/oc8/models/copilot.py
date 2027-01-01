"""The Copilot's per-member layer (design §7a): one Copilot agent, a profile
and responsibilities per member. Nothing here grants authority -- every turn
still resolves the member through the chat session behind it."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, Text, UniqueConstraint, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base, TimestampMixin
from oc8.models._mixins import PkMixin, TenantMixin

RESPONSIBILITY_STATES = ("active", "waiting", "paused", "done", "cancelled")
NOTIFY_RULES = ("decisions_only", "risks_and_decisions", "every_update")


class CopilotProfile(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "copilot_profile"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: Always "Oscar" (migration 0182): no longer editable, and never what a
    #: person reads -- the API answers with `oc8.agent.assistant.OSCAR_NAME`.
    display_name: Mapped[str] = mapped_column(
        Text, nullable=False, default="Oscar", server_default="Oscar"
    )
    avatar: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: {"shape": "round", "color": "indigo"},
        server_default=text("""'{"shape": "round", "color": "indigo"}'::jsonb"""),
    )
    paused_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: The messenger the member chose for notices and approvals. None, or one they have no
    #: live link on: the one they used last (`channels.binding.channel_for`).
    channel: Mapped[str | None] = mapped_column(Text)
    #: An IANA name; read through `triggers.zones.zone_for_member`.
    timezone: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("tenant_id", "member_id", name="uq_copilot_profile_member"),
        CheckConstraint(
            "char_length(display_name) BETWEEN 1 AND 40",
            name="ck_copilot_profile_name",
        ),
    )


class Responsibility(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "responsibility"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    chat_session_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(
        Text, nullable=False, default="active", server_default="active"
    )
    next_step: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    notify_rule: Mapped[str] = mapped_column(
        Text, nullable=False, default="risks_and_decisions", server_default="risks_and_decisions"
    )
    #: The messenger plugin id this was opened from, or None for web (§7a.3).
    origin_channel: Mapped[str | None] = mapped_column(Text)
    last_update_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: The follow-up run that last reported under notify_rule; a follow-up run
    #: that ends without being this id stays silent (§7a.3).
    last_report_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: The run that wrote `next_step`, of whichever chat of the member's; None where
    #: nobody can tell (from before migration 0202).
    next_step_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    closed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    close_reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(
            "state IN ('active','waiting','paused','done','cancelled')",
            name="ck_responsibility_state",
        ),
        CheckConstraint(
            "notify_rule IN ('decisions_only','risks_and_decisions','every_update')",
            name="ck_responsibility_notify_rule",
        ),
        CheckConstraint("char_length(goal) > 0", name="ck_responsibility_goal"),
        Index("ix_responsibility_member_state", "tenant_id", "member_id", "state"),
    )


#: A person's own skill: how long its parts may be, and how many they may keep.
MEMBER_SKILL_NAME_MAX = 80
MEMBER_SKILL_DESCRIPTION_MAX = 300
MEMBER_SKILL_INSTRUCTIONS_MAX = 20_000


class CopilotMemberSkill(Base, PkMixin, TenantMixin, TimestampMixin):
    """A skill a person wrote for their own Copilot (migration 0151). Private:
    only the Copilot in that person's chats and the person's own routes read
    `instructions`; an admin is shown the name and the owner."""

    __tablename__ = "copilot_member_skill"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    #: What the skill is for: the line the model reads to decide to load it.
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(nullable=False, default=True, server_default=text("true"))

    __table_args__ = (
        UniqueConstraint("tenant_id", "member_id", "name", name="uq_copilot_member_skill_name"),
        CheckConstraint(
            f"char_length(name) BETWEEN 1 AND {MEMBER_SKILL_NAME_MAX}",
            name="ck_copilot_member_skill_name",
        ),
        CheckConstraint(
            f"char_length(description) <= {MEMBER_SKILL_DESCRIPTION_MAX}",
            name="ck_copilot_member_skill_description",
        ),
        CheckConstraint(
            f"char_length(instructions) BETWEEN 1 AND {MEMBER_SKILL_INSTRUCTIONS_MAX}",
            name="ck_copilot_member_skill_instructions",
        ),
    )


class CopilotMemberSkillChoice(Base, PkMixin, TenantMixin, TimestampMixin):
    """An organisation skill a person switched on for their own Copilot. It
    follows the skill's current version."""

    __tablename__ = "copilot_member_skill_choice"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    skill_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "member_id", "skill_id", name="uq_copilot_member_skill_choice"
        ),
    )
