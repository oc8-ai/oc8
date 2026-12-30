"""Who sends a proposal to a colleague was shown all of it (O84).

Every text a model may write into a proposal, and that who decides it or the agent it makes is
given, has a place in the card. The fields are read from the operations themselves: a new one
without a place here fails."""

from __future__ import annotations

import datetime as dt
import types
import uuid
from collections.abc import Iterator
from typing import Annotated, Any, Final, Literal, TypeAliasType, Union, get_args, get_origin

import pytest
from pydantic import BaseModel

from oc8.api.v1.copilot_builder import builder_dto
from oc8.boards.spec import BoardSpec
from oc8.copilot import capabilities
from oc8.copilot.builder_ops import REF_TARGETS, parse_builder_operations
from oc8.copilot.guardrail_rules import STATUSES_KEY, RuleInput
from oc8.copilot.models import CopilotProposal
from oc8.guardrails.instant import understood_as
from oc8.guardrails.model import own_action_id
from oc8.schemas.dto import AgentBuilderDTO
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import builder_office

OPERATIONS: Final = {
    get_args(kind.model_fields["type"].annotation)[0]: kind
    for kind in vars(capabilities).values()
    if isinstance(kind, type) and issubclass(kind, BaseModel) and "type" in kind.model_fields
}


def _texts(kind: Any, path: str) -> Iterator[str]:
    """Where in a value of this type there may be a text of anybody's choice."""
    origin = get_origin(kind)
    if isinstance(kind, TypeAliasType):
        yield from _texts(kind.__value__, path)
    elif origin is Annotated:
        yield from _texts(get_args(kind)[0], path)
    elif origin in (Union, types.UnionType, list, dict, tuple):
        for inner in get_args(kind):
            yield from _texts(inner, path)
    elif origin is Literal:
        return
    elif isinstance(kind, type) and issubclass(kind, BaseModel):
        for name, field in kind.model_fields.items():
            # A dashboard's is kept as it was sent, but checked against this.
            inner = BoardSpec if name == "spec" else field.annotation
            yield from _texts(inner, f"{path}.{name}")
    elif kind in (str, Any):
        yield path


MATCH = {"wo_own": "was_own"}
OWN_ID = own_action_id("odoo", "zz_tool", MATCH)

_SPEC: dict[str, tuple[str, ...]] = {
    "datasets.key": ("ds_key",),
    "datasets.label": ("Satzname",),
    "datasets.fields.key": ("feld_key", "art_key"),
    "datasets.fields.label": ("Feldname",),
    "datasets.fields.currency": ("CHF",),
    "blocks.title": ("Blocktitel",),
    "blocks.artifact_ref": ("artefakt-7",),
    "blocks.dataset": ("ds_key",),
    "blocks.datasets": ("ds_key",),
    "blocks.field": ("feld_key",),
    "blocks.fields": ("feld_key",),
    "blocks.split_by": ("art_key",),
    "blocks.category_filters.dataset": ("ds_key",),
    "blocks.category_filters.field": ("art_key",),
}
_RULE: dict[str, tuple[str, ...]] = {
    "text": ("Regeltext",),
    "scope.connection": ("odoo",),
    "scope.tool": ("zz_tool",),
    "scope.except_tools": ("zz_ausser",),
    "scope.own_action": (OWN_ID,),
    "conditions.value": ("Wertwort",),
    "conditions.field.path": ("pfad_wort",),
    "conditions.field.key": ("key_wort",),
    "conditions.field.check_path.read_tool": ("zz_lies",),
    "conditions.field.check_path.field": ("feld_im_satz",),
    "limit.tools": ("zz_limit",),
}
_OWN: dict[str, tuple[str, ...]] = {
    "label": ("Eigenname",),
    "connection": ("odoo",),
    "tool": ("zz_tool",),
    "match": ("wo_own", "was_own"),
}

