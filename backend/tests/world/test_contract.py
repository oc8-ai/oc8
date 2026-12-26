"""What a capa may declare for the map, and what is refused when its manifest
is parsed. The example is of no real system."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any, get_args

import pytest
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import CheckConstraint

from oc8.capas.manifest import ManifestError, parse_manifest
from oc8.data_rights.areas import declared_call_areas
from oc8.models.world import WorldKey
from oc8.world.contract import KeyRule, Kind, LinkDecl, LinkKind, WorldDecl

PARTY, BILL = "party", "bill"
BASE: dict[str, Any] = {
    "name": "example",
    "version": "1.0.0",
    "type": "tool_pack",
    "credential_types": [
        {
            "name": "example_login",
            "display_name": "Example",
            "fields": [
                {"key": "address", "label": "Address", "kind": "url"},
                {"key": "token", "label": "Token", "kind": "password"},
            ],
        }
    ],
    "tool_pack": {
        "connections": [
            {
                "key": "main",
                "name": "example",
                "server_url": "",
                "credential_type": "example_login",
                "scopes": {"read": ["find", "peek"], "modify": ["change"]},
                "config": {"focus_spec": {"entity_field": "type"}},
                "data_areas": {PARTY: "contacts", BILL: "accounting", "note": "support"},
                "data_fields": {
                    PARTY: ["title", "at", "born", "sort", "above", "tax", "gone"],
                    BILL: ["title", "at", "born", "state", "payer", "sum", "payer_mail"],
                    "note": ["title", "at"],
                },
                "relation_fields": {PARTY: ["above"], BILL: ["payer"]},
                "field_areas": {BILL: {"payer_mail": "contacts"}},
                "path_arguments": ["where", "columns", "sorting"],
                "filter_arguments": ["where"],
                "sort_arguments": ["sorting"],
                "plain_arguments": ["type", "count", "skip"],
                "refused_arguments": {"find": ["mode"]},
                "world": {
                    "place": ["address"],
                    "list_tool": "find",
                    "page": {
                        "entity": "type",
                        "filter": "where",
                        "fields": "columns",
                        "order": "sorting",
                        "limit": "count",
                        "offset": "skip",
                        "size": 50,
                        "time_format": "%Y-%m-%d",
                        "records": "found",
                        "total": "total",
                        "incomplete": ["warning"],
                        "fixed": {"mode": True},
                    },
                    "entities": {
                        PARTY: {
                            "kind": "company",
                            "kind_when": {"sort": {"human": "person"}},
                            "name": "title",
                            "changed": "at",
                            "created": "born",
                            "archived_when": [["gone", "=", True]],
                            "keys": {"vat": "tax"},
                            "links": [
                                {
                                    "field": "above",
                                    "kind": "works_at",
                                    "entity": PARTY,
                                    "when": [["sort", "=", "human"]],
                                }
                            ],
                            "part_of": {
                                "when": [["sort", "=", "address"], ["above", "!=", False]],
                                "kind": "address",
                                "field": "above",
                                "entity": PARTY,
                            },
                            "only_when_linked": [["above", "=", False]],
                            "leave_out": [["is_staff", "=", False]],
                        },
                        BILL: {
                            "kind": "invoice",
                            "name": "title",
                            "changed": "at",
                            "created": "born",
                            "status": "state",
                            "open_when": [["state", "in", ["sent", "late"]]],
                            "facts": ["sum"],
                            "links": [{"field": "payer", "kind": "belongs_to", "entity": PARTY}],
                            "roles": [{"role": "customer", "field": "payer"}],
                            "events": [
                                {"what": "created"},
                                {"what": "paid", "field": "state", "to": ["paid"]},
                            ],
                        },
                    },
                    "queries": [
                        {
                            "key": "open_bills",
                            "label": "Open bills",
                            "entity": BILL,
                            "of": PARTY,
                            "tool": "find",
                            "arguments": {
                                "type": BILL,
                                "where": [["payer", "in", "{record_ids}"]],
                                "columns": ["title", "sum"],
                            },
                        }
                    ],
                },
            }
        ]
    },
}

Change = Callable[[dict[str, Any], dict[str, Any]], object]


def _parsed(change: Change = lambda connection, world: None) -> Any:
    """The example's connection, after `change(connection, world)`."""
    data = copy.deepcopy(BASE)
    connection = data["tool_pack"]["connections"][0]
    change(connection, connection["world"])
    manifest = parse_manifest(data)
    assert manifest.tool_pack is not None
    return manifest.tool_pack.connections[0]


