"""What an agent template fills the hire wizard with: shared by the member's
personal templates (`GET /personal-department/templates`) and the
department templates an administrator hires from (`GET /capas/agent-templates`)."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.service import template_agent_preview
from oc8.schemas.base import CamelModel


class TemplateTriggerPreviewDTO(CamelModel):
    kind: str
    task_text: str
    cron_expression: str | None = None
    source: str | None = None
    event_type: str | None = None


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
