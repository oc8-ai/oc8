"""How a capa's records translate to the map: `[connections.world]` in its
`tool_pack.toml`, and the checks it has to pass when the manifest is parsed.

Core names no system and no kind of record of one. Everything declared here is
fetched with the organisation's login and shown by the area of its entity, so a
declaration may name only what a right on that area covers anyway
(`ToolPackConnection.data_areas` and `data_fields`).

What a system has to offer today, through one list tool of its capa:

- whole numbers as ids, and a new record gets a higher one than all before it;
- with every page, how many records the filter finds in all;
- on every kind of record the time of its last change, to filter and order by;
- filters as a list of `[field, operator, value]` that all have to hold, with the
  operators of `Test` and `contains`, and `"|"` or `"&"` before the two it joins.

This is not checked when the manifest is parsed: a system without one of these, with
texts for ids for example, fails while it is read. It needs work in core first.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
    model_validator,
)

if TYPE_CHECKING:
    from oc8.capas.manifest import CredentialTypeSpec, ToolPackConnection

#: What a record is to oc8. Any other word of the form below is a capa's own.
CoreKind = Literal[
    "company",
    "person",
    "deal",
    "order",
    "invoice",
    "ticket",
    "project",
    "task",
    "appointment",
    "document",
    "product",
]
Kind = CoreKind | Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,30}$")]
#: `works_at` and `part_of` say what a thing is within its system, before records
#: of several systems are compared; the others only connect two things.
LinkKind = Literal["works_at", "part_of", "belongs_to", "concerns"]
#: The rules of `ck_world_key_rule`.
KeyRule = Literal["vat", "mail", "domain"]
#: The kinds of link inside one thing: a company with its people and addresses.
WITHIN_A_THING: Final = frozenset({"works_at", "part_of"})
Role = Literal["customer", "supplier"]
#: What an event says (`WorldEvent.what`).
EventCode = Literal[
    "created", "status_changed", "confirmed", "won", "paid", "done", "cancelled", "closed"
]

Name = Annotated[str, StringConstraints(min_length=1)]
#: A text for people: English, translated by the capa's `i18n/*.po` like every
#: other text of a manifest (see `ToolLabel`).
LocalizedText = Name
Scalar = bool | int | float | str
#: `[field, operator, compared value]`, as in a filter of the source: core tests
#: a fetched record with it and also asks the source for those it holds for.
#: `false` stands for an empty field.
Test = tuple[Name, Literal["=", "!=", "<", "<=", ">", ">=", "in", "not in"], Scalar | list[Scalar]]
#: Holds when every test does.
Condition = Annotated[list[Test], Field(min_length=1)]

#: What holds just where the other does not, also for an empty field.
_OPPOSITE: Final = {"=": "!=", "!=": "=", "in": "not in", "not in": "in"}

#: The one variable of a checked query, always a whole value: the ids of the
#: record asked about and, for a company, of its addresses and people the asker
#: may see. An invoice often goes to one of those.
RECORD_IDS: Final = "{record_ids}"


def _fields_of(*conditions: Condition | None) -> set[str]:
    return {field for condition in conditions for field, _, _ in condition or []}


def complete_filter(filter_: Sequence[Any]) -> list[tuple[list[Any], bool]]:
    """The conditions of a complete filter in the source's form (operators stand
    before what they join), each with whether every record found meets it: it is
    under no `|` or `!`. Raises ValueError for a filter that lacks a condition,
    which would take the next one put behind it."""
    found: list[tuple[list[Any], bool]] = []
    missing: list[bool] = []
    for item in filter_:
        always = missing.pop() if missing else True
        if item in ("&", "|", "!"):
            missing += [always and item == "&"] * (1 if item == "!" else 2)
        elif _is_condition(item):
            found.append((item, always))
        else:
            raise ValueError(f"not a complete filter: {item!r} is no condition")
    if missing:
        raise ValueError(f"not a complete filter: it lacks {len(missing)} condition(s)")
    return found


def either(filters: Sequence[Sequence[Any]]) -> list[Any]:
    """The filter that holds where one of these does; each is one joined condition."""
    return [*["|"] * (len(filters) - 1), *(item for one in filters for item in one)]


def all_of(filters: Sequence[Sequence[Any]]) -> list[Any]:
    """The filter that holds where all of these do, as one joined condition."""
    return [*["&"] * (len(filters) - 1), *(item for one in filters for item in one)]


def any_of(fields: Sequence[str], operator: str, value: Any) -> list[Any]:
    return either([[[field, operator, value]] for field in fields])


def _is_condition(item: Any) -> bool:
    if not isinstance(item, list) or len(item) != 3 or not (item[0] and item[1]):
        return False
    compared = item[2] if isinstance(item[2], list) else [item[2]]
    named = isinstance(item[0], str) and isinstance(item[1], str)
    return named and all(isinstance(value, bool | int | float | str) for value in compared)


def _is_plain_setting(value: Any, *, words: bool) -> bool:
    """A number, true or false, a list of these, with `words` a word, or a table
    of all that: nothing that could list fields or write values."""
    if isinstance(value, Mapping):
        return all(
            _is_plain_setting(item, words=words) and not isinstance(item, Mapping)
            for item in value.values()
        )
    if isinstance(value, list):
        return all(isinstance(item, bool | int | float) for item in value)
    if isinstance(value, str):
        # The server may read a text as the JSON it holds.
        return words and not value.strip().startswith(("[", "{", '"'))
    return isinstance(value, bool | int | float)


class _Declared(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_serializer(mode="wrap")
    def _dump_only_what_is_set(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A manifest is stored and hashed as it dumps, and unknown keys are
        refused: see `oc8.capas.manifest._omit_defaults`. Here it holds for every
        attribute, also for one added later."""
        out: dict[str, Any] = handler(self)
        for name, field in type(self).model_fields.items():
            if field.is_required():
                continue
            if getattr(self, name) == field.get_default(call_default_factory=True):
                out.pop(name, None)
        return out

    @model_validator(mode="after")
    def _lists_are_compared_as_lists(self) -> _Declared:
        for name in type(self).model_fields:
            if name in ("when", "open_when", "archived_when", "only_when_linked"):
                for field, operator, value in getattr(self, name) or []:
                    if isinstance(value, list) != (operator in ("in", "not in")):
                        raise ValueError(
                            f"{name}: '{field}' {operator!r} takes "
                            + ("a single value" if isinstance(value, list) else "a list")
                        )
        return self