def test_the_example_is_accepted_and_reads_the_same_when_stored() -> None:
    parsed = _parsed()
    stored = parsed.model_dump(mode="json")
    assert WorldDecl.model_validate(stored["world"]) == parsed.world
    bill = parsed.world.entities[BILL]
    assert bill.fields == ["at", "born", "payer", "state", "sum", "title"]


def test_only_what_is_set_is_stored() -> None:
    """An attribute added later must change no stored manifest and no hash, or
    the release before it could not read one after a rollback."""

    def without_defaults(_: dict[str, Any], world: dict[str, Any]) -> None:
        world["entities"][PARTY].update(facts=[], due=None, roles=[])
        world["entities"][BILL]["events"][0].update(field="", to=[])

    plain = _parsed().model_dump(mode="json")["world"]
    assert plain == BASE["tool_pack"]["connections"][0]["world"]
    assert _parsed(without_defaults).model_dump(mode="json")["world"] == plain


def test_a_later_attribute_changes_no_hash() -> None:
    class Later(LinkDecl):
        weight: int = 0

    link = {"field": "payer", "kind": "belongs_to", "entity": PARTY}
    assert Later.model_validate(link).model_dump(mode="json") == link
    assert Later.model_validate({**link, "weight": 1}).model_dump(mode="json")["weight"] == 1


def _entity(name: str, /, **more: Any) -> Change:
    return lambda _, world: world["entities"][name].update(more)


def _query(**more: Any) -> Change:
    return lambda _, world: world["queries"][0].update(more)


def _arguments(**more: Any) -> Change:
    return lambda _, world: world["queries"][0]["arguments"].update(more)


def _page(**more: Any) -> Change:
    return lambda _, world: world["page"].update(more)


ASKED = ["payer", "in", "{record_ids}"]
NOT_ASKED = r"exactly one condition \[link to 'of', \"in\", \"\{record_ids\}\"\]"


def _with_relation(
    connection: dict[str, Any], world: dict[str, Any], shows: dict[str, str]
) -> None:
    """The bill keeps the text of a field that points to another record."""
    connection["data_fields"][BILL].append("stage")
    connection["relation_fields"][BILL].append("stage")
    world["entities"][BILL].update(facts=["stage"], shows=shows)


def _with_second_filter(connection: dict[str, Any]) -> None:
    for known in ("path_arguments", "filter_arguments"):
        connection[known].append("also")


