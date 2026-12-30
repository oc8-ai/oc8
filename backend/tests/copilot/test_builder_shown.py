"""Who sends a proposal to a colleague was shown all of it (O84).

Every text a model may write into a proposal, and that who decides it or the agent it makes is
given, has a place in the card. The fields are read from the operations themselves: a new one
without a place here fails."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import (
    Annotated,
    Any,
    Final,
    Literal,
    NotRequired,
    TypeAliasType,
    TypedDict,
    get_args,
    get_origin,
)

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from oc8 import models as m
from oc8.api.v1.copilot_builder import builder_dto
from oc8.auth import Principal
from oc8.authz.scope import scope_for_member
from oc8.boards.spec import BoardSpec
from oc8.copilot import capabilities
from oc8.copilot.builder import (
    apply_builder_proposal,
    load_steps,
    request_builder_approval,
)
from oc8.copilot.builder_ops import REF_TARGETS, BuilderInvalid, parse_builder_operations
from oc8.copilot.builder_tools import _refusal
from oc8.copilot.guardrail_rules import STATUSES_KEY, RuleInput
from oc8.copilot.models import CopilotOperation, CopilotProposal
from oc8.guardrails.instant import understood_as
from oc8.guardrails.model import own_action_id
from oc8.schemas.dto import AgentBuilderDTO
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import (
    BuilderOffice,
    builder_office,
    invoice_checker_ops,
    propose_as_admin,
)

OPERATIONS: Final = {
    get_args(kind.model_fields["type"].annotation)[0]: kind
    for kind in vars(capabilities).values()
    if isinstance(kind, type) and issubclass(kind, BaseModel) and "type" in kind.model_fields
}


#: Of these, a value is no text of anybody's choice.
_NO_TEXT: Final = (int, float, bool, uuid.UUID, type(None))
_FREE: Final = (dict, Mapping)


def _texts(kind: Any, path: str, *, free: bool = False) -> Iterator[str]:
    """Where in a value of this type there may be a text of anybody's choice: also in a type
    nobody thought of here. `free`: only where it brings names of its own, or anything."""
    origin = get_origin(kind)
    if isinstance(kind, TypeAliasType):
        yield from _texts(kind.__value__, path, free=free)
    elif origin is Annotated:
        yield from _texts(get_args(kind)[0], path, free=free)
    elif free and origin in _FREE:
        yield path
    elif origin is not None and origin is not Literal:
        for inner in get_args(kind):
            if inner is not ...:
                yield from _texts(inner, path, free=free)
    elif origin is Literal:
        return
    elif isinstance(kind, type) and issubclass(kind, BaseModel):
        for name, field in kind.model_fields.items():
            # A dashboard's is kept as it was sent, but checked against this.
            inner = BoardSpec if name == "spec" else field.annotation
            yield from _texts(inner, f"{path}.{name}", free=free)
    elif kind not in _NO_TEXT and not (free and kind is str):
        yield path


class _Odd(TypedDict):
    word: NotRequired[str]


@pytest.mark.parametrize(
    "kind",
    [
        *(str, Any, object, dict, list, set, bytes, _Odd, list[Any], dict[str, int]),
        *(set[str], frozenset[str], Sequence[str], Mapping[str, str], tuple[str, ...]),
        *(str | None, dict[str, list[set[str]]], Annotated[frozenset[str] | None, "x"]),
    ],
)
def test_a_field_of_any_type_that_can_hold_a_text_is_found(kind: Any) -> None:
    assert set(_texts(kind, "x")) == {"x"}


@pytest.mark.parametrize("kind", [int, bool | None, list[uuid.UUID], Literal["a", "b"]])
def test_a_field_without_a_text_needs_no_place(kind: Any) -> None:
    assert not set(_texts(kind, "x"))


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


WORD = "Meier hat gekuendigt"
_ON = {"enabled": True, "read": True, "modify": True}


def _narrowing(narrowing: dict[str, Any]) -> dict[str, Any]:
    return {"type": "agent.narrowing.set", "agentRef": "$new", "narrowing": narrowing}


def _entry(**more: Any) -> dict[str, Any]:
    return _narrowing({"tools": {"odoo": {**_ON, **more}}})


def _event(**more: Any) -> dict[str, Any]:
    event = {"eventSource": "zz_quelle", "eventType": "zz_ereignis", "taskText": "Los"}
    return {"type": "trigger.create", "agentRef": "$new", "kind": "event", **event, **more}


def _cron(**more: Any) -> dict[str, Any]:
    cron = {"cronExpression": "0 7 * * *", "taskText": "Los"}
    return {"type": "trigger.create", "agentRef": "$new", "kind": "cron", **cron, **more}


def _guards(**rule: Any) -> dict[str, Any]:
    whole = {"id": "regel", "scope": {"connection": "odoo"}, "state": "approval", **rule}
    return {"type": "agent.guardrails.set", "agentRef": "$new", "upsert": [whole]}


def _when(value: Any, **field: Any) -> dict[str, Any]:
    where = {"source": "arg", "path": "partner", **field}
    return _guards(conditions=[{"field": where, "type": "text", "op": "eq", "value": value}])


def _path(**more: Any) -> dict[str, Any]:
    look = {"read_tool": "search", "from_call": {"id": "id"}, "id_arg": "id"}
    path = {**look, "response_id": "id", "field": "name", **more}
    field = {"source": "record", "check_path": path}
    return _guards(conditions=[{"field": field, "type": "text", "op": "eq", "value": "x"}])


def _own(match: dict[str, Any]) -> dict[str, Any]:
    own = {"label": "Eigen", "connection": "odoo", "tool": "search", "match": match}
    own["id"] = own_action_id("odoo", "search", match)
    return {"type": "agent.guardrails.set", "agentRef": "$new", "own_actions": [own]}


def _board(change: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
    spec = _spec()
    del spec["blocks"][-1]  # an artifact, which not every organisation has
    change(spec)
    return {"type": "board.create", "agentRef": "$new", "title": "Tafel", "spec": spec}


_RULE_DICTS: Final = ("agent.create.guardrails.rules", "agent.guardrails.set.upsert")
_OWN_DICTS: Final = ("agent.create.guardrails.own_actions", "agent.guardrails.set.own_actions")
_IN_RULES: Final = {
    "conditions.value": [
        _when(WORD),
        _when({"tief": {"er": WORD}}),
        _when([WORD]),
        _when("x", key=WORD),
    ],
    "conditions.field.check_path.fixed": [_path(fixed={"a": {"b": [WORD]}})],
    "conditions.field.check_path.call_guard": [_path(call_guard={"a": WORD})],
    "conditions.field.check_path.from_call": [_path(from_call={"id": "id", "a": WORD})],
}
#: A word in every place of the proposal that takes names of its own, at any depth.
HIDDEN_IN: Final[dict[str, list[dict[str, Any]]]] = {
    "agent.narrowing.set.narrowing": [
        *(_entry(**{key: WORD}) for key in ("connection_id", "default_connection_id", "note")),
        *(_entry(**{key: WORD}) for key in ("enabled", "read", "modify")),
        *(_entry(limits=[{"tool": WORD}]), _entry(only=[WORD]), _entry(**{WORD: True})),
        _narrowing({"tools": {"odoo": WORD}}),
        _narrowing({"tools": {WORD: _ON}}),
        _narrowing({"tools": {"odoo": _ON}, "memory": {"company": [{"tief": WORD}]}}),
        _narrowing({WORD: 1}),
    ],
    "trigger.create.eventConfig": [
        _event(eventConfig={"ordner": WORD}),
        _event(eventConfig={WORD: "x"}),
        _event(eventConfig={WORD: ""}),
        _event(eventConfig={"ordner": {"tief": WORD}}),
        _cron(eventConfig={"ordner": WORD}),
    ],
    **{f"{at}.{path}": steps for at in _RULE_DICTS for path, steps in _IN_RULES.items()},
    **{f"{at}.match": [_own({"model": WORD}), _own({WORD: "x"})] for at in _OWN_DICTS},
}
#: Named fields that count for another kind of step than the one they are in.
_OUT_OF_PLACE: Final = [
    _cron(eventSource=WORD),
    _cron(eventType=WORD),
    _event(cronExpression=WORD),
    _guards(state=None, text="Frag mich", scope={"connection": "odoo", "except_tools": [WORD]}),
    # Not on the card, and creation would refuse it: that is said as a rule.
    _entry(read=False),
    _entry(modify=False),
    # Named by its action alone; of another kind than that it would never apply.
    _guards(scope={"connection": "odoo", "tool": "search", "kind": "delete"}, state="never"),
    _guards(scope={"connection": "odoo", "tool": "search", "kind": "read"}, state="never"),
]
_IN_BOARDS: Final = [
    _board(lambda spec: spec.update(note=WORD)),
    _board(lambda spec: spec["datasets"][0].update(note=WORD)),
    _board(lambda spec: spec["datasets"][0]["fields"][0].update(note={"tief": WORD})),
    _board(lambda spec: spec["blocks"][0].update(note=WORD)),
    _board(lambda spec: spec["blocks"][-1]["category_filters"][0].update(note=WORD)),
]


def test_every_free_dict_has_a_word_put_into_it() -> None:
    kinds = {"department.create", "agent.create"} | REF_TARGETS
    free = {path for kind in kinds for path in _texts(OPERATIONS[kind], kind, free=True)}
    assert free == HIDDEN_IN.keys()


async def _whole_card(db: Any, proposal: CopilotProposal, steps: Any) -> str:
    words = await builder_dto(
        db, proposal, steps, may_create=False, read_only=False, show_mission=True
    )
    return words.model_dump_json(by_alias=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "step",
    [
        *(
            step
            for path, steps in HIDDEN_IN.items()
            if "agent.create." not in path
            for step in steps
        ),
        *_OUT_OF_PLACE,
        *_IN_BOARDS,
    ],
)
async def test_what_the_card_does_not_show_is_refused(
    app_session: AppSessionFactory, step: dict[str, Any]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        try:
            proposal = await propose_as_admin(db, office, [*invoice_checker_ops(office), step])
        except BuilderInvalid as refused:
            assert refused.step == 4
            return
        assert WORD in await _whole_card(db, proposal, await load_steps(db, proposal))


@pytest.mark.asyncio
@pytest.mark.parametrize("step", [_entry(), _event(), _cron()])
async def test_the_same_steps_without_the_word_are_taken(
    app_session: AppSessionFactory, step: dict[str, Any]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        proposal = await propose_as_admin(db, office, [*invoice_checker_ops(office), step])
        assert proposal.status == "draft"


#: What a draft from before may still hold.
_OLD: Final = [
    _entry(connection_id=str(uuid.uuid4())),
    _entry(enabled=False),
    _narrowing({"tools": {"odoo": {"read": True}}}),
    _cron(eventSource=WORD),
]


async def _old_draft(db: Any, office: BuilderOffice, step: dict[str, Any]) -> CopilotProposal:
    base = invoice_checker_ops(office)
    proposal = await propose_as_admin(db, office, base)
    kept = {"operation_type": step["type"], "configuration": step}
    row = CopilotOperation(
        tenant_id=office.tenant, proposal_id=proposal.id, ordinal=len(base), **kept
    )
    db.add(row)
    await db.flush()
    return proposal


@pytest.mark.asyncio
@pytest.mark.parametrize("step", _OLD)
async def test_a_draft_from_before_is_neither_sent_nor_applied(
    app_session: AppSessionFactory, step: dict[str, Any]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        proposal = await _old_draft(db, office, step)
        assert await _whole_card(db, proposal, await load_steps(db, proposal)), "still shown"
        admin = await db.get_one(m.OrgMember, office.admin.member_id)
        with pytest.raises(BuilderInvalid) as sent:
            await request_builder_approval(
                db,
                proposal_id=proposal.id,
                requester=admin,
                scope=await scope_for_member(db, admin, token_role="org_admin"),
                tenant_wide=True,
                now=dt.datetime.now(dt.UTC),
                shown=proposal.revision,
            )
        assert (sent.value.code, sent.value.step) == ("not_shown", 4)
        assert proposal.status == "draft"
        who = Principal(subject="admin", tenant_id=tenant, role="org_admin")
        with pytest.raises(BuilderInvalid) as applied:
            await apply_builder_proposal(
                db,
                proposal_id=proposal.id,
                expect_status="draft",
                applied_by="admin",
                principal=who,
                now=dt.datetime.now(dt.UTC),
            )
        assert applied.value.code == "not_shown"
        made = select(m.Agent).where(m.Agent.name == "Rechnungsprüfer")
        assert (await db.scalars(made)).all() == []


def test_the_model_is_told_what_a_step_may_carry() -> None:
    said = _refusal(BuilderInvalid("not_shown", 4))
    for word in ("step 4", "enabled", "read", "modify", "login"):
        assert word in said