#: Where each of them is, by a word that the proposal below has there.
SHOWN: Final[dict[str, tuple[str, ...]]] = {
    "department.create.name": ("Neuabteilung",),
    "department.create.goal": ("Zielworte",),
    "department.create.icon": ("rakete",),
    "agent.create.name": ("Agentname",),
    "agent.create.roleTitle": ("Rollenworte",),
    "agent.create.mission": ("Auftrag eins",),
    "agent.mission.set.mission": ("Auftrag zwei", "Auftrag drei"),
    "agent.narrowing.set.narrowing": ("odoo", "memory", "nur_lesen"),
    "trigger.create.taskText": ("Aufgabe eins", "Aufgabe zwei"),
    "trigger.create.cronExpression": ("0 7 * * 1-5",),
    "trigger.create.timezone": ("Europe/Zurich",),
    "trigger.create.eventSource": ("zz_quelle",),
    "trigger.create.eventType": ("zz_ereignis",),
    "trigger.create.eventConfig": ("ordner", "Postfach"),
    "trigger.create.precondition": ("Bedingungsworte",),
    **{f"agent.create.guardrails.rules.{k}": v for k, v in _RULE.items()},
    **{f"agent.guardrails.set.upsert.{k}": v for k, v in _RULE.items()},
    **{f"agent.create.guardrails.own_actions.{k}": v for k, v in _OWN.items()},
    **{f"agent.guardrails.set.own_actions.{k}": v for k, v in _OWN.items()},
    "board.create.title": ("Tafel eins",),
    "board.create.description": ("Beschreibung eins",),
    **{f"board.create.spec.{k}": v for k, v in _SPEC.items()},
    "board.update.title": ("Tafel zwei",),
    "board.update.description": ("Beschreibung zwei",),
    **{f"board.update.spec.{k}": v for k, v in _SPEC.items()},
}
_AS_DECLARED = "refused unless it is as the system itself declares it"
_WORDED_AGAIN = "never kept: oc8 words it from the rule itself"
_KEY = "a key nobody is shown or told: the rule or action is said in words"
_LOOKUP = ("call_guard", "fixed", "from_call", "id_arg", "response_id")
#: What nobody is given as it was written, and why.
NOT_GIVEN: Final[dict[str, str]] = {
    "agent.create.guardrails.own_actions.id": _KEY,
    "agent.guardrails.set.own_actions.id": _KEY,
    "agent.guardrails.set.remove": "refused: a new agent has nothing to remove",
    **{
        f"{rules}.{name}": why
        for rules in ("agent.create.guardrails.rules", "agent.guardrails.set.upsert")
        for name, why in {
            "id": _KEY,
            "understood_as": _WORDED_AGAIN,
            **{f"conditions.field.check_path.{part}": _AS_DECLARED for part in _LOOKUP},
        }.items()
    },
}


def test_every_text_of_a_proposal_has_a_place_in_its_card() -> None:
    kinds = {"department.create", "agent.create"} | REF_TARGETS
    found = {path for kind in kinds for path in _texts(OPERATIONS[kind], kind)}
    assert found == SHOWN.keys() | NOT_GIVEN.keys()


def _spec() -> dict[str, Any]:
    money = {"key": "feld_key", "label": "Feldname", "type": "money", "currency": "CHF"}
    sort = {"key": "art_key", "label": "Sorte", "type": "category"}
    where = {"dataset": "ds_key", "field": "art_key"}
    return {
        "datasets": [
            {"key": "ds_key", "label": "Satzname", "grain": "day", "fields": [money, sort]}
        ],
        "blocks": [
            {"type": "kpi", "title": "Blocktitel", "dataset": "ds_key", "field": "feld_key"},
            {"type": "bar", "dataset": "ds_key", "fields": ["feld_key"], "split_by": "art_key"},
            {"type": "filter_bar", "category_filters": [where]},
            {"type": "artifact", "artifact_ref": "artefakt-7", "datasets": ["ds_key"]},
        ],
    }


def _rules(prefix: str) -> list[dict[str, Any]]:
    def when(field: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"field": field, "type": "text", "op": "contains", "value": "Wertwort"}]

    look = {
        "read_tool": "zz_lies",
        "from_call": {"id": "id"},
        "id_arg": "id",
        "response_id": "id",
        "field": "feld_im_satz",
    }
    own = {"connection": "odoo", "tool": "zz_tool", "own_action": OWN_ID}
    whole = {"connection": "odoo", "except_tools": ["zz_ausser"]}
    rules: list[dict[str, Any]] = [
        {"scope": own, "state": "approval", "text": "Regeltext"},
        {"scope": whole, "conditions": when({"source": "arg", "path": "pfad_wort"})},
        {"scope": whole, "conditions": when({"source": "capa", "key": "key_wort"})},
        {"scope": own, "conditions": when({"source": "record", "check_path": look})},
        {"scope": {"connection": "odoo"}, "limit": {"max": 2, "per": "day", "tools": ["zz_limit"]}},
    ]
    return [{"state": "approval", **r, "id": f"regel-{prefix}{n}"} for n, r in enumerate(rules)]