REFUSED: dict[str, tuple[Change, str]] = {
    "an entity without a data area": (
        lambda _, world: world["entities"].update(secret=world["entities"][PARTY]),
        "'secret' has no data area",
    ),
    "a name that is not released": (_entity(BILL, name="margin"), r"data_fields: \['margin'\]"),
    "a fact that is not released": (_entity(BILL, facts=["margin"]), r"\['margin'\]"),
    "a key that is not released": (_entity(PARTY, keys={"mail": "mail"}), r"\['mail'\]"),
    "a condition on a field that is not released": (
        _entity(BILL, open_when=[["margin", ">", 0]]),
        r"\['margin'\]",
    ),
    "a kind by a field that is not released": (
        _entity(BILL, kind_when={"margin": {"0": "gift"}}),
        r"\['margin'\]",
    ),
    "a link's condition on a field that is not released": (
        _entity(
            BILL,
            roles=[],
            links=[
                {
                    "field": "payer",
                    "kind": "belongs_to",
                    "entity": PARTY,
                    "when": [["margin", ">", 0]],
                }
            ],
        ),
        r"\['margin'\]",
    ),
    "a part's condition on a field that is not released": (
        _entity(
            PARTY,
            part_of={
                "when": [["margin", ">", 0]],
                "kind": "address",
                "field": "above",
                "entity": PARTY,
            },
        ),
        r"\['margin'\]",
    ),
    "a searched field that is not released": (
        _entity(BILL, found_by=["title", "margin"]),
        r"found by fields missing in data_fields: \['margin'\]",
    ),
    "a searched field of another area": (
        _entity(BILL, found_by=["payer_mail"]),
        r"another data area: \['payer_mail'\]",
    ),
    "a link that is searched": (
        _entity(BILL, found_by=["payer"]),
        r"links as plain values: \['payer'\]",
    ),
    "a field that needs a further area": (
        _entity(BILL, facts=["payer_mail"]),
        r"another data area: \['payer_mail'\]",
    ),
    "a list tool that changes something": (
        lambda _, world: world.update(list_tool="change"),
        "'change' is not one of the tools in scopes.read",
    ),
    "a query's tool that changes something": (
        _query(tool="change"),
        "'change' is not one of the tools in scopes.read",
    ),
    "tools nobody sorted into reads": (
        lambda connection, _: connection.update(scopes=["find", "peek"]),
        "'find' is not one of the tools in scopes.read",
    ),
    "a query whose area cannot be told": (_arguments(columns=["margin"]), "cannot be told"),
    "a query with an argument agents are refused": (_arguments(mode="all"), "cannot be told"),
    "a query that needs a further area": (
        _arguments(columns=["title", "payer_mail"]),
        r"touches \['accounting', 'contacts'\], not just 'accounting'",
    ),
    "a query for another entity than it says": (
        _query(entity=PARTY),
        "asks for 'bill', not 'party'",
    ),
    "a query for an undeclared entity": (_query(entity="note"), r"undeclared entities: \['note'\]"),
    "a query about an undeclared entity": (_query(of="note"), r"undeclared entities: \['note'\]"),
    "another variable": (
        _arguments(where=[ASKED, ["title", "=", "{user}"]]),
        r"only variable.*\{user\}",
    ),
    "the id of one record": (
        _arguments(where=[["payer", "=", "{record_id}"]]),
        r"only variable.*\{record_id\}",
    ),
    "a variable inside a text": (
        _arguments(where=[ASKED, ["title", "=", "x {record_ids}"]]),
        "only variable",
    ),
    "a variable as a key": (_arguments(**{"{record_ids}": 1}), "only variable"),
    "a query about no record": (_arguments(where=[]), NOT_ASKED),
    "a query for all but the record's": (
        _arguments(where=[["payer", "not in", "{record_ids}"]]),
        NOT_ASKED,
    ),
    "ids compared as one": (_arguments(where=[["payer", "=", "{record_ids}"]]), NOT_ASKED),
    "ids in a list of their own": (
        _arguments(where=[["payer", "in", ["{record_ids}"]]]),
        NOT_ASKED,
    ),
    "a query the record only widens": (
        _arguments(where=["|", ASKED, ["sum", ">", 0]]),
        NOT_ASKED,
    ),
    "a query that denies the record": (_arguments(where=["!", ASKED]), NOT_ASKED),
    "a query that asks twice": (_arguments(where=[ASKED, ASKED]), NOT_ASKED),
    "ids as another argument": (_arguments(count="{record_ids}"), NOT_ASKED),
    "ids only as another argument": (_arguments(where=[], count="{record_ids}"), NOT_ASKED),
    "ids compared with a field that is no link": (
        _arguments(where=[["title", "in", "{record_ids}"]]),
        NOT_ASKED,
    ),
    "ids compared with a link to something else": (_query(of=BILL), NOT_ASKED),
    "ids in a filter that is not the page's": (
        lambda connection, world: (
            _with_second_filter(connection),
            world["queries"][0]["arguments"].update(where=[], also=[ASKED]),
        ),
        NOT_ASKED,
    ),
    "another tool where two filters are known": (
        lambda connection, world: (
            _with_second_filter(connection),
            world["queries"][0].update(tool="peek"),
        ),
        r"'peek' .*which filter .*: \['also', 'where'\]",
    ),
    "a query with an incomplete filter": (
        _arguments(where=["&", ASKED]),
        "not a complete filter",
    ),
    "two queries with one key": (
        lambda _, world: world["queries"].append(world["queries"][0]),
        "two queries have one key",
    ),
    "a link to an undeclared entity": (
        _entity(BILL, roles=[], links=[{"field": "payer", "kind": "belongs_to", "entity": "note"}]),
        r"links to undeclared entities: \['note'\]",
    ),
    "a part of an undeclared entity": (
        _entity(
            PARTY,
            part_of={
                "when": [["sort", "=", "address"]],
                "kind": "address",
                "field": "above",
                "entity": "note",
            },
        ),
        r"links to undeclared entities: \['note'\]",
    ),
    "a place the login does not have": (
        lambda _, world: world.update(place=["address", "host"]),
        r"no plain field of the login type: \['host'\]",
    ),
    "a place the login keeps as a secret": (
        lambda _, world: world.update(place=["address", "token"]),
        r"no plain field of the login type: \['token'\]",
    ),
    "no place although the login has plain fields": (
        lambda _, world: world.update(place=[]),
        "needs a place",
    ),
    "no place and a login type nobody declares": (
        lambda connection, world: (world.update(place=[]), connection.update(credential_type="x")),
        "needs a place",
    ),
    "a role of a field that is no link": (
        _entity(BILL, roles=[{"role": "customer", "field": "title"}]),
        "roles of fields that are no links",
    ),
    "an event of a field that is not kept": (
        _entity(BILL, events=[{"what": "paid", "field": "title"}]),
        "neither the status nor a fact",
    ),
    "a word for a field that is not kept": (
        _entity(BILL, shown_as={"born": {"label": "Born"}}),
        "no status or fact, and that no query reads",
    ),
    "a currency that is not kept": (
        _entity(BILL, shown_as={"sum": {"label": "Sum", "type": "money", "currency": "unit"}}),
        "currencies that are no facts",
    ),
    "a currency of a text": (
        _entity(BILL, shown_as={"sum": {"label": "Sum", "currency": "sum"}}),
        "only a field of the type 'money'",
    ),
    "a type nobody can show": (
        _entity(BILL, shown_as={"sum": {"label": "Sum", "type": "picture"}}),
        "'text', 'date', 'money' or 'number'",
    ),
    "a change without a field": (_entity(BILL, events=[{"what": "paid"}]), "names the field"),
    "a link compared with a text": (
        _entity(PARTY, only_when_linked=[["above", "=", "Acme"]]),
        "cannot be placed",
    ),
    "a list compared with =": (_entity(BILL, open_when=[["state", "=", ["a"]]]), "a single value"),
    "a single value compared with in": (_entity(BILL, open_when=[["state", "in", "a"]]), "a list"),
    "a misspelt argument of the list tool": (_page(limit="maximum"), "cannot be placed"),
    "an argument that is fixed as well": (_page(fixed={"where": []}), "named twice, or fixed"),
    "a fixed argument no list classifies": (
        _page(fixed={"include": "all"}),
        r"fixed arguments .*: \['include'\]",
    ),
    "a fixed argument that names fields": (
        lambda connection, world: (
            connection["path_arguments"].append("groups"),
            connection["refused_arguments"]["find"].append("groups"),
            world["page"].update(fixed={"groups": "title"}),
        ),
        r"fixed arguments .*: \['groups'\]",
    ),
    "a fixed argument that writes": (
        lambda connection, world: (
            connection.update(value_arguments=["values"]),
            connection["plain_arguments"].append("values"),
            world["page"].update(fixed={"values": "x"}),
        ),
        r"fixed arguments .*: \['values'\]",
    ),
    "a fixed list of names": (_page(fixed={"mode": ["margin"]}), "only plain settings"),
    "a fixed list of names in a table": (
        _page(fixed={"mode": {"also": ["margin"]}}),
        "only plain settings",
    ),
    "a fixed list written as a text": (
        lambda connection, world: (
            connection["plain_arguments"].append("note"),
            world["page"].update(fixed={"note": ' ["margin"]'}),
        ),
        "only plain settings",
    ),
    "a fixed word for what agents are refused": (
        _page(fixed={"mode": "margin"}),
        r"only plain settings.*: \['mode'\]",
    ),
    "a fixed word in a table for what agents are refused": (
        _page(fixed={"mode": {"by": "margin"}}),
        r"only plain settings.*: \['mode'\]",
    ),
    "a fixed word for a plain argument agents are refused": (
        lambda connection, world: (
            connection["plain_arguments"].append("mode"),
            world["page"].update(fixed={"mode": "margin"}),
        ),
        r"only plain settings.*: \['mode'\]",
    ),
    "a leave_out that lacks a condition": (
        _entity(PARTY, leave_out=["|", ["is_staff", "=", False]]),
        "not a complete filter",
    ),
    "a leave_out of an operator alone": (_entity(PARTY, leave_out=["!"]), "not a complete filter"),
    "a leave_out that is no filter": (
        _entity(PARTY, leave_out=[5, {"is_staff": False}]),
        "not a complete filter",
    ),
    "a leave_out with half a condition": (
        _entity(PARTY, leave_out=[["is_staff", "="]]),
        "not a complete filter",
    ),
    "a link as the name": (_entity(BILL, name="payer"), r"links as plain values: \['payer'\]"),
    "a link as a due date": (_entity(BILL, due="payer"), r"links as plain values: \['payer'\]"),
    "a link as a key": (
        _entity(BILL, keys={"mail": "payer"}),
        r"links as plain values: \['payer'\]",
    ),
    "a relation as the name of a part": (
        lambda _, world: world["entities"][PARTY]["part_of"].update(name="above"),
        r"links as plain values: \['above'\]",
    ),
    "a link as a fact": (_entity(BILL, facts=["payer"]), r"keeps the text of links: \['payer'\]"),
    "a link as the status": (
        _entity(BILL, status="payer", events=[]),
        r"keeps the text of links: \['payer'\]",
    ),
    "a link nobody knows as a relation as a fact": (
        lambda connection, world: (
            connection["relation_fields"].pop(BILL),
            world["entities"][BILL].update(facts=["payer"]),
        ),
        r"keeps the text of links: \['payer'\]",
    ),
    "a relation as a fact without its target": (
        lambda connection, world: _with_relation(connection, world, {}),
        r"`shows` has to say .*: \['stage'\]",
    ),
    "a relation to a record of the map as a fact": (
        lambda connection, world: _with_relation(connection, world, {"stage": PARTY}),
        r"another data area or of the map: \['stage'\]",
    ),
    "a relation to another area as a fact": (
        lambda connection, world: _with_relation(connection, world, {"stage": "note"}),
        r"another data area or of the map: \['stage'\]",
    ),
    "a target of a field that is not kept": (
        _entity(BILL, shows={"title": "x"}),
        r"`shows` names fields .*: \['title'\]",
    ),
    "a list tool that reads and changes": (
        lambda connection, _: connection["scopes"]["modify"].append("find"),
        "'find' is not one of the tools in scopes.read",
    ),
    "an optional field that is not released": (
        _entity(BILL, facts=["margin"], optional=["margin"]),
        r"data_fields: \['margin'\]",
    ),
    "an optional field nobody reads": (
        _entity(BILL, optional=["payer_mail"]),
        r"cannot be optional: \['payer_mail'\]",
    ),
    **{
        f"an optional {what}": (_entity(BILL, optional=[field]), "cannot be optional")
        for what, field in {"name": "title", "change time": "at", "creation": "born"}.items()
    },
    "an optional link": (_entity(BILL, optional=["payer"]), r"cannot be optional: \['payer'\]"),
    "an optional field that says what a record is": (
        _entity(PARTY, optional=["sort"]),
        r"cannot be optional: \['sort'\]",
    ),
    "a word that is no kind": (_entity(BILL, kind="Big Bill"), "should match pattern"),
    "an unknown attribute": (_entity(BILL, nmae="title"), "Extra inputs"),
}


