"""What a change of Oscar's does, field by field, for the person who confirms it.

A plain list for the dock's proposals and the solution card: every field of the operation
with its new value in full. The page words the codes (`frontend/src/lib/change-lines.ts`);
rules and own actions keep the cards they have. A kind without a list here has none, and the
card says so."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.copilot.capabilities import (
    AgentCreate,
    AgentGuardrailsSet,
    InvalidOperation,
    Operation,
    PluginEnable,
    TriggerCreate,
    parse_operations,
)
from oc8.copilot.guardrail_rules import (
    OWN_ACTIONS_KEY,
    REMOVALS_KEY,
    STATUSES_KEY,
    own_action_cards,
    removal_cards,
    rule_cards,
)
from oc8.copilot.redaction import hide_secrets
from oc8.schemas.dto import BuilderOwnActionDTO, BuilderRuleDTO, ChangeDTO, ChangeLineDTO
from oc8.triggers.zones import organisation_timezone

#: The codes of the lines each field of an operation can become. What a person consents to
#: with the click comes first.
FIELDS: Final[dict[str, tuple[str, ...]]] = {
    "grantedPermissions": ("permission",),
    "pluginId": ("capa",),
    "integrationId": ("integration",),
    "configurationRef": ("configuration",),
    "agentId": ("agent",),
    "departmentId": ("department",),
    "name": ("name",),
    "goal": ("goal",),
    "icon": ("icon",),
    "roleTitle": ("role_title",),
    "mission": ("mission",),
    "kind": ("starts",),
    "taskText": ("task",),
    "cronExpression": ("schedule",),
    "timezone": ("timezone",),
    "eventSource": ("event_source",),
    "eventType": ("event_type",),
    "eventConfig": ("event_setting",),
    "precondition": ("precondition",),
    "modelConfigId": ("model",),
    "skillVersionId": ("skill",),
    "narrowing": ("system_on", "system_off", "narrowed"),
    "basic": ("basic",),
    "title": ("title",),
    "description": ("description",),
    "spec": ("board",),
}
#: Shown as cards of their own; of `guardrails` the basic setting is a line.
CARDS: Final = frozenset({"guardrails", "upsert", "remove", "own_actions"})


async def _name(db: AsyncSession, field: str, value: uuid.UUID, tenant_id: uuid.UUID) -> str:
    """What the id stands for, where it is at hand; the id itself otherwise."""
    found: str | None = None
    if field == "pluginId":
        found = await db.scalar(
            select(m.Capa.name).where(m.Capa.tenant_id == tenant_id, m.Capa.id == value)
        )
    elif field == "integrationId":
        found = await db.scalar(
            select(m.Integration.name).where(
                m.Integration.tenant_id == tenant_id, m.Integration.id == value
            )
        )
    elif field == "modelConfigId":
        model = await db.get(m.ModelConfig, value)
        if model is not None and model.tenant_id == tenant_id:
            found = model.display_name or model.model
    elif field == "skillVersionId":
        found = await db.scalar(
            select(m.Skill.name)
            .join(m.SkillVersion, m.SkillVersion.skill_id == m.Skill.id)
            .where(m.SkillVersion.tenant_id == tenant_id, m.SkillVersion.id == value)
        )
    return found or str(value)


def _text(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def _systems(narrowing: Mapping[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for key, value in narrowing.items():
        if key != "tools" or not isinstance(value, dict):
            out.append(("narrowed", f"{key}: {_text(value)}"))
            continue
        for name, entry in value.items():
            on = isinstance(entry, dict) and entry.get("enabled") is True
            more = (
                {k: v for k, v in entry.items() if k != "enabled" and v is not True}
                if isinstance(entry, dict)
                else entry
            )
            out.append(("system_on" if on else "system_off", str(name)))
            if more:
                out.append(("narrowed", f"{name}: {_text(more)}"))
    return out


async def _lines(
    db: AsyncSession, operation: Operation, tenant_id: uuid.UUID, without: frozenset[str]
) -> list[ChangeLineDTO] | None:
    fields = set(type(operation).model_fields) - {"type"}
    if not fields <= FIELDS.keys() | CARDS:
        return None
    out: list[tuple[str, str]] = []
    for field, codes in FIELDS.items():
        if field not in fields or field in without:
            continue
        value = getattr(operation, field)
        if isinstance(operation, PluginEnable) and field == "grantedPermissions":
            out += [(codes[0], granted) for granted in value or [""]]
        elif field == "narrowing":
            out += _systems(value)
        elif field == "eventConfig":
            out += [(codes[0], f"{key}: {said}") for key, said in (value or {}).items()]
        elif isinstance(value, uuid.UUID):
            out.append((codes[0], await _name(db, field, value, tenant_id)))
        elif value not in (None, "", [], {}):
            out.append((codes[0], _text(value)))
        elif isinstance(operation, TriggerCreate) and field == "timezone":
            if operation.kind == "cron":
                out.append((codes[0], await organisation_timezone(db, tenant_id)))
    if isinstance(operation, AgentCreate) and operation.guardrails is not None:
        if operation.guardrails.basic is not None:
            out.append(("basic", operation.guardrails.basic))
    return [ChangeLineDTO(field=field, value=value) for field, value in out]


async def change_dto(
    db: AsyncSession,
    configuration: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    tenant_id: uuid.UUID,
    without: frozenset[str] = frozenset(),
) -> ChangeDTO:
    """A stored operation as the person who confirms it reads it. `result`: what was read of
    its rules when it was proposed. `without`: fields the card says itself. A credential in
    one from before they were refused is not shown."""
    result = hide_secrets(dict(result))
    try:
        operation = parse_operations([hide_secrets(dict(configuration))])[0]
    except InvalidOperation:
        return ChangeDTO()
    if isinstance(operation, AgentGuardrailsSet):
        rules, own, remove = operation.upsert, operation.own_actions, operation.remove
    elif isinstance(operation, AgentCreate) and operation.guardrails is not None:
        rules, own, remove = operation.guardrails.rules, operation.guardrails.own_actions, []
    else:
        rules, own, remove = [], [], []
    statuses = result.get(STATUSES_KEY)
    return ChangeDTO(
        lines=await _lines(db, operation, tenant_id, without),
        rules=[
            BuilderRuleDTO(**card)
            for card in rule_cards(rules, statuses if isinstance(statuses, dict) else None)
        ],
        removed=[
            BuilderRuleDTO(**card) for card in removal_cards(result.get(REMOVALS_KEY), remove)
        ],
        own_actions=[
            BuilderOwnActionDTO(**card)
            for card in own_action_cards(
                [action.model_dump(mode="json") for action in own], result.get(OWN_ACTIONS_KEY)
            )
        ],
    )
