"""What an agent template fills the hire wizard with, and what a hire from one
takes on top: shared by the member's personal templates
(`GET /personal-department/templates`, `POST /personal-department/agents`)
and the department templates an administrator hires from
(`GET /capas/agent-templates`, `POST /capas/{id}/instantiate`)."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import HTTPException, status
from pydantic import ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.manifest import MAX_TEMPLATE_TRIGGERS, MAX_TRIGGER_CONFIG_FIELDS
from oc8.capas.service import HireReport, template_agent_preview
from oc8.departments.personal_hire import ChosenLogin, TemplateConnection
from oc8.schemas.base import CamelModel


class TemplateTriggerPreviewDTO(CamelModel):
    kind: str
    task_text: str
    cron_expression: str | None = None
    source: str | None = None
    event_type: str | None = None
    #: An event trigger's settings as the template writes them (each a
    #: string): what the wizard's form for it starts with.
    config: dict[str, str] | None = None


class TemplateAgentPreviewDTO(CamelModel):
    """What the template fills the hire wizard with."""

    name: str
    role_title: str
    mission: str
    triggers: list[TemplateTriggerPreviewDTO]


async def template_preview_dto(db: AsyncSession, version: m.CapaVersion) -> TemplateAgentPreviewDTO:
    preview = await template_agent_preview(db, version)
    return TemplateAgentPreviewDTO(
        name=preview.name,
        role_title=preview.role_title,
        mission=preview.mission,
        triggers=[TemplateTriggerPreviewDTO(**vars(t)) for t in preview.triggers],
    )


class TemplateConnectionDTO(CamelModel):
    """A capa an agent template connects to, and whether a hire may bind it
    now (plan Ruling 10)."""

    integration: str
    label: str
    #: "credential" or "oauth"; "" for a capa this organisation has not installed.
    kind: str
    provider: str | None
    credential_type: str | None
    available: bool
    #: The key its tools have in a frame ("" when not installed).
    tool_key: str = ""
    #: Installed and enabled in the organisation; for a personal template
    #: `available` also needs it in the personal frame.
    installed: bool = False


def connection_dtos(rows: list[TemplateConnection]) -> list[TemplateConnectionDTO]:
    return [
        TemplateConnectionDTO(
            integration=row.integration,
            label=row.label,
            kind=row.kind,
            provider=row.provider,
            credential_type=row.credential_type,
            available=row.available,
            tool_key=row.tool_key,
            installed=row.installed,
        )
        for row in rows
    ]


class HireConnection(CamelModel):
    """The login a hire names for one capa the template connects to."""

    model_config = ConfigDict(extra="forbid")

    integration: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    credential_id: uuid.UUID | None = None
    oauth_connection_id: uuid.UUID | None = None

    def chosen(self) -> ChosenLogin:
        return ChosenLogin(self.integration, self.credential_id, self.oauth_connection_id)


class HireTriggerSettings(CamelModel):
    """The settings the person hiring filled in for one of the template's
    event triggers. They replace the template's own for it, and are checked
    against what the event declares like any trigger's."""

    model_config = ConfigDict(extra="forbid")

    #: The trigger's position in the template's `agent.triggers`, as listed.
    trigger: int = Field(ge=0, lt=MAX_TEMPLATE_TRIGGERS + 1)
    settings: dict[str, Any] = Field(max_length=MAX_TRIGGER_CONFIG_FIELDS)


#: A hire names settings for each template trigger at most once.
HireTriggerSettingsList = Annotated[
    list[HireTriggerSettings], Field(max_length=MAX_TEMPLATE_TRIGGERS + 1)
]


def trigger_settings_by_position(items: list[HireTriggerSettings]) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for item in items:
        if item.trigger in out:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"trigger {item.trigger} of the template is named twice",
            )
        out[item.trigger] = dict(item.settings)
    return out


class TriggerOffDTO(CamelModel):
    """A template trigger the hire created switched off, because its settings
    are not enough to listen with yet. It is on the agent's page, to be
    completed and switched on there."""

    #: Its position in the template's `agent.triggers`.
    trigger: int
    source: str
    event_type: str
    reason: str


def triggers_off_dtos(report: HireReport) -> list[TriggerOffDTO]:
    return [
        TriggerOffDTO(
            trigger=off.trigger, source=off.source, event_type=off.event_type, reason=off.reason
        )
        for off in report.triggers_off
    ]