@pytest.mark.parametrize("name", REFUSED)
def test_is_refused(name: str) -> None:
    change, said = REFUSED[name]
    with pytest.raises(ManifestError, match=said):
        _parsed(change)


def test_a_relation_that_is_no_record_of_the_map_may_be_a_fact() -> None:
    """A country, or a stage of the same area."""
    for target in ("country", "phase"):

        def change(connection: dict[str, Any], world: dict[str, Any], to: str = target) -> None:
            connection["data_areas"]["phase"] = "accounting"
            connection["data_fields"]["phase"] = ["title"]
            _with_relation(connection, world, {"stage": to})

        assert _parsed(change).world.entities[BILL].facts == ["stage"]


@pytest.mark.parametrize(
    "leave_out",
    [
        [],
        ["|", ["a", "=", 1], ["b.c", "in", [1, 2]]],
        [["a", "=", 1], "|", "!", ["b", "=", 1], "&", ["c", "=", 1], ["d", "=", 1]],
    ],
)
def test_a_complete_leave_out_is_accepted(leave_out: list[Any]) -> None:
    party = _parsed(_entity(PARTY, leave_out=leave_out)).world.entities[PARTY]
    assert party.leave_out == leave_out


@pytest.mark.parametrize(
    "fixed",
    [{}, {"mode": {"all": True, "of": [1, 2]}}, {"skip_note": "yes"}, {"skip_note": {"as": "yes"}}],
)
def test_a_fixed_setting_is_accepted(fixed: dict[str, Any]) -> None:
    def change(connection: dict[str, Any], world: dict[str, Any]) -> None:
        connection["plain_arguments"].append("skip_note")
        world["page"].update(fixed=fixed)

    assert _parsed(change).world.page.fixed == fixed