class LinkDecl(_Declared):
    """`field` names a record of `entity`. `when`: only on records it holds for.

    A source may answer such a field with the other record's name beside its id.
    Of a field declared here, in a role or in a part only the ID is ever kept:
    the name belongs to the other record and its area, and that record may be one
    `leave_out` holds back."""

    field: Name
    kind: LinkKind
    entity: Name
    when: Condition | None = None

    @property
    def names_another(self) -> bool:
        """Whether this link by itself brings in a record that waits for one
        (`EntityDecl.only_when_linked`)."""
        return self.kind not in WITHIN_A_THING


class RoleDecl(_Declared):
    """To this record, the one its link `field` names is a customer or supplier.
    Kept with THIS record: an invoice makes somebody a customer, and only who may
    see the invoice may learn it."""

    role: Role
    field: Name
    when: Condition | None = None


class PartDecl(_Declared):
    """Records that are no thing of their own but part of the one `field` names,
    as an address is of its company. Where `when` holds, the record is a `kind`
    with a `part_of` link and nothing else: no other link, no role, no key."""

    when: Condition
    kind: Kind
    field: Name
    entity: Name
    #: Its name, where that is another field than the entity's.
    name: str = ""


class EventDecl(_Declared):
    """Without `field`: the record was created. Otherwise `field`, which the map
    has to keep (the status or a fact), changed to one of `to`, or at all. From one
    of `to` to another is no event: it has already happened."""

    what: EventCode
    field: str = ""
    to: list[Scalar] = []

    @model_validator(mode="after")
    def _created_or_a_change(self) -> EventDecl:
        if (self.what == "created") == bool(self.field) or (self.to and not self.field):
            raise ValueError("an event is either 'created' or names the field that changed")
        return self


#: `date`: a day or a time.
FactType = Literal["text", "date", "money", "number"]


