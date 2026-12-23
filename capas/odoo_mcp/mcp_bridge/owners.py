"""Whose the rows of an owned model are, and whether that owner is open.

A search gets a condition, so that rows of closed models are neither shown nor
counted. A row named by its id is looked at first, and refused. What an owned
model is, and which there are, is in `owned`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from mcp_bridge.arguments import is_record_id
from mcp_bridge.backend import Backend, Operation
from mcp_bridge.errors import OdooAccessDenied, OdooError, OdooLoginRefused, OdooRefused
from mcp_bridge.fields import (
    Definitions,
    Rows,
    definitions,
    outline,
    related_path,
    rows_by_id,
    unexpected_answer,
)
from mcp_bridge.groups import COUNT, read_groups
from mcp_bridge.owned import (
    ATTACHMENT,
    ONLY_POINTS,
    OWNED,
    OWNER_NAMES,
    UNTOLD,
    Owned,
    looks_owned,
    points_at,
)
from mcp_bridge.properties import is_known_form, is_link, linked_model
from mcp_bridge.related import IR_MODEL, readable_fields
from mcp_bridge.tasks import together

#: So many different owners at most in what one query finds.
MAX_OWNERS = 500
#: An attachment that holds the content of a field names it here.
_FIELD = "res_field"
_NEW = 0
#: How far it may be from a row to the record it belongs to in the end.
MAX_CHAIN = 10
#: The same words whether or not anything was left out, so they do not tell.
LEFT_OUT = (
    "Rows of models this connection may not read, and rows attached to messages or files, are left "
    "out here, so a page can have fewer records than its limit. Use list_record_attachments for "
    "the files of a record."
)


async def owned_by(backend: Backend, model: str) -> Owned | None:
    """How rows of `model` name their owner; None if they have none. Check
    access to the model first."""
    if model in OWNED:
        return OWNED[model]
    if model in ONLY_POINTS:
        return None
    return await _owned_by_its_fields(backend, model, frozenset())


async def pointed_by(backend: Backend, model: str) -> Owned | None:
    """The same for a row that is a record of its own but points at another
    one. It counts only when a call sets where it points, and only where
    nothing behind the backend limits the models."""
    if not backend.guards_related or model not in ONLY_POINTS:
        return None
    return points_at(await definitions(backend, model))


async def _owned_by_its_fields(
    backend: Backend, model: str, before: frozenset[str]
) -> Owned | None:
    """`before` are the models we come from; a tree of records links to itself."""
    known = await definitions(backend, model)
    found = looks_owned(known)
    if found and found.link:
        return found
    before |= {model}
    for name in OWNER_NAMES:
        path = related_path(known.get(name, {}))
        if len(path) > 1 and await _is_untold(backend, known, path, before, bool(found)):
            return UNTOLD
    return found


async def _is_untold(
    backend: Backend, known: Definitions, path: list[str], before: frozenset[str], has_id: bool
) -> bool:
    """Whether the name of an owner, taken over along `path`, comes from a row
    of an owned model, which no check would look at. A path that cannot be
    followed counts as one, unless the row has the id of the owner as well."""
    for link in path[:-1]:
        relation = str(known.get(link, {}).get("relation") or "")
        if relation == IR_MODEL:
            return False  # a setting about a model
        if relation in OWNED:
            return True
        if not relation or not await _is_readable(backend, relation):
            return not has_id
        if relation not in before and relation not in ONLY_POINTS:
            if await _owned_by_its_fields(backend, relation, before):
                return True
        known = await definitions(backend, relation)
    return False


# ---- searching ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Limits:
    """What a query on an owned model gets: `condition`, a complete domain, so
    appending it joins with "and"; and whether `open_rows` has to look at the
    rows it finds."""

    condition: list[Any]
    check_found: bool


async def owner_limits(
    backend: Backend, model: str, domain: list[Any], with_context: Mapping[str, Any]
) -> Limits | None:
    """Limit `domain`, a query on `model`, to rows without an owner or with one
    that may be read. None for a model whose rows have no owner.

    Which owners occur is asked first, by grouping what the query finds: to
    check every enabled model would take a request for each. An owner that is
    not in that list is not in the condition either.

    Left out as well: contents of fields, which `get_record` checks one by
    one, and rows that belong to a row of another owned model (a file attached
    to a message), because a domain cannot tell whose that one is.

    Nor can it tell whether a row names itself, as documents do, or another
    row of its model. Both pass, and `open_rows` drops from a page what belongs
    to a closed model in the end. A total or a grouping still counts such a
    row, so a grouping must not show content then: see
    `reads._check_shows_no_content`."""
    owned = await owned_by(backend, model)
    if owned is None:
        return None
    known = await _known_owner_fields(backend, model, owned)
    condition: list[Any] = [[_FIELD, "=", False]] if _FIELD in known else []
    own = [name for name, _ in owned.owners]
    behind: list[str] = []
    no_link: list[Any] = [owned.link, "=", False]
    if owned.link in known:
        there = OWNED[owned.behind]
        # A row that itself follows a link is too far away for a domain.
        if there.owners and not there.link and await _is_readable(backend, owned.behind):
            behind = [f"{owned.link}.{name}" for name, _ in there.owners]
            if owned.behind == ATTACHMENT:
                condition += ["|", no_link, [f"{owned.link}.{_FIELD}", "=", False]]
        else:
            condition.append(no_link)
    fixed = _fixed(domain)
    if all(name in fixed for name in own + behind):
        occurring = frozenset(fixed[name] for name in own + behind)
    else:
        query = domain + condition
        occurring = await _occurring(backend, model, owned, query, own, behind, dict(with_context))
    candidates = sorted(occurring - {model})
    answers = await together(_ends_there(backend, name) for name in candidates)
    readable = [name for name, answer in zip(candidates, answers, strict=True) if answer]
    readable += [model] if model in occurring else []
    for name in own + behind:
        condition += ["|", no_link] if name in behind else []
        condition += ["|", [name, "=", False], [name, "in", readable]]
    return Limits(condition, model in occurring)


def _fixed(domain: list[Any]) -> dict[str, str]:
    """The texts that every row the domain finds has in a field."""
    if "|" in domain or "!" in domain:
        return {}
    conditions = [item for item in domain if not isinstance(item, str)]
    return {c[0]: c[2] for c in conditions if c[1] == "=" and isinstance(c[2], str)}


async def _ends_there(backend: Backend, model: str) -> bool:
    """Whether what belongs to a record of `model` may be shown without a look
    at that record: the model is open, and its rows belong to nobody else."""
    if model in OWNED or not await _is_readable(backend, model):
        return False
    return not await outline(backend, model, OWNER_NAMES) or not await owned_by(backend, model)


async def _occurring(
    backend: Backend,
    model: str,
    owned: Owned,
    domain: list[Any],
    own: list[str],
    behind: list[str],
    with_context: dict[str, Any],
) -> frozenset[str]:
    try:
        return await _grouped(backend, model, domain, own + behind, with_context)
    except OdooLoginRefused:
        raise
    except OdooRefused:
        if not behind:
            raise
    # Before Odoo 19 there is no grouping through a link: all that is behind.
    names = [name for name, _ in OWNED[owned.behind].owners]
    found = await _grouped(backend, owned.behind, [], names, {})
    return found | (await _grouped(backend, model, domain, own, with_context) if own else set())


async def _grouped(
    backend: Backend,
    model: str,
    domain: list[Any],
    names: list[str],
    with_context: dict[str, Any],
) -> frozenset[str]:
    groups = await read_groups(
        backend,
        model,
        domain,
        groupby=names,
        aggregates=[COUNT],
        order=None,
        offset=0,
        limit=MAX_OWNERS + 1,
        with_context=with_context,
    )
    if len(groups) > MAX_OWNERS:
        raise OdooRefused(
            f"This finds rows of {model} that belong to too many different models to check. "
            "Narrow the domain"
        )
    found = [group.get(name) for group in groups for name in names]
    if not all(owner is False or isinstance(owner, str) for owner in found):
        raise unexpected_answer()
    return frozenset(owner for owner in found if owner)


async def open_rows(backend: Backend, model: str, ids: list[int]) -> list[int]:
    """Those of `ids` that `check_rows` lets through. That is nearly always all
    of them, so they are checked at once, and in halves when one is refused."""
    try:
        await check_rows(backend, model, ids)
        return ids
    except OdooLoginRefused:
        raise
    except OdooAccessDenied:
        if len(ids) == 1:
            return []
    middle = len(ids) // 2
    halves = await together(
        open_rows(backend, model, half) for half in (ids[:middle], ids[middle:])
    )
    return [row_id for half in halves for row_id in half]


# ---- rows named by their id --------------------------------------------------


async def check_rows(
    backend: Backend, model: str, ids: Iterable[int], operation: Operation = "read"
) -> set[int]:
    """Raise unless `operation` is allowed on the owner of each row. Returns
    the rows that exist; for a model whose rows have no owner, nothing.

    To change or delete such a row is to change the record it belongs to, so
    that takes "write", as in Odoo itself."""
    return await _check(backend, {model: list(ids)}, {}, operation)


async def check_changes(
    backend: Backend,
    rows: Mapping[str, Collection[int]],
    given: Mapping[str, Collection[tuple[Collection[int], Mapping[str, Any]]]],
) -> None:
    """`check_rows` for all rows a call changes, by model, and for the owners
    they get. `given` has what `given_owner` found, with the rows it is for;
    none for a new row. An update can name half an owner, only the id for
    example, so it is put together with what the row has now."""
    await _check(backend, rows, given, "write")


async def _check(
    backend: Backend,
    rows: Mapping[str, Collection[int]],
    given: Mapping[str, Collection[tuple[Collection[int], Mapping[str, Any]]]],
    operation: Operation,
) -> set[int]:
    """Goes from the rows to what they belong to, all at once, until nothing
    belongs to anything. Rows in a circle never get there."""
    existing: set[int] = set()
    chain = _Chain()
    for model in {**rows, **given}:
        chain.rows[model] = set(rows.get(model, ())).union(
            *(ids for ids, _ in given.get(model, ()))
        )
    for step in range(MAX_CHAIN):
        todo, before, chain = chain, chain.linked_by, _Chain()
        for model, ids in todo.rows.items():
            await backend.check_access(model, "read")
            owned = await owned_by(backend, model)
            points = owned is None and step == 0 and bool(given.get(model))
            if points:
                owned = await pointed_by(backend, model)
            if owned is None:
                continue
            now = await _owner_rows(backend, model, owned, sorted(ids)) if ids else {}
            if points and (gone := ids - now.keys()):
                raise OdooRefused(f"Record(s) not found: {model} with ID(s) {sorted(gone)}")
            if step == 0:
                existing |= now.keys()
            elif missing := ids - now.keys():
                raise OdooAccessDenied(
                    f"Access denied: {_called(model, min(missing))} does not exist, so it cannot "
                    "be told whose the rows are that belong to it"
                )
            states: list[Mapping[int, Mapping[str, Any]]] = [now]
            for changed, values in given.get(model, ()) if step == 0 else ():
                then = {i: {**now[i], **values} for i in changed if i in now}
                states.append(then if changed else {_NEW: values})
            for state in states:
                await _check_owners(backend, model, owned, state, operation, before, chain)
        if not chain.rows:
            return existing
    model, ids = next(iter(chain.rows.items()))
    raise OdooAccessDenied(
        f"Access denied: {_called(model, min(ids))} belongs to other records in a circle or "
        "through too many others, so it cannot be told whose it is"
    )


class _Chain:
    """The rows to look at next, and which rows link to each of them."""

    def __init__(self) -> None:
        self.rows: dict[str, set[int]] = {}
        self.linked_by: dict[tuple[str, int], set[tuple[str, int]]] = {}

    def add(self, model: str, row_id: int, linked_by: tuple[str, int] | None = None) -> None:
        self.rows.setdefault(model, set()).add(row_id)
        if linked_by:
            self.linked_by.setdefault((model, row_id), set()).add(linked_by)


async def _owner_rows(backend: Backend, model: str, owned: Owned, ids: list[int]) -> Rows:
    names = await _known_owner_fields(backend, model, owned)
    rows = rows_by_id(await backend.call(model, "read", [ids, names], {}, write=False))
    if not all(row.keys() >= set(names) for row in rows.values()):
        raise unexpected_answer()
    return rows


async def _check_owners(
    backend: Backend,
    model: str,
    owned: Owned,
    rows: Mapping[int, Mapping[str, Any]],
    operation: Operation,
    linked_by: Mapping[tuple[str, int], Collection[tuple[str, int]]],
    chain: _Chain,
) -> None:
    """Puts the rows of owned models that these belong to into `chain`."""
    for row_id, row in rows.items():
        what = f"{_called(model, row_id)} belongs to"
        if owned.link and (linked := _id_of(row.get(owned.link), what)):
            chain.add(owned.behind, linked, (model, row_id))
        for name, id_name in owned.owners:
            if _is_empty(owner := row.get(name)):
                continue
            hidden_in = "" if _is_empty(row.get(_FIELD)) else row[_FIELD]
            if not isinstance(owner, str) or not isinstance(hidden_in, str):
                raise unexpected_answer()
            await check_owner(backend, owner, what, operation)
            # The content of a field, which this login may not be allowed to see.
            if hidden_in and hidden_in not in await readable_fields(backend, owner):
                raise OdooAccessDenied(
                    f"Access denied: {what} a field of '{owner}' that this user cannot see"
                )
            record_id = _id_of(row.get(id_name), what)
            if (owner, record_id) in linked_by.get((model, row_id), ()):
                continue  # a file that names the document we come from
            if owned.link and (owner, record_id) == (model, row_id):
                continue  # the document says so itself
            if record_id and await owned_by(backend, owner):
                chain.add(owner, record_id)


async def check_owner(
    backend: Backend, model: str, what: str, operation: Operation = "read"
) -> None:
    if not await _is_readable(backend, model):
        raise OdooAccessDenied(f"Access denied: {what} '{model}', which is not accessible via MCP")
    if operation != "read" and not await _is_allowed(backend, model, operation):
        raise OdooAccessDenied(
            f"Access denied: {what} '{model}', whose records may not be changed via MCP"
        )


# ---- owners given by the caller ----------------------------------------------


async def given_owner(
    backend: Backend,
    model: str,
    owned: Owned,
    values: Mapping[str, Any],
    where: str,
    inverse: str | None = "",
    parent: str = "",
) -> dict[str, Any]:
    """The fields of `values` that say whose a row is, in the one form that
    means the same here and in Odoo. Raises for any other form, and for an
    owner whose records may not be changed. A row created in a one2many of
    `parent` gets its field `inverse` from Odoo."""
    if owned is UNTOLD:
        raise _cannot_be_told(model)
    known = await definitions(backend, model)
    names = [name for name, _ in owned.owners]
    given: dict[str, Any] = {}
    for name in [*names, _FIELD]:
        if name in values:
            given[name] = _given_text(values[name], f"{where}.{name}")
    for _, id_name in owned.owners:
        if id_name in values:
            given[id_name] = _given_id(values[id_name], f"{where}.{id_name}")
    if owned.link and owned.link in values:
        given[owned.link] = values[owned.link]  # a many2one, checked as every other
    for link, name in _deciding_links(owned, known).items():
        if link not in values:
            continue
        owner: str | bool = False
        if model_id := _id_of(values[link], where):
            if known.get(link, {}).get("relation") != IR_MODEL:
                raise OdooRefused(
                    f"Invalid value for {where}.{link}: {link} decides which model the row belongs "
                    "to, and that cannot be checked here. Do this in Odoo itself"
                )
            owner = await _model_with_id(backend, model_id, f"{where}.{link}")
        if given.get(name, owner) != owner:
            raise OdooRefused(
                f"Invalid value for {where}: {name} and {link} name different models. Pass only "
                f"{link}"
            )
        given[name] = owner
    what = f"{where} would {'attach a file to' if model == ATTACHMENT else 'belong to'}"
    for name, id_name in owned.owners:
        owner = given.get(name, False)
        if owner and isinstance(owner, str):
            await check_owner(backend, owner, what, "write")
        if inverse in (id_name, None) and (id_name in values or owner not in (False, parent)):
            raise OdooRefused(
                f"Invalid value for {where}: Odoo itself sets {id_name} for a row created in this "
                f"list. Leave out {name} and {id_name}"
            )
    return given


def _deciding_links(owned: Owned, known: Definitions) -> dict[str, str]:
    """The links that set the name of an owner, each with that field. One can
    be set by another: the campaign of a participant sets its model."""
    links = dict(owned.named_by)
    for name in [*links, *(name for name, _ in owned.owners)]:
        first, *rest = related_path(known.get(name, {}))
        while rest and first != owned.link and first not in links:
            links[first] = links.get(name, name)
            first, *rest = related_path(known.get(first, {}))
    return links


def _given_text(value: Any, place: str) -> str | bool:
    if _is_empty(value):
        return False
    if not isinstance(value, str):
        raise OdooRefused(
            f"Invalid value for {place}: it takes the name of a model or field, or false, "
            f"got {repr(value)[:100]}"
        )
    return value


def _given_id(value: Any, place: str) -> Any:
    """Odoo reads "2", 2.0 and true as numbers as well, so nothing but the
    plain form is let through."""
    if value is None or value is False:
        return False
    if not is_record_id(value):
        raise OdooRefused(
            f"Invalid value for {place}: it takes a record id or false, got {repr(value)[:100]}"
        )
    return value


async def check_linked(
    backend: Backend,
    model: str,
    ids: Collection[int],
    inverse: str | None,
    parent: str,
    place: str,
) -> None:
    """For existing rows put into a one2many over the id of their owner: Odoo
    changes only that id, so they must name `parent` as their model already."""
    owned = await owned_by(backend, model) or await pointed_by(backend, model)
    names = [name for name, id_name in owned.owners if id_name == inverse] if owned else []
    if not owned or not names or not ids:
        return
    await backend.check_access(model, "read")
    rows = await _owner_rows(backend, model, owned, sorted(set(ids)))
    for row_id, row in rows.items():
        for name in names:
            if not _is_empty(row[name]) and row[name] != parent:
                await check_rows(backend, model, [row_id], "write")
                raise OdooRefused(
                    f"Invalid value for {place}: {_called(model, row_id)} belongs to "
                    f"'{row[name]}' and cannot be added to this list"
                )


async def _model_with_id(backend: Backend, model_id: int, place: str) -> str:
    """The name behind an id of `ir.model`."""
    found = None
    if await _is_readable(backend, IR_MODEL):
        query: list[Any] = [[model_id], ["model"]]
        rows = rows_by_id(await backend.call(IR_MODEL, "read", query, {}, write=False))
        found = rows.get(model_id, {}).get("model")
    if not isinstance(found, str) or not found:
        raise OdooRefused(
            f"Invalid value for {place}: it cannot be told which model {model_id} is. For that, "
            f"{IR_MODEL} has to be enabled for reading, and the id has to exist there"
        )
    return found


# ---- names in properties -----------------------------------------------------


async def is_open(backend: Backend, model: str) -> bool:
    """Whether the names of its records may be shown. Not when that cannot be
    found out, nor for an owned model: whose the row is was not looked at."""
    try:
        await backend.check_access(model, "read")
        return await owned_by(backend, model) is None
    except OdooError:
        return False


async def open_models(backend: Backend, values: Iterable[Any]) -> frozenset[str]:
    """Which of the models that these property values link to are open. Asks
    nothing when there is no link."""
    models = {
        linked_model(entry)
        for value in values
        if is_known_form(value)
        for entry in value
        if is_link(entry) and (entry.get("value") or entry.get("default"))
    } - {""}
    asked = sorted(models)
    answers = await together(is_open(backend, model) for model in asked)
    return frozenset(model for model, answer in zip(asked, answers, strict=True) if answer)


# ---- helpers -----------------------------------------------------------------


async def _known_owner_fields(backend: Backend, model: str, owned: Owned) -> list[str]:
    """The fields that say whose a row is. Raises when this login cannot see
    one that is needed."""
    if owned is UNTOLD:
        raise _cannot_be_told(model)
    known = await definitions(backend, model)
    needed = [name for name, _ in owned.owners] or [str(owned.link)]
    needed += [_FIELD] if model == ATTACHMENT else []
    if missing := [name for name in needed if name not in known]:
        raise OdooAccessDenied(
            f"Access denied: rows of '{model}' belong to records of other models, and without "
            f"its field {missing[0]} it cannot be told to which"
        )
    names = [*needed, *(id_name for _, id_name in owned.owners), _FIELD]
    if owned.link and not _shows_all_behind(owned, known):
        names.append(owned.link)
    return [name for name in dict.fromkeys(names) if name in known]


def _shows_all_behind(owned: Owned, known: Definitions) -> bool:
    """Whether a row has all that says whose the row behind it is, so that it
    needs no second look there. Never when that one follows a link itself."""

    def taken(names: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(".".join(related_path(known.get(name, {}))) for name in names)

    there = OWNED[owned.behind]
    needed = {tuple(f"{owned.link}.{name}" for name in pair) for pair in there.owners}
    if owned.behind == ATTACHMENT and taken((_FIELD,)) != (f"{owned.link}.{_FIELD}",):
        return False
    return not there.link and needed <= {taken(pair) for pair in owned.owners}


def _cannot_be_told(model: str) -> OdooAccessDenied:
    return OdooAccessDenied(
        f"Access denied: rows of '{model}' belong to records of other models, and from its fields "
        "it cannot be told to which"
    )


async def _is_readable(backend: Backend, model: str) -> bool:
    return await _is_allowed(backend, model, "read")


async def _is_allowed(backend: Backend, model: str, operation: Operation) -> bool:
    try:
        await backend.check_access(model, operation)
    except OdooLoginRefused:
        raise
    except OdooRefused:
        return False
    return True


def _is_empty(value: Any) -> bool:
    return value is None or value is False or value == ""


def _id_of(link: Any, what: str) -> int:
    """The id in a link or an owner's id, 0 for none. Raises for a form that
    is not known, instead of taking it for none."""
    if isinstance(link, list | tuple) and link:
        link = link[0]
    if _is_empty(link) or (isinstance(link, int) and link == 0):
        return 0
    if not is_record_id(link):
        raise OdooAccessDenied(
            f"Access denied: {what} a record that cannot be told from {repr(link)[:100]}"
        )
    return int(link)


def _called(model: str, row_id: int) -> str:
    kind = "attachment" if model == ATTACHMENT else f"{model} record"
    return f"{kind} {row_id}" if row_id != _NEW else f"a new {kind}"


__all__ = [
    "LEFT_OUT",
    "check_changes",
    "check_linked",
    "check_owner",
    "check_rows",
    "given_owner",
    "is_open",
    "open_models",
    "open_rows",
    "owned_by",
    "owner_limits",
    "pointed_by",
]