def test_the_source_can_be_asked_without_optional_fields() -> None:
    bill = _parsed(_entity(BILL, optional=["state", "sum"])).world.entities[BILL]
    assert bill.fields == ["at", "born", "payer", "state", "sum", "title"]
    assert bill.required_fields == ["at", "born", "payer", "title"]


def test_a_link_within_one_thing_does_not_bring_the_other_record_in() -> None:
    """A private person with an address below would come in through that one."""

    def names(kind: str) -> bool:
        link = {"field": "above", "kind": kind, "entity": PARTY}
        return LinkDecl.model_validate(link).names_another

    assert {kind: names(kind) for kind in get_args(LinkKind)} == {
        "works_at": False,
        "part_of": False,
        "belongs_to": True,
        "concerns": True,
    }


def test_the_filters_for_a_kind_hold_for_all_of_it() -> None:
    entities = _parsed().world.entities
    party, bill = entities[PARTY], entities[BILL]
    # Not those that would be one if they were no address.
    none = [["sort", "!=", "address"]], [["above", "=", False]]
    assert party.filters_for("person") == [[["sort", "=", "human"], *one] for one in none]
    assert party.filters_for("company") == [[["sort", "!=", "human"], *one] for one in none]
    assert party.filters_for("address") == [[["sort", "=", "address"], ["above", "!=", False]]]
    assert (bill.filters_for("invoice"), bill.filters_for("deal")) == ([[]], [])


