"""Who confirms a change of Oscar's reads all of it (O87).

The list on the two cards has a line for every field of every kind Oscar may propose. The
fields are read from the operations themselves: a new one without a line here fails."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any, Final

import pytest

from oc8 import models as m
from oc8.api.v1._changes import CARDS, FIELDS, change_dto
from oc8.auth import Principal
from oc8.copilot.capabilities import operation_data, parse_operations
from oc8.copilot.guardrail_rules import STATUSES_KEY, RuleInput
from oc8.copilot.proposals import OSCARS_KINDS
from oc8.copilot.solutions import CHANGE_TYPES
from oc8.guardrails.instant import understood_as
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import builder_office
from tests.copilot.test_builder_shown import (
    NOT_GIVEN,
    OPERATIONS,
    SHOWN,
    _everything,
    _rules,
    _texts,
)

KINDS: Final = OSCARS_KINDS | CHANGE_TYPES
_WEB: Final = Path(__file__).resolve().parents[3] / "frontend" / "src" / "lib" / "change-lines.ts"

#: The words of the kinds a new agent's card does not have, or has no place for.
_MORE: Final = {
    "plugin.enable.grantedPermissions": ("secrets:use", "zz:recht"),
}


def test_every_field_of_every_kind_has_a_line() -> None:
    for kind in KINDS:
        fields = set(OPERATIONS[kind].model_fields) - {"type"}
        assert fields <= FIELDS.keys() | CARDS, kind


def test_every_line_has_its_label_on_the_page() -> None:
    said = set(re.findall(r'case "([a-z_]+)":', _WEB.read_text(encoding="utf-8")))
    assert {code for codes in FIELDS.values() for code in codes} <= said


def test_the_words_below_are_of_every_text_there_is() -> None:
    found = {path for kind in KINDS for path in _texts(OPERATIONS[kind], kind)}
    assert found <= SHOWN.keys() | NOT_GIVEN.keys() | _MORE.keys()


def _operations() -> list[dict[str, Any]]:
    """The builder's steps with everything in them, as changes of an agent that is there."""
    out = []
    for raw in _everything(uuid.uuid4()):
        if raw["type"] in KINDS:
            step = {k: v for k, v in raw.items() if k not in ("ref", "agentRef", "departmentRef")}
            step["departmentId" if raw["type"] == "agent.create" else "agentId"] = str(uuid.uuid4())
            if raw["type"] == "department.create":
                del step["agentId"]
            out.append(step)
    permissions = ["secrets:use", "zz:recht"]
    return [
        *out,
        {
            "type": "plugin.enable",
            "pluginId": str(uuid.uuid4()),
            "grantedPermissions": permissions,
        },
    ]


@pytest.mark.asyncio
async def test_every_word_of_a_change_is_in_its_list(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    read = {}
    for raw in (*_rules("a"), *_rules("b")):
        de, en = understood_as(RuleInput.model_validate(raw).rule(accepted=False), [])
        read[raw["id"]] = {"check": "checkable", "understoodAs": {"de": de, "en": en}}
    said: dict[str, str] = {}
    async with app_session(tenant) as db:
        await builder_office(db, tenant)
        for operation in _operations():
            (parsed,) = parse_operations([operation])
            dto = await change_dto(
                db, operation_data(parsed), {STATUSES_KEY: read}, tenant_id=tenant
            )
            kind = operation["type"]
            said[kind] = said.get(kind, "") + dto.model_dump_json(by_alias=True)
    missing = [
        (path, word)
        for path, words in {**SHOWN, **_MORE}.items()
        for word in words
        for kind in [next((k for k in KINDS if path.startswith(f"{k}.")), None)]
        if kind is not None and word not in said[kind]
    ]
    assert not missing


@pytest.mark.asyncio
async def test_the_rights_of_a_capa_come_first(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        capa = m.Capa(tenant_id=tenant, name="Rechnungsleser", type="tool_pack", origin="local")
        db.add(capa)
        await db.flush()

        async def lines(*granted: str) -> list[tuple[str, str]]:
            operation = {
                "type": "plugin.enable",
                "pluginId": str(capa.id),
                "grantedPermissions": list(granted),
            }
            dto = await change_dto(db, operation, {}, tenant_id=tenant)
            return [(line.field, line.value) for line in dto.lines or []]

        assert await lines("mcp:connect", "secrets:use") == [
            ("permission", "mcp:connect"),
            ("permission", "secrets:use"),
            ("capa", "Rechnungsleser"),
        ]
        assert await lines() == [("permission", ""), ("capa", "Rechnungsleser")]


@pytest.mark.asyncio
async def test_the_list_says_what_takes_effect(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        who = {"agentId": str(uuid.uuid4())}

        async def lines(**operation: Any) -> dict[str, str]:
            dto = await change_dto(db, {**who, **operation}, {}, tenant_id=tenant)
            return {line.field: line.value for line in dto.lines or []}

        # The zone it is read in, also where the proposal names none.
        cron = {"kind": "cron", "taskText": "Los", "cronExpression": "0 7 * * *"}
        assert (await lines(type="trigger.create", **cron))["timezone"]
        tools = {"odoo": {"enabled": True}, "mail": {"enabled": False}}
        change = await lines(type="agent.narrowing.set", narrowing={"tools": tools})
        assert (change["system_on"], change["system_off"]) == ("odoo", "mail")
        model = await lines(type="agent.model.switch", modelConfigId=str(office.model_id))
        skill = await lines(type="agent.skill.assign", skillVersionId=str(office.skill_version_id))
        assert str(office.model_id) != model["model"] and model["model"]
        assert str(office.skill_version_id) != skill["skill"] and skill["skill"]
        # A kind nobody made a list for says so, and never passes for an empty one.
        pause = {**who, "type": "agent.lifecycle.set", "action": "pause"}
        other = await change_dto(db, pause, {}, tenant_id=tenant)
        assert other.lines is None


@pytest.mark.asyncio
async def test_only_who_may_confirm_reads_it(app_session: AppSessionFactory) -> None:
    from oc8.api.v1.copilot import _response
    from oc8.copilot.proposals import create_proposal

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = m.Agent(tenant_id=tenant, department_id=office.department_id, name="Ziel")
        db.add(agent)
        await db.flush()
        proposal = await create_proposal(
            db,
            Principal(subject="admin", tenant_id=tenant, role="org_admin"),
            [{"type": "agent.mission.set", "agentId": str(agent.id), "mission": "Geheimwort"}],
        )
        assert "Geheimwort" in str(await _response(db, proposal, confirms=True))
        looks_on = await _response(db, proposal, confirms=False)
        assert "Geheimwort" not in str(looks_on)
        assert "lines" not in looks_on["operations"][0]
