"""The values of a write, checked before anything is sent.

A value of a one2many or many2many field is a list of commands, and through
them one write can create, change and delete records of other models. The
module checks only the model the call is made on, so every linked model is
checked here, however deep the commands are nested. Rows of files, messages
and the like are changed only with the right to change the record they belong
to, and none is given to a record that may not be changed (see `owners`). On
the direct way that holds for a meeting as well when a call sets the record it
is for, and a reference may lead only to an open model.

Which commands delete is Odoo's rule. 2 always does. 3 takes a record out of
the list, 5 empties the list and 6 replaces it; in a many2many that removes
links only, but in a one2many the records taken out are deleted when they
cannot exist without their parent, as order lines cannot. `fields_get` does
not say whether that is so, hence all three need the right to delete.

Odoo also reads `false` and null as 5. In a one2many of a record that exists
they are refused: guardrails outside this bridge see the values only, not
which field is a list, and must be able to tell that the call deletes.

On a create, Odoo turns the commands of a related one2many into a list that
replaces the one of the other record, so there every value can delete, and
none says so. Such a list is refused. Odoo can fill in a link that is not
given, from a default or a computation, so a missing link does not mean that
there is no other record. Whether that one has entries is not looked up.

Only commands of a delegated field are passed on as they are, when the record
is created along: neither the values nor the list the new record is created
in name an existing one. Properties of a named record can be lost like those
of any record that is changed. Every check that takes such a record as new
gets that from `_behind`, and the link is then sent as false, since Odoo looks
for a default only where a value is missing.

A delegated or related field writes to another record. `email` of `res.users`
is stored at the contact, most fields of `product.product` at its template.
With the module such a write is allowed when the model the call is made on is,
as it always was; the module is in charge there. On the direct way nothing else
limits the models, so the one that stores the value is checked as well (see
`stored`), and so is the one of a business record that a create makes along.
Technical ones that come with a record, such as `resource.resource`,
`mail.alias` and `utm.source`, are not asked about.

Not checked on either way: fields with their own save logic. `email_from` of a
lead updates the contact, and nothing Odoo tells about the field says so.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any, NamedTuple

from mcp_bridge.arguments import is_record_id
from mcp_bridge.backend import Backend, Operation
from mcp_bridge.errors import OdooAccessDenied, OdooLoginRefused, OdooRefused
from mcp_bridge.fields import (
    BOOKKEEPING,
    TO_MANY,
    Definitions,
    definitions,
    definitions_of,
    property_definitions,
    related_path,
    require_fields,
    rows_by_id,
    unexpected_answer,
    writable_time,
)
from mcp_bridge.owned import ATTACHMENT, holds_only_own_rows
from mcp_bridge.owners import (
    check_changes,
    check_linked,
    check_owner,
    check_rows,
    given_owner,
    owned_by,
    pointed_by,
)
from mcp_bridge.properties import ids_only, linked_model
from mcp_bridge.stored import check_inverse, check_stored, names_a_model

MAX_VALUE_DEPTH = 20
#: Stands for the id of a record that is only being created.
_NEW = 0

CREATE, UPDATE, DELETE, UNLINK, LINK, CLEAR, SET = range(7)

#: Links through which a model takes over the fields of another (`_inherits`):
#: a create without one makes that record too. `fields_get` shows the fields as
#: related ones, just like others, so only links that are known count.
_DELEGATING = frozenset({("product.product", "product_tmpl_id"), ("res.users", "partner_id")})
#: The links whose parent a create needs the right to create, on the direct way:
#: these and the ones to a journal entry, a business record as well.
_CREATED_ALONG = _DELEGATING | {
    ("account.bank.statement.line", "move_id"),
    ("account.payment", "move_id"),
}

#: Kept by Odoo itself; it drops them from a write without a word.
_ODOOS_OWN = BOOKKEEPING | {"id", "parent_path"}
#: Properties that hold one simple value.
_SIMPLE_PROPERTIES = frozenset(
    {
        "boolean",
        "integer",
        "float",
        "monetary",
        "char",
        "text",
        "html",
        "date",
        "datetime",
        "selection",
        "separator",
        "signature",
    }
)


class Change(NamedTuple):
    """Values for one record or more. `where` is their place in the tool's
    arguments; without `ids` they are for a new record.

    A record created in a one2many gets its link `inverse` set to `owners`, the
    existing records the list belongs to. None stands for not known."""

    values: Mapping[str, Any]
    where: str
    ids: Collection[int] = ()
    inverse: str | None = ""
    owners: Collection[int] | None = ()
    #: The model with that list; empty when it is not known.
    parent: str = ""
    #: Links of a new record that a check took as leading to no existing record.
    #: `values` gives every record a set of its own.
    taken_as_new: set[str] | None = None

    def linked_by(self, link: str) -> list[int] | None:
        """The existing records `link` of a new record will point to. That can
        be several: of a list, and one named in the values besides."""
        value: Any = self.values.get(link)
        named: list[int] = [value] if is_record_id(value) else []
        if self.inverse not in (link, None):
            return named
        return None if self.owners is None else [*self.owners, *named]


class _Properties(NamedTuple):
    """Values for one `properties` field. `sent` goes to Odoo and may still
    be changed; without `ids` it is for a new record, whose properties are
    defined by `defined_by`, if known. `links` lead to the record that defines
    them, for a related field through `behind`, a model and its link."""

    model: str
    field: str
    ids: Collection[int]
    sent: dict[str, Any]
    place: str
    links: Collection[str] = ()
    behind: tuple[str, str] | None = None
    defined_by: Collection[int] = ()


class _Move(NamedTuple):
    """An existing record whose link `field` is set to `target`, 0 for none.
    Without `target` it is not known, or a new record; without `field` it is
    not known which link. `behind` is the model and field a related link is
    stored in."""

    model: str
    field: str | None
    id: int
    target: int | None
    place: str
    behind: tuple[str, str] | None = None


class _Command(NamedTuple):
    code: int
    ids: Collection[int] = ()
    values: Mapping[str, Any] | None = None


class _Need(NamedTuple):
    operations: tuple[Operation, ...]
    effect: str


_ALWAYS = {
    CREATE: _Need(("create",), "create"),
    UPDATE: _Need(("write",), "change"),
    DELETE: _Need(("unlink",), "delete"),
}
_CHANGE_OR_DELETE = _Need(("write", "unlink"), "change or delete")
#: The link of a one2many is a field of the linked record. A many2many keeps
#: its links in a table of their own, so these change no linked record there.
_IN_ONE2MANY = {
    UNLINK: _CHANGE_OR_DELETE,
    LINK: _Need(("write",), "change"),
    CLEAR: _CHANGE_OR_DELETE,
    SET: _CHANGE_OR_DELETE,
}


async def checked_values(
    backend: Backend, model: str, changes: Iterable[Change]
) -> list[dict[str, Any]]:
    """The values as Odoo takes them, once it is clear that it can be given
    them: every field exists and can be set, and what happens to linked
    records is allowed. Check access to `model` first."""
    check = _Check(backend)
    sendable = [await check.values(model, change, 1) for change in changes]
    await check.collected_properties()
    await check_changes(backend, check.rows, check.given)
    await check_files(backend, check.files)
    return sendable


async def check_files(backend: Backend, ids: Iterable[int]) -> None:
    """Raise unless each file belongs to an open model. Who can read the
    record that links to a file can open it, wherever else it belongs."""
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return
    existing = await check_rows(backend, ATTACHMENT, wanted)
    if missing := [i for i in wanted if i not in existing]:
        raise OdooRefused(f"Record(s) not found: {ATTACHMENT} with ID(s) {missing}")


class _Check:
    """One walk through the values of a call. The files they link to, the
    properties, and the rows changed that belong to other records are
    collected, to be looked up in one request each."""

    def __init__(self, backend: Backend) -> None:
        self._backend = backend
        self.files: list[int] = []
        self.rows: dict[str, list[int]] = {}
        self.given: dict[str, list[tuple[Collection[int], dict[str, Any]]]] = {}
        self._properties: list[_Properties] = []
        self._moves: list[_Move] = []

    async def values(self, model: str, change: Change, depth: int) -> dict[str, Any]:
        if depth > MAX_VALUE_DEPTH:
            raise OdooRefused(
                f"Invalid value: more than {MAX_VALUE_DEPTH} records inside each other"
            )
        defs = await definitions(self._backend, model)
        require_fields(model, defs, change.values)
        for name in change.values:
            await self._check_can_be_set(model, name, defs)
        owned = await owned_by(self._backend, model)
        if owned:
            self.rows.setdefault(model, []).extend(change.ids)
        given: dict[str, Any] = {}
        points = None if owned else await pointed_by(self._backend, model)
        if named := owned or points:
            given = await given_owner(
                self._backend,
                model,
                named,
                change.values,
                change.where,
                change.inverse,
                change.parent,
            )
            if points and not change.ids and given.get("res_id"):
                if not any(given.get(name) for name, _ in points.owners):
                    raise OdooRefused(
                        f"Invalid value for {change.where}: res_id alone does not tell which "
                        "model the record is of. Pass the model as well"
                    )
            if given:
                self.given.setdefault(model, []).append((change.ids, given))
        await self._check_other_models(model, change, defs, given)
        taken_as_new: set[str] = set()
        change = change._replace(taken_as_new=taken_as_new)
        sent = {
            name: await self._value(model, name, value, change, defs, depth)
            for name, value in change.values.items()
        }
        # No default may name an existing record now. A link that is given stays.
        # For the inherited fields Odoo then also skips the `ir.default` entries
        # saved on the child model.
        return sent | dict.fromkeys(sorted(taken_as_new - sent.keys()), False)

    async def _check_other_models(
        self, model: str, change: Change, defs: Definitions, given: Collection[str]
    ) -> None:
        """Raise unless the values may be stored where they end up. `given` are
        the fields that say whose the row is; that owner has been checked."""
        if not self._backend.guards_related:
            return
        for name, value in change.values.items():
            if name not in given or not names_a_model(name, defs):
                place = f"{change.where}.{name}"
                await check_stored(self._backend, model, name, defs, value, place)
        for child, link in _CREATED_ALONG:
            if child != model or change.ids or change.inverse == link or change.values.get(link):
                continue
            # Newer versions make a payment without an entry. A link that
            # delegates is always required, and there it is not.
            if child == "account.payment" and defs.get(link, {}).get("required") is False:
                continue
            # A default can still name a record that exists, so the delegated
            # fields need the right to change one besides.
            place = f"{change.where} without {link}"
            parent = defs.get(link, {}).get("relation")
            if not isinstance(parent, str):
                raise OdooAccessDenied(
                    f"Access denied: {place} would create another record, and it cannot be told "
                    "of which model. Which models are open, is set under the areas of the Odoo "
                    "login in oc8."
                )
            await _check_allowed(self._backend, parent, _ALWAYS[CREATE], place)

    async def _value(
        self, model: str, name: str, value: Any, change: Change, defs: Definitions, depth: int
    ) -> Any:
        kind, place = defs[name].get("type"), f"{change.where}.{name}"
        relation = str(defs[name].get("relation") or "")
        if kind == "datetime":
            return writable_time(value)
        if kind == "many2one":
            _check_link(value, relation, place)
            self._linked(relation, [value] if value else [])
            self._moved(model, name, value or 0, change, defs, place)
        elif kind == "reference" and isinstance(value, str):
            # "ir.attachment,5"
            linked, _, record_id = value.partition(",")
            if linked.strip() == ATTACHMENT:
                if not record_id.isascii() or not record_id.isdigit():
                    raise OdooRefused(
                        f"Invalid value for {place}: write it as '{ATTACHMENT},<record id>', got "
                        f"{_short(value)}"
                    )
                self.files.append(int(record_id))
            elif value and self._backend.guards_related:
                if not record_id.isascii() or not record_id.isdigit():
                    raise OdooRefused(
                        f"Invalid value for {place}: write it as '<model>,<record id>', got "
                        f"{_short(value)}"
                    )
                await check_owner(self._backend, linked, f"{place} would link to")
        elif kind == "reference" and value and self._backend.guards_related:
            # Where it leads could not be checked.
            raise OdooRefused(
                f"Invalid value for {place}: write it as '<model>,<record id>', got {_short(value)}"
            )
        elif kind == "properties":
            if not isinstance(value, Mapping):
                # In its other form, a list, Odoo also takes changes to the
                # definition, which all records of the parent share.
                raise OdooRefused(
                    f"Invalid value for {place}: write properties as an object, "
                    f'{{"<property name>": value}}. Got {_short(value)}'
                )
            sent = dict(value)
            self._properties.append(
                await self._properties_of(model, name, sent, change, defs, place)
            )
            return sent
        elif kind in TO_MANY:
            is_one2many, is_related = kind == "one2many", bool(defs[name].get("related"))
            nothing_yet = not change.ids
            if nothing_yet and is_one2many and is_related:
                _check_no_list_replaced(model, name, defs, change, place)
            if nothing_yet and (value is None or value is False):
                return value  # there is nothing yet that it could empty
            if is_one2many and not nothing_yet and _empties(value, relation, place):
                await self._check_may_be_emptied(model, relation, defs[name], place)
            if change.ids and is_one2many and (value is None or value is False):
                # After the checks: [[5]] is only asked for where it is allowed.
                raise OdooRefused(
                    f"Invalid value for {place}: it is a list of {relation} records, which may be "
                    "deleted with it. Pass [[5]] to empty it, or leave the field out to keep it"
                )
            inner = Change({}, place)
            if is_one2many:
                inverse = defs[name].get("relation_field") or None
                owners: Collection[int] | None = change.ids
                if not nothing_yet and (is_related or inverse is None):
                    owners = None  # the list of another record, or by an unknown link
                inner = Change({}, place, (), inverse, owners, "" if is_related else model)
            has_no_list = nothing_yet and is_related
            sent = await self._records(relation, value, inner, is_one2many, has_no_list, depth)
            if self._backend.guards_related and is_one2many:
                codes = {command.code for command in _commands(value, relation, place)}
                if codes - {UPDATE, DELETE}:
                    await check_inverse(self._backend, model, name, defs, place)
            return sent
        return value

    async def _changed(self, model: str, ids: Iterable[int]) -> None:
        if await owned_by(self._backend, model):
            self.rows.setdefault(model, []).extend(ids)

    async def _check_points_nowhere_else(
        self, relation: str, inverse: str | None, place: str
    ) -> None:
        """A list by the id of the record a meeting is for has those of other
        models with the same id as well."""
        points = await pointed_by(self._backend, relation)
        if points and inverse in (None, *(id_name for _, id_name in points.owners)):
            raise OdooRefused(
                f"Invalid value for {place}: this list can hold {relation} records that are for "
                "other models. Change the record they are for on each of them instead"
            )

    async def _check_may_be_emptied(
        self, model: str, relation: str, definition: Mapping[str, Any], place: str
    ) -> None:
        """Emptying or replacing a list changes rows that nobody named. If they
        can belong to others than this record, they could not be checked."""
        await _check_allowed(self._backend, relation, _CHANGE_OR_DELETE, place)
        owned = await owned_by(self._backend, relation)
        if owned and not holds_only_own_rows(model, definition, owned):
            raise OdooRefused(
                f"Invalid value for {place}: rows of {relation} can belong to other models, so "
                "this list cannot be emptied or replaced. Remove entries one by one with [3, id]"
            )

    def _linked(self, relation: str, ids: Iterable[int]) -> None:
        if relation == ATTACHMENT:
            self.files += ids

    def _moved(
        self, model: str, name: str, target: int, change: Change, defs: Definitions, place: str
    ) -> None:
        path = related_path(defs[name])
        behind = None
        if len(path) == 2:
            behind = str(defs.get(path[0], {}).get("relation")), path[1]
        for record_id in change.ids:
            self._moves.append(_Move(model, name, record_id, target, place, behind))
        if not change.ids and behind:
            ids = _behind(model, name, defs, change)
            if ids is None:
                self._moves.append(_Move(*behind, _NEW, None, place))
            for record_id in ids or []:
                self._moves.append(_Move(*behind, record_id, target, place))

    async def _properties_of(
        self,
        model: str,
        name: str,
        sent: dict[str, Any],
        change: Change,
        defs: Definitions,
        place: str,
    ) -> _Properties:
        """Those of a new record may be written to an existing one behind it."""
        path, link = related_path(defs[name]), str(defs[name].get("definition_record"))
        owner = str(defs.get(path[0], {}).get("relation"))
        if change.ids:
            links = (link, path[0]) if path[0] else (link,)
            behind = (owner, link) if path[0] else None
            return _Properties(model, name, change.ids, sent, place, links, behind)
        if path[0]:
            ids = _behind(model, name, defs, change)
            if ids is None:
                raise OdooRefused(
                    f"Invalid value for {place}: it is stored in another record, and it cannot be "
                    f"told which {owner} record that is. Leave it out, and set it there"
                )
            if ids:
                await _check_allowed(self._backend, owner, _ALWAYS[UPDATE], place)
                await self._backend.check_access(owner, "read")
                original = await definitions(self._backend, owner)
                require_fields(owner, original, [path[1]])
                link = str(original[path[1]].get("definition_record"))
                return _Properties(owner, path[1], ids, sent, place, (link,))
        return _Properties(model, name, (), sent, place, defined_by=change.linked_by(link) or ())

    async def _records(
        self,
        relation: str,
        value: Any,
        created: Change,
        is_one2many: bool,
        has_no_list: bool,
        depth: int,
    ) -> Any:
        """`created` is what holds for each record created in the list. With
        `has_no_list` there are no entries yet that could be taken out."""
        place = created.where
        commands = _commands(value, relation, place)
        sendable = value
        for index, command in enumerate(commands):
            need = _ALWAYS.get(command.code)
            if need is None and is_one2many:
                need = _IN_ONE2MANY[command.code]
                if has_no_list and command.code in (CLEAR, SET):
                    need = _IN_ONE2MANY[LINK] if command.ids else None
            if need is not None:
                await _check_allowed(self._backend, relation, need, place)
            if is_one2many and command.code in (UNLINK, CLEAR, SET):
                await self._check_points_nowhere_else(relation, created.inverse, place)
            if command.ids and (command.code == DELETE or is_one2many):
                await self._changed(relation, command.ids)
            if command.code in (LINK, SET):
                self._linked(relation, command.ids)
                if is_one2many:
                    await check_linked(
                        self._backend,
                        relation,
                        command.ids,
                        created.inverse,
                        created.parent,
                        place,
                    )
                    owners = list(created.owners or ())
                    target = owners[0] if len(owners) == 1 else None
                    self._moves += [
                        _Move(relation, created.inverse, i, target, place) for i in command.ids
                    ]
            if command.values is not None:
                inner = Change(command.values, place, command.ids)
                if command.code == CREATE:
                    inner = created._replace(values=command.values)
                code, target_id, _ = value[index]
                if sendable is value:
                    sendable = list(value)
                values = await self.values(relation, inner, depth + 1)
                sendable[index] = [code, target_id, values]
        return sendable

    async def collected_properties(self) -> None:
        """Odoo stores exactly the properties it is given: those left out are
        emptied. So what the records have now is read first."""
        moves = [(i, move) for i in self._properties for move in self._moves if _moves(move, i)]
        rows = await self._current_rows([move for _, move in moves])
        for item, move in moves:
            now = rows.get((move.model, move.id), {}).get(str(move.field))
            if move.target is None or move.target != _id_of(now):
                raise OdooRefused(
                    f"Invalid value for {item.place}: {move.place} changes, in the same call, "
                    "the record that defines these properties. Change that link first, then set "
                    "the properties in a second call"
                )
        defined = await self._defined_by_parents()
        for item in self._properties:
            lost: dict[str, list[int]] = {}
            times: set[str] = set()
            for known in [] if item.ids else await self._known_to(item, defined):
                times |= await self._check_new(item, known)
            for record_id in item.ids:
                now = _by_name(rows[item.model, record_id][item.field])
                for name, entry in now.items():
                    if name not in item.sent and _is_filled(entry.get("value")):
                        lost.setdefault(f"{name!r} ({entry.get('string') or name})", []).append(
                            record_id
                        )
                times |= await self._check_present(item, record_id, now)
            if lost:
                names = "; ".join(
                    f"{name} of {item.model} record {', '.join(map(str, ids))}"
                    for name, ids in lost.items()
                )
                raise OdooRefused(
                    f"Invalid value for {item.place}: Odoo replaces all properties of a record at "
                    f"once, so this would empty {names}. Pass them too, with the value they have, "
                    "or pass false to empty one on purpose"
                )
            for name in times:
                item.sent[name] = writable_time(item.sent[name])

    async def _current_rows(self, moves: Iterable[_Move]) -> dict[tuple[str, int], dict[str, Any]]:
        """By model and record: the properties, and the links that `moves` may
        change, as they are now."""
        wanted: dict[str, tuple[dict[int, None], dict[str, None]]] = {}
        needed = [(item.model, item.ids, item.field) for item in self._properties if item.ids]
        needed += [(m.model, [m.id], m.field) for m in moves if m.field and m.target is not None]
        for model, record_ids, field in needed:
            ids, fields = wanted.setdefault(model, ({}, {}))
            ids.update(dict.fromkeys(record_ids))
            fields[field] = None
        found: dict[tuple[str, int], dict[str, Any]] = {}
        for model, (ids, fields) in wanted.items():
            await self._backend.check_access(model, "read")
            query = [list(ids), list(fields)]
            rows = rows_by_id(await self._backend.call(model, "read", query, {}, write=False))
            if missing := [i for i in ids if i not in rows]:
                raise OdooRefused(f"Record(s) not found: {model} with ID(s) {missing}")
            for record_id, row in rows.items():
                if not row.keys() >= fields.keys():
                    raise unexpected_answer()
                found[model, record_id] = row
        return found

    async def _defined_by_parents(self) -> dict[tuple[str, str], dict[int, Definitions]]:
        """By model and field: what each parent named for a new record defines.
        All parents of a field are read at once; there may be 100 records."""
        wanted: dict[tuple[str, str], dict[int, None]] = {}
        for item in self._properties:
            if item.defined_by:
                wanted.setdefault((item.model, item.field), {}).update(
                    dict.fromkeys(item.defined_by)
                )
        found = {}
        for (model, field), ids in wanted.items():
            known = await definitions_of(self._backend, model, field, ids)
            if known is not None:
                found[model, field] = known
        return found

    async def _known_to(
        self, item: _Properties, defined: Mapping[tuple[str, str], Mapping[int, Definitions]]
    ) -> list[Definitions]:
        """What the parents of a new record define, each on its own, or what
        all parents there are define if it is not known which it will be."""
        by_parent = defined.get((item.model, item.field))
        if item.defined_by and by_parent is not None:
            return [by_parent[i] for i in item.defined_by]
        if not item.sent:
            return []
        return [await property_definitions(self._backend, item.model, item.field)]

    async def _check_new(self, item: _Properties, known: Definitions) -> set[str]:
        """Check the values for a new record whose properties are `known`.
        Returns the names of those that are times."""
        times = set()
        for name, value in item.sent.items():
            if name not in known:
                raise OdooRefused(
                    f"Invalid property {_short(name)} in {item.place}: it does not exist"
                )
            kind = known[name].get("type")
            await self._property(
                kind, known[name]["relations"], value, None, f"{item.place}.{name}"
            )
            if kind == "datetime":
                times.add(name)
        return times

    async def _check_present(
        self, item: _Properties, record_id: int, now: Mapping[str, Mapping[str, Any]]
    ) -> set[str]:
        """The same for a record that exists and has the properties `now`. Odoo
        drops any others without a word."""
        times = set()
        for name, value in item.sent.items():
            if name not in now:
                has = ", ".join(f"{n!r} ({e.get('string') or n})" for n, e in now.items())
                raise OdooRefused(
                    f"Invalid property {_short(name)} in {item.place}: {item.model} record "
                    f"{record_id} does not have it. It has {has or 'none'}"
                )
            entry = now[name]
            kind = entry.get("type")
            await self._property(
                kind, [linked_model(entry)], value, entry.get("value"), f"{item.place}.{name}"
            )
            if kind == "datetime":
                times.add(name)
        return times

    async def _property(
        self, kind: Any, relations: Iterable[str], value: Any, has: Any, place: str
    ) -> None:
        """`has` is the value now. What is there already may stay, also a link
        to a closed model: leaving it out would empty it."""
        if value is None or value is False:
            return
        if kind in ("many2one", "many2many"):
            ids = value if kind == "many2many" else [value]
            if not isinstance(ids, list | tuple) or not all(map(is_record_id, ids)):
                form = "a list of record ids" if kind == "many2many" else "a record id or false"
                raise OdooRefused(
                    f"Invalid value for {place}: it takes {form}, got {_short(value)}"
                )
            linked = ids_only(has)
            linked = linked if isinstance(linked, list) else [linked]
            added = [i for i in ids if i not in linked]
            for relation in relations if added else []:
                await check_owner(self._backend, relation, f"{place} would link to")
                self._linked(relation, added)
            return
        is_list = isinstance(value, list | tuple)
        if kind == "tags" and is_list and all(isinstance(entry, str) for entry in value):
            return
        fits = kind in _SIMPLE_PROPERTIES and isinstance(value, str | int | float)
        if not fits and not (_is_filled(has) and value == has):
            raise OdooRefused(
                f"Invalid value for {place}: this does not fit a property of type "
                f"{_short(kind)}, got {_short(value)}"
            )

    async def _check_can_be_set(self, model: str, name: str, defs: Definitions) -> None:
        """Odoo ignores such a value and still reports success."""
        if defs[name].get("type") == "properties_definition":
            reason = "it defines properties for other records, which has to be done in Odoo"
        elif name in _ODOOS_OWN or await self._is_computed(model, name, defs):
            reason = "Odoo sets it itself"
        else:
            return
        raise OdooRefused(f"Field '{name}' on {model} cannot be set: {reason}. Leave it out")

    async def _is_computed(self, model: str, name: str, defs: Definitions) -> bool:
        """Read-only and stored nowhere. A delegated field is never stored in
        the model itself, so there its original decides, if it can be seen."""
        if not defs[name].get("readonly") or defs[name].get("store") is not False:
            return False
        if not _is_delegated(model, name, defs):
            return True
        owner = str(defs[related_path(defs[name])[0]].get("relation"))
        try:
            await self._backend.check_access(owner, "read")
        except OdooLoginRefused:
            raise
        except OdooRefused:
            return True
        original = await definitions(self._backend, owner)
        return name not in original or await self._is_computed(owner, name, original)


def _by_name(properties: Any) -> dict[str, Mapping[str, Any]]:
    if properties is None or properties is False:
        return {}
    if not isinstance(properties, list) or not all(
        isinstance(entry, Mapping) and isinstance(entry.get("name"), str) for entry in properties
    ):
        raise unexpected_answer()
    return {entry["name"]: entry for entry in properties}


def _is_filled(value: Any) -> bool:
    """Also for 0, which a person may have entered."""
    return value is not None and value is not False and value not in ("", [], {})


def _is_delegated(model: str, name: str, defs: Definitions) -> bool:
    path = related_path(defs[name])
    return len(path) == 2 and path[1] == name and (model, path[0]) in _DELEGATING


def _check_no_list_replaced(
    model: str, name: str, defs: Definitions, change: Change, place: str
) -> None:
    """Raise if a related list of a new record is, or can be, that of a record
    that exists, as that of the template of a new variant."""
    path = related_path(defs[name])
    owners = _behind(model, name, defs, change)
    if owners == []:
        return
    owner = str(defs.get(path[0], {}).get("relation") or "other")
    whose = f"belongs to the existing {owner} record" if owners else "can belong to an existing "
    if not owners:
        whose += f"{owner} record, which Odoo may fill in by itself"
    raise OdooRefused(
        f"Invalid value for {place}: this list {whose} (field '{path[0]}'). Creating a record "
        f"with it could replace the entries that are there. Leave '{name}' out, then change the "
        "list on the record it belongs to with update_record"
    )


def _behind(model: str, name: str, defs: Definitions, change: Change) -> list[int] | None:
    """The existing records that a related field of a new record writes to:
    none if that record is created along with it, None if it is not known. The
    only place that may conclude "none": it also has the link sent as false."""
    path = related_path(defs[name])
    ids = change.linked_by(path[0]) if len(path) == 2 else None
    if ids == [] and _is_delegated(model, name, defs):
        assert change.taken_as_new is not None  # set by `values`
        change.taken_as_new.add(path[0])
        return []
    return ids or None


def _moves(move: _Move, item: _Properties) -> bool:
    """Whether `move`, if it changes anything, can change which record defines
    the properties. What is stored behind a record is not looked up: there
    any record of the model counts."""
    if move.model == item.model and move.id in (_NEW, *item.ids) and item.ids:
        if move.field is None or move.field in item.links:
            return True
    if item.behind and (move.model, move.field) == item.behind:
        return True
    if move.behind is None or not item.ids:
        return False
    return move.behind == item.behind or move.behind in [(item.model, link) for link in item.links]


def _id_of(link: Any) -> int:
    """The record a many2one points to, as `read` gives it; 0 for none."""
    if isinstance(link, list | tuple) and link:
        link = link[0]
    return link if is_record_id(link) else 0


async def _check_allowed(backend: Backend, model: str, need: _Need, place: str) -> None:
    for operation in need.operations:
        try:
            await backend.check_access(model, operation)
        except OdooLoginRefused:
            raise
        except OdooAccessDenied as exc:
            reason = str(exc).removeprefix("Access denied: ").removesuffix(".")
            hint = ""
            if need is _CHANGE_OR_DELETE and operation == "unlink":
                hint = f" To detach a record, set its own link field on {model} instead."
            raise OdooAccessDenied(
                f"Access denied: {place} would {need.effect} {model} records. {reason}.{hint}"
            ) from None


def _empties(value: Any, relation: str, place: str) -> bool:
    return any(command.code in (CLEAR, SET) for command in _commands(value, relation, place))


def _check_link(value: Any, relation: str, place: str) -> None:
    if value is None or value is False:
        return
    if is_record_id(value):
        return  # whether the record exists is Odoo's to say
    if isinstance(value, list | tuple) and len(value) == 2 and is_record_id(value[0]):
        hint = f"Pass {value[0]}, not the [id, name] pair a read returns."
    else:
        hint = f"Find the id with search_records on {relation} first."
    raise OdooRefused(
        f"Invalid value for {place}: it links to {relation} and takes a record id or false, "
        f"got {_short(value)}. {hint}"
    )


def _commands(value: Any, relation: str, place: str) -> list[_Command]:
    """The commands Odoo will read in `value`. A form not known here is
    refused: what it does could not be checked."""
    if value is None or value is False:
        return [_Command(CLEAR)]
    if isinstance(value, list | tuple):
        if value and all(map(is_record_id, value)):
            return [_Command(SET, value)]
        commands = [_command(item) for item in value]
        known = [command for command in commands if command is not None]
        if len(known) == len(commands):
            return known
    raise OdooRefused(
        f"Invalid value for {place}: it links to several {relation} records and takes a list of "
        "commands: [0, 0, {values}] creates a record, [1, id, {values}] changes one, [2, id] "
        "deletes one, [3, id] removes one from the list, [4, id] adds one, [5] empties the list "
        f"and [6, 0, [ids]] replaces it. Got {_short(value)}"
    )


def _command(item: Any) -> _Command | None:
    if not isinstance(item, list | tuple) or not 1 <= len(item) <= 3:
        return None
    code, target, extra = (*item, None, None)[:3]
    if type(code) is not int:  # Odoo reads true as 1 and 2.0 as 2
        return None
    if code == CREATE:
        return _Command(code, (), extra) if isinstance(extra, Mapping) else None
    if code == UPDATE:
        fits = is_record_id(target) and isinstance(extra, Mapping)
        return _Command(code, (target,), extra) if fits else None
    if code in (DELETE, UNLINK, LINK):
        return _Command(code, (target,)) if is_record_id(target) else None
    if code == CLEAR:
        return _Command(code)
    if code == SET:
        fits = isinstance(extra, list | tuple) and all(map(is_record_id, extra))
        return _Command(code, extra) if fits else None
    return None


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 100 else f"{text[:100]}…"