def test_a_name_is_found_by_every_word_in_any_of_its_fields() -> None:
    world = _parsed(_entity(BILL, found_by=["title", "state"])).world
    assert world.entities[BILL].named(["a", "b"], "has") == [
        "&",
        *("|", ["title", "has", "a"], ["state", "has", "a"]),
        *("|", ["title", "has", "b"], ["state", "has", "b"]),
    ]
    assert world.entities[PARTY].named(["a"], "has") == [["title", "has", "a"]]
    assert world.entities[PARTY].kinds == {"company", "person", "address"}


def test_leave_out_alone_may_name_what_is_not_released() -> None:
    """It only narrows, and its field is not among those that are fetched."""
    connection = _parsed()
    party = connection.world.entities[PARTY]
    assert party.leave_out == [["is_staff", "=", False]]
    assert "is_staff" not in connection.data_fields[PARTY]
    assert "is_staff" not in party.fields


def test_a_connection_with_an_address_of_its_own_needs_no_place() -> None:
    def change(connection: dict[str, Any], world: dict[str, Any]) -> None:
        connection.update(server_url="https://example.test", transport="http")
        world.update(place=[])

    assert _parsed(change).world.place == []


def test_a_login_of_secrets_only_needs_no_place() -> None:
    data = copy.deepcopy(BASE)
    data["credential_types"][0]["fields"].pop(0)
    data["tool_pack"]["connections"][0]["world"]["place"] = []
    parse_manifest(data)