class FieldDecl(_Declared):
    """How a status or a fact reads to people."""

    label: LocalizedText
    type: FactType = "text"
    #: Of an amount: the fact that holds its currency. It is shown with it, and no more
    #: by itself.
    currency: str = ""
    #: What the values of a choice are called; a value as JSON writes it, as in
    #: `EntityDecl.kind_when`. One that is missing is shown as it is.
    values: dict[Name, LocalizedText] = {}

    @model_validator(mode="after")
    def _only_an_amount_has_a_currency(self) -> FieldDecl:
        if self.currency and self.type != "money":
            raise ValueError("only a field of the type 'money' has a currency")
        return self


class EntityDecl(_Declared):
    """One kind of record of the system. All names are fields of the record."""

    kind: Kind
    #: Field -> value -> kind, the first that fits; the value as JSON writes it
    #: ("true"). Texts, true and false only: the source is asked for a number as a text
    #: (`filters_for`).
    kind_when: dict[str, dict[str, Kind]] = {}
    name: Name
    changed: Name
    created: Name
    #: Where the source can look for the name. Empty: in `name` itself. Fields of the
    #: same data area, for a name that the source puts together and cannot filter by.
    found_by: list[Name] = []
    status: Name | None = None
    #: None: this kind of record is neither open nor closed.
    open_when: Condition | None = None
    archived_when: Condition | None = None
    due: Name | None = None
    facts: list[Name] = []
    #: What the status or a fact points to, where it is a relation (a country, a
    #: stage): its text is kept with this record, so it may be no record of the
    #: map and of no other data area.
    shows: dict[Name, Name] = {}
    #: What people read for the status, the facts and what queries read. One without a
    #: word is shown by its own name.
    shown_as: dict[Name, FieldDecl] = {}
    keys: dict[KeyRule, Name] = {}
    links: list[LinkDecl] = []
    roles: list[RoleDecl] = []
    part_of: PartDecl | None = None
    #: Fields that not every version of the source has. It may be asked without
    #: them (`required_fields`). A condition that tests a missing one is not
    #: known, whatever its other tests say, and is no filter to ask with: neither
    #: open nor closed, not archived, no role. An event of a missing field does
    #: not happen.
    optional: list[Name] = []
    #: Records it holds for come only when another record names them by a link that
    #: `names_another`. A person or an address below one never brings it in by
    #: itself (`works_at`, `part_of`). But when another record names that person or
    #: address, the one it belongs to comes in as well.
    only_when_linked: Condition | None = None
    #: Added to EVERY request for this entity, one by id included, in the
    #: source's own form: what it does not let through stays out. Core adds it
    #: last, behind every other condition, and it is a complete filter, so it can
    #: only narrow. Its fields need not be released, as they are never fetched.
    leave_out: list[Any] = []
    events: list[EventDecl] = []

    @property
    def fields(self) -> list[str]:
        """Every field the map reads, sorted: what to ask the source for."""
        part = self.part_of
        named = {self.name, self.changed, self.created, *self.kind_when, *self.facts}
        named |= {name for name in (self.status, self.due) if name}
        named |= set(self.keys.values())
        named |= _fields_of(self.open_when, self.archived_when, self.only_when_linked)
        pointing: list[LinkDecl | RoleDecl] = [*self.links, *self.roles]
        for declared in pointing:
            named |= {declared.field} | _fields_of(declared.when)
        if part is not None:
            named |= {part.field, part.name or self.name} | _fields_of(part.when)
        return sorted(named)

    @property
    def required_fields(self) -> list[str]:
        """`fields` without the optional ones."""
        return [name for name in self.fields if name not in self.optional]

    @property
    def name_fields(self) -> list[str]:
        """What says which record it is and of what kind, and nothing more of it."""
        named = {self.name, self.changed, *self.kind_when}
        if self.part_of is not None:
            named |= {self.part_of.name or self.name} | _fields_of(self.part_of.when)
        return sorted(named)

    @property
    def kinds(self) -> frozenset[str]:
        """What its records may be."""
        some = {self.kind, *(kind for by in self.kind_when.values() for kind in by.values())}
        return frozenset(some | ({self.part_of.kind} if self.part_of else set()))

    def filters_for(self, kind: str) -> list[list[Any]]:
        """Conditions of which one holds for every record of the kind. It may hold for
        others too."""
        by = [
            (name, True if value == "true" else False if value == "false" else value, to)
            for name, kinds in self.kind_when.items()
            for value, to in kinds.items()
        ]
        found: list[list[Any]] = [[[name, "=", value]] for name, value, to in by if to == kind]
        parted: list[list[Any]] = []
        if kind == self.kind:
            found.append([[name, "!=", value] for name, value, to in by if to != kind])
        # A part is none, whatever else it says: there may be many more of these.
        for name, operator, value in self.part_of.when if self.part_of is not None else ():
            if (opposite := _OPPOSITE.get(operator)) is None:
                parted = []
                break
            parted += [[*one, [name, opposite, value]] for one in found]
        found = parted or found
        if self.part_of is not None and kind == self.part_of.kind:
            found.append([list(test) for test in self.part_of.when])
        return found

    def named(self, words: Sequence[str], contains: str) -> list[Any]:
        """The filter for the records whose name holds every one of `words`, by the
        operator `contains`. An address's other name is not looked at: the system puts it
        together."""
        return all_of([any_of(self.found_by or [self.name], contains, word) for word in words])

    @property
    def optional_keys(self) -> frozenset[str]:
        """The rules whose value is in an optional field."""
        return frozenset(rule for rule, name in self.keys.items() if name in self.optional)

    @property
    def open_fields(self) -> frozenset[str]:
        """What says whether a record is open."""
        return frozenset(_fields_of(self.open_when))

    def without_optional(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """The status, facts, due date and so on of a stored `record` as somebody has
        them who may not read the optional fields."""
        lost = set(self.optional)
        roles = {role.role for role in self.roles if not _fields_of(role.when) & lost}
        return {
            "status": None if self.status in lost else record["status"],
            "due_on": None if self.due in lost else record["due_on"],
            "is_open": None if _fields_of(self.open_when) & lost else record["is_open"],
            "archived": not _fields_of(self.archived_when) & lost and record["archived"],
            "facts": {name: value for name, value in record["facts"].items() if name not in lost},
            "roles": [role for role in record["roles"] if role in roles],
        }

    @model_validator(mode="after")
    def _optional_fields_decide_nothing(self) -> EntityDecl:
        """Without one it must still be clear which record this is, what it is
        and whether it may come in."""
        needed = {self.name, self.changed, self.created, *self.kind_when}
        needed |= _fields_of(self.only_when_linked)
        for link in self.links:
            needed |= {link.field} | _fields_of(link.when)
        if self.part_of is not None:
            needed |= {self.part_of.field, self.part_of.name} | _fields_of(self.part_of.when)
        if bad := sorted(name for name in self.optional if name in needed):
            raise ValueError(f"fields that cannot be optional: {bad}")
        if bad := sorted(set(self.optional) - set(self.fields)):
            raise ValueError(f"fields nobody reads cannot be optional: {bad}")
        return self

    @model_validator(mode="after")
    def _leave_out_only_narrows(self) -> EntityDecl:
        try:
            complete_filter(self.leave_out)
        except ValueError as exc:
            raise ValueError(f"leave_out is {exc}") from None
        return self

    @model_validator(mode="after")
    def _refers_to_what_it_keeps(self) -> EntityDecl:
        linked = {link.field for link in self.links}
        if stray := sorted({role.field for role in self.roles} - linked):
            raise ValueError(f"roles of fields that are no links: {stray}")
        kept = {self.status, *self.facts}
        if lost := sorted(e.field for e in self.events if e.field and e.field not in kept):
            raise ValueError(f"events of fields that are neither the status nor a fact: {lost}")
        currencies = {one.currency for one in self.shown_as.values() if one.currency}
        if stray := sorted(currencies - set(self.facts)):
            raise ValueError(f"currencies that are no facts: {stray}")
        return self


class QueryDecl(_Declared):
    """A question about one record that the system answers live."""

    key: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$")]
    label: LocalizedText
    #: What it finds; the call reaches this entity's area and no other.
    entity: Name
    #: The entity whose record is asked about. The call's filter holds exactly one
    #: `[link to it, "in", "{record_ids}"]` that everything found has to meet.
    of: Name
    tool: Name
    arguments: dict[str, Any]

    def call_arguments(self, record_ids: Sequence[int | str]) -> dict[str, Any]:
        """The arguments of the call, the ids as the source's filters take them (a
        number stays a number). Raises ValueError for none: what a source finds
        for an empty list is its own affair."""
        if not record_ids:
            raise ValueError(f"query '{self.key}' was asked about no record")
        filled: dict[str, Any] = _filled(self.arguments, list(record_ids))
        return filled


class PageDecl(_Declared):
    """How the list tool is asked for a page, and how its answer reads."""

    #: Names of the tool's arguments.
    entity: Name
    filter: Name
    fields: Name
    order: Name
    limit: Name
    offset: Name
    #: The most records one call gives.
    size: Annotated[int, Field(ge=1)]
    #: How a filter writes a time (`strftime`, in UTC).
    time_format: Name
    #: The operator of a filter for a text that holds another one, in whatever case.
    #: Empty: nothing can be searched for with a person's own login. The system has to
    #: refuse a condition on a field the login may not read: else that it finds something
    #: tells what is in it.
    contains: str = ""
    #: Where the answer holds the records and how many there are in all.
    records: Name
    total: Name
    #: Fields of the answer that, unless empty, say that something is missing.
    incomplete: list[Name] = []
    #: Added by core to every page, never by an agent: the connection's
    #: `refused_arguments` hold for agents as before. Plain settings only, of an
    #: argument that is in that list or in `plain_arguments`. A word only for the
    #: latter: what agents are refused may take the name of a field.
    fixed: dict[str, Any] = {}

    def arguments(
        self,
        entity: str,
        *,
        fields: Sequence[str],
        where: Sequence[Any],
        order: str,
        limit: int,
        offset: int = 0,
    ) -> dict[str, Any]:
        """The arguments of one page, without the `fixed` ones."""
        return {
            self.entity: entity,
            self.fields: list(fields),
            self.filter: list(where),
            self.order: order,
            self.limit: limit,
            self.offset: offset,
        }

    @model_validator(mode="after")
    def _each_argument_once(self) -> PageDecl:
        named = [self.entity, self.filter, self.fields, self.order, self.limit, self.offset]
        if len({*named, *self.fixed}) != len(named) + len(self.fixed):
            raise ValueError("page: an argument is named twice, or fixed as well")
        return self


class WorldDecl(_Declared):
    #: The login fields that say WHERE it leads. Records of two places are never
    #: mixed, whatever their ids.
    place: list[Name] = []
    list_tool: Name
    page: PageDecl
    entities: Annotated[dict[str, EntityDecl], Field(min_length=1)]
    queries: list[QueryDecl] = []

    def check(self, connection: ToolPackConnection) -> None:
        """Raise ValueError for anything the connection's data rights do not
        cover, or that names what is not there."""
        from oc8.authz.pdp import required_right

        where = f"connection '{connection.key}' world"
        scopes = connection.scopes if isinstance(connection.scopes, dict) else None
        for tool in (self.list_tool, *(query.tool for query in self.queries)):
            if required_right(tool, scopes) != "read":
                raise ValueError(
                    f"{where}: '{tool}' is not one of the tools in scopes.read, or changes as well"
                )
        self._check_fixed(where, connection)
        for name, entity in self.entities.items():
            self._check_entity(f"{where} entity '{name}'", name, entity, connection)
        keys = [query.key for query in self.queries]
        if len(keys) != len(set(keys)):
            raise ValueError(f"{where}: two queries have one key")
        self._check_words(where)
        for query in self.queries:
            self._check_query(f"{where} query '{query.key}'", query, connection)

    def _check_words(self, where: str) -> None:
        """A word for a field nobody is shown is a mistake."""
        for name, entity in self.entities.items():
            shown = {entity.status, *entity.facts}
            for query in self.queries:
                fields = query.arguments.get(self.page.fields)
                if query.entity == name and isinstance(fields, list):
                    shown |= set(fields)
            if stray := sorted(set(entity.shown_as) - shown):
                raise ValueError(
                    f"{where} entity '{name}': shown_as names fields that are no status or fact, "
                    f"and that no query reads: {stray}"
                )

    def _check_fixed(self, where: str, connection: ToolPackConnection) -> None:
        """The pages below are judged without the fixed arguments, so none may
        bring in what they do not show."""
        fixed = self.page.fixed
        refused = connection.refused_arguments.get(self.list_tool, ())
        allowed = {*connection.plain_arguments, *refused}
        allowed -= {*connection.path_arguments, *connection.value_arguments}
        if bad := sorted(set(fixed) - allowed):
            raise ValueError(
                f"{where} page: fixed arguments have to be plain_arguments or refused_arguments "
                f"of the list tool: {bad}"
            )
        if bad := sorted(
            name
            for name, value in fixed.items()
            if not _is_plain_setting(value, words=name not in refused)
        ):
            raise ValueError(
                f"{where} page: fixed arguments take only plain settings, and refused_arguments "
                f"no words: {bad}"
            )

    def _check_entity(
        self, where: str, name: str, entity: EntityDecl, connection: ToolPackConnection
    ) -> None:
        from oc8.data_rights.areas import declared_call_areas

        area = connection.data_areas.get(name)
        if area is None:
            raise ValueError(f"{where} has no data area")
        if unlisted := sorted(set(entity.fields) - set(connection.data_fields.get(name, ()))):
            raise ValueError(f"{where} reads fields missing in data_fields: {unlisted}")
        released = set(connection.data_fields.get(name, ()))
        if closed := sorted(set(entity.found_by) - released):
            raise ValueError(f"{where} is found by fields missing in data_fields: {closed}")
        # A record has one area. What needs a further one would be shown without it.
        further = connection.field_areas.get(name, {})
        asked = [*entity.fields, *entity.found_by]
        if others := sorted(f for f in asked if further.get(f, area) != area):
            raise ValueError(f"{where} reads fields of another data area: {others}")
        targets = {link.entity for link in entity.links}
        targets |= {entity.part_of.entity} if entity.part_of else set()
        if unknown := sorted(targets - set(self.entities)):
            raise ValueError(f"{where} links to undeclared entities: {unknown}")
        self._check_linked_texts(where, name, entity, connection)
        # The pages core will ask for, judged like anybody's call. This finds a
        # misspelt argument and a link compared with anything but ids.
        found_by = entity.named(["a"], self.page.contains) if self.page.contains else None
        conditions = (entity.open_when, entity.archived_when, entity.only_when_linked, found_by)
        for condition in (*conditions, []):
            page = self.page.arguments(
                name,
                fields=["id", *entity.fields],
                where=[
                    [entity.changed, ">=", ""],
                    *(c if isinstance(c, str) else list(c) for c in condition or []),
                ],
                order=f"{entity.changed},id",
                limit=self.page.size,
            )
            if declared_call_areas(connection, self.list_tool, page) != frozenset({area}):
                raise ValueError(
                    f"{where}: a page of it cannot be placed in its data area; check the "
                    "argument names under page, and that links are compared with ids only"
                )

    def _check_linked_texts(
        self, where: str, name: str, entity: EntityDecl, connection: ToolPackConnection
    ) -> None:
        """The text a source gives for a link is the other record's."""
        links = {link.field for link in entity.links}
        links |= {entity.part_of.field} if entity.part_of else set()
        relations = links | set(connection.relation_fields.get(name, ()))
        plain = {entity.name, entity.changed, entity.created, *entity.kind_when}
        plain |= {entity.due or "", entity.part_of.name if entity.part_of else ""}
        plain |= {*entity.keys.values(), *entity.found_by}
        if bad := sorted(plain & relations):
            raise ValueError(f"{where} reads links as plain values: {bad}")
        kept = {entity.status or "", *entity.facts}
        if bad := sorted(kept & links):
            raise ValueError(f"{where} keeps the text of links: {bad}")
        if stray := sorted(set(entity.shows) - kept):
            raise ValueError(f"{where}: `shows` names fields that are no status or fact: {stray}")
        if silent := sorted((kept & relations) - set(entity.shows)):
            raise ValueError(f"{where}: `shows` has to say what these point to: {silent}")
        area = connection.data_areas[name]
        if others := sorted(
            field
            for field, target in entity.shows.items()
            if target in self.entities or connection.data_areas.get(target, area) != area
        ):
            raise ValueError(
                f"{where} keeps the text of records of another data area or of the map: {others}"
            )

    def _check_query(self, where: str, query: QueryDecl, connection: ToolPackConnection) -> None:
        from oc8.agent.tool_semantics import call_entity
        from oc8.data_rights.areas import declared_call_areas

        if unknown := sorted({query.entity, query.of} - set(self.entities)):
            raise ValueError(f"{where} names undeclared entities: {unknown}")
        asked = call_entity(query.tool, query.arguments, connection.config.get("focus_spec"))
        if asked != query.entity:
            raise ValueError(f"{where} asks for '{asked}', not '{query.entity}'")
        texts = list(_texts(query.arguments))
        if stray := sorted({t for t in texts if re.search(r"[{}]", t) and t != RECORD_IDS}):
            raise ValueError(
                f"{where}: {RECORD_IDS} is the only variable, and always a whole value: {stray}"
            )
        links = {
            link.field for link in self.entities[query.entity].links if link.entity == query.of
        }
        # In an argument the tool does not read, the ids would narrow nothing.
        filters = sorted(connection.filter_arguments)
        if query.tool == self.list_tool:
            filters = [name for name in filters if name == self.page.filter]
        elif len(filters) > 1:
            raise ValueError(
                f"{where}: '{query.tool}' is not the list tool, so which filter it reads cannot "
                f"be told: {filters}"
            )
        found = []
        for name in filters:
            try:
                conditions = complete_filter(query.arguments.get(name) or [])
            except ValueError as exc:
                raise ValueError(f"{where}: '{name}' is {exc}") from None
            found += [
                condition
                for condition, always in conditions
                if always and condition[0] in links and condition[1:] == ["in", RECORD_IDS]
            ]
        if len(found) != 1 or texts.count(RECORD_IDS) != 1:
            raise ValueError(
                f'{where} needs exactly one condition [link to \'of\', "in", "{RECORD_IDS}"], '
                "under no | or !, and the ids nowhere else"
            )
        area = connection.data_areas[query.entity]
        areas = declared_call_areas(connection, query.tool, query.call_arguments([1]))
        if areas is None:
            raise ValueError(f"{where}: its data areas cannot be told")
        if areas != frozenset({area}):
            raise ValueError(f"{where} touches {sorted(areas)}, not just '{area}'")

    def check_place(
        self, connection: ToolPackConnection, credential_types: Iterable[CredentialTypeSpec]
    ) -> None:
        """Raise ValueError unless it can be told where a login leads: `place`
        names plain fields of the login type, and is empty only where the
        connection has an address of its own or the login type has none."""
        from oc8.capas.manifest import PLAIN_SETUP_FIELD_KINDS

        where = f"connection '{connection.key}' world"
        login = next((t for t in credential_types if t.name == connection.credential_type), None)
        plain = (
            {f.key for f in login.fields if f.kind in PLAIN_SETUP_FIELD_KINDS} if login else set()
        )
        if bad := sorted(set(self.place) - plain):
            raise ValueError(f"{where} place names no plain field of the login type: {bad}")
        # A login type this capa does not declare may have such fields.
        may_lead = bool(plain) or (login is None and bool(connection.credential_type))
        if not self.place and may_lead and not connection.server_url:
            raise ValueError(f"{where} needs a place: the login fields that say where it leads")


def _filled(value: Any, record_ids: list[int | str]) -> Any:
    if value == RECORD_IDS:
        return list(record_ids)
    if isinstance(value, Mapping):
        return {key: _filled(item, record_ids) for key, item in value.items()}
    if isinstance(value, list):
        return [_filled(item, record_ids) for item in value]
    return value


def _texts(value: Any) -> Iterable[str]:
    """Every text in `value`. A key is given with a brace of its own where it is
    the variable, which only a value may be."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield f"{key}:" if "{" in str(key) else str(key)
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)