def _everything(office_model: uuid.UUID) -> list[dict[str, Any]]:
    own = {"id": OWN_ID, "label": "Eigenname", "connection": "odoo", "tool": "zz_tool"}
    guard = {"own_actions": [{**own, "match": MATCH}]}
    then = {"agentRef": "$new"}
    listed = {"tools": {"odoo": {"enabled": True}}, "memory": {"company": ["nur_lesen"]}}
    return [
        {
            "type": "department.create",
            "ref": "$dep",
            "name": "Neuabteilung",
            "goal": "Zielworte",
            "icon": "rakete",
        },
        {
            "type": "agent.create",
            "ref": "$new",
            "departmentRef": "$dep",
            "name": "Agentname",
            "roleTitle": "Rollenworte",
            "mission": "Auftrag eins",
            "guardrails": {**guard, "rules": _rules("a")},
        },
        {"type": "agent.mission.set", **then, "mission": "Auftrag zwei"},
        {"type": "agent.mission.set", **then, "mission": "Auftrag drei"},
        {"type": "agent.narrowing.set", **then, "narrowing": listed},
        {"type": "agent.guardrails.set", **then, **guard, "upsert": _rules("b")},
        {
            "type": "trigger.create",
            **then,
            "kind": "cron",
            "taskText": "Aufgabe eins",
            "cronExpression": "0 7 * * 1-5",
            "timezone": "Europe/Zurich",
        },
        {
            "type": "trigger.create",
            **then,
            "kind": "event",
            "taskText": "Aufgabe zwei",
            "eventSource": "zz_quelle",
            "eventType": "zz_ereignis",
            "eventConfig": {"ordner": "Postfach"},
            "precondition": "Bedingungsworte",
        },
        {
            "type": "board.create",
            **then,
            "title": "Tafel eins",
            "description": "Beschreibung eins",
            "spec": _spec(),
        },
        {
            "type": "board.update",
            **then,
            "boardId": str(uuid.uuid4()),
            "title": "Tafel zwei",
            "description": "Beschreibung zwei",
            "spec": _spec(),
        },
    ]


async def _cards(app_session: AppSessionFactory) -> tuple[AgentBuilderDTO, AgentBuilderDTO]:
    """The card of a proposal with everything in it, for who sends or decides it and for
    somebody who only looks on."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        steps = parse_builder_operations(_everything(office.model_id))
        read = {}
        for raw in (*_rules("a"), *_rules("b")):
            de, en = understood_as(RuleInput.model_validate(raw).rule(accepted=False), [])
            read[raw["id"]] = {"check": "checkable", "understoodAs": {"de": de, "en": en}}
        proposal = CopilotProposal(
            id=uuid.uuid4(),
            tenant_id=tenant,
            created_by="emp",
            kind="agent_builder",
            status="awaiting_approval",
            revision=3,
            expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
            result={STATUSES_KEY: read},
        )
        words, none = [
            await builder_dto(
                db, proposal, steps, may_create=False, read_only=True, show_mission=whole
            )
            for whole in (True, False)
        ]
    return words, none


@pytest.mark.asyncio
async def test_the_card_shows_every_text_of_the_proposal(app_session: AppSessionFactory) -> None:
    words, _ = await _cards(app_session)
    said = words.model_dump_json(by_alias=True)
    missing = {path: word for path, all_ in SHOWN.items() for word in all_ if word not in said}
    assert not missing
    boards = [words.board, *words.more_boards]
    assert [b.title for b in boards if b is not None] == ["Tafel eins", "Tafel zwei"]
    assert words.mission == "Auftrag drei"
    assert words.earlier_missions == ["Auftrag eins", "Auftrag zwei"]
    assert words.revision == 3


@pytest.mark.asyncio
async def test_who_only_looks_on_reads_none_of_its_words(app_session: AppSessionFactory) -> None:
    _, none = await _cards(app_session)
    said = none.model_dump_json(by_alias=True)
    for word in (
        *("Zielworte", "Auftrag", "Aufgabe", "Bedingungsworte", "Regeltext", "Wertwort"),
        *("Eigenname", "was_own", "Beschreibung", "Blocktitel", "artefakt-7", "Feldname"),
        *("nur_lesen", "Postfach"),
    ):
        assert word not in said, word