def test_a_page_is_refused_to_an_agent_only_for_what_core_adds() -> None:
    connection = _parsed()
    page = connection.world.page
    asked = page.arguments(BILL, fields=["id", "title"], where=[], order="at,id", limit=50)
    assert declared_call_areas(connection, "find", asked) == frozenset({"accounting"})
    assert declared_call_areas(connection, "find", {**asked, **page.fixed}) is None


def test_a_query_is_filled_with_the_ids_as_they_are() -> None:
    query = _parsed().world.queries[0]
    assert query.call_arguments([7, 8])["where"] == [["payer", "in", [7, 8]]]
    assert query.call_arguments(["a7"])["where"] == [["payer", "in", ["a7"]]]
    assert query.arguments["where"] == [ASKED]


def test_a_query_about_nothing_is_never_filled() -> None:
    with pytest.raises(ValueError, match="no record"):
        _parsed().world.queries[0].call_arguments([])


def test_a_query_with_another_tool_may_use_the_only_filter() -> None:
    assert _parsed(_query(tool="peek")).world.queries[0].tool == "peek"


def test_the_page_says_which_of_two_filters_the_list_tool_reads() -> None:
    query = _parsed(lambda connection, _: _with_second_filter(connection)).world.queries[0]
    assert query.arguments["where"] == [ASKED]


def test_a_query_may_join_further_conditions() -> None:
    where = ["&", ASKED, "|", ["sum", ">", 0], ["state", "=", "new"], ["title", "!=", ""]]
    assert _parsed(_arguments(where=where)).world.queries[0].arguments["where"] == where


@pytest.mark.parametrize("word", ["a", "Course", "1course", "course\n", "c" * 32, ""])
def test_a_kind_of_its_own_is_one_plain_word(word: str) -> None:
    kinds: TypeAdapter[Any] = TypeAdapter(Kind)
    assert kinds.validate_python("course") == "course"
    with pytest.raises(ValidationError):
        kinds.validate_python(word)


def test_the_key_rules_are_those_of_the_table() -> None:
    checks = [
        c
        for c in WorldKey.metadata.tables["world_key"].constraints
        if isinstance(c, CheckConstraint)
    ]
    (rule,) = [str(c.sqltext) for c in checks if c.name == "ck_world_key_rule"]
    names = TypeAdapter(KeyRule).json_schema()["enum"]
    assert rule == f"rule IN ({','.join(repr(name) for name in names)})"
