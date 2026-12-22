"""Whose the rows of an owned model are, and whether that owner is open.

A search gets a condition, so that rows of closed models are neither shown nor
counted. A row named by its id is looked at first, and refused. What an owned
model is, and which there are, is in `owned`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Collection, Iterable, Mapping
from typing import Any
from weakref import WeakKeyDictionary

from mcp_bridge.arguments import is_record_id
from mcp_bridge.errors import OdooAccessDenied, OdooError, OdooLoginRefused, OdooRefused
from mcp_bridge.fields import (
    Definitions,
    Rows,
    definitions,
    outline,
    readable_fields,
    related_path,
    rows_by_id,
    unexpected_answer,
)
from mcp_bridge.groups import COUNT, read_groups
from mcp_bridge.module_backend import Backend, Operation
from mcp_bridge.owned import ATTACHMENT, ONLY_POINTS, OWNED, TELLING, Owned, looks_owned
from mcp_bridge.properties import is_known_form, is_link, linked_model
from mcp_bridge.tasks import together

IR_MODEL = "ir.model"
#: So many different owners at most in what one query finds.
MAX_OWNERS = 500
#: So many rows at most that are looked at for whether they name themselves.
MAX_OWN_ROWS = 5000
#: How long the owners of all messages are remembered, where Odoo cannot tell
#: them for one query. A new one stays hidden until then.
OWNERS_SECONDS = 300.0
#: An attachment that holds the content of a field names it here.
_FIELD = "res_field"
_NEW = 0
#: How far it may be from a row to the record it belongs to in the end.
MAX_CHAIN = 10
_TEXTS = frozenset({"char", "text", "selection"})
_TEXT_ID = re.compile(r"[1-9][0-9]{0,9}", re.ASCII)

_now = time.monotonic
_all_owners: WeakKeyDictionary[Backend, dict[str, tuple[float, frozenset[str]]]] = (
    WeakKeyDictionary()
)


async def owned_by(backend: Backend, model: str) -> Owned | None:
    """How rows of `model` name their owner; None if they have none. Check
    access to the model first."""
    if model in OWNED:
        return OWNED[model]
    if model in ONLY_POINTS:
        return None
    return looks_owned(await definitions(backend, model))


# ---- searching ---------------------------------------------------------------


async def owner_condition(
    backend: Backend, model: str, domain: list[Any], with_context: Mapping[str, Any]
) -> list[Any]:
    """What to add to `domain`, a query on `model`: only rows without an
    owner, or with one that may be read. It is a complete domain, so appending
    it joins with "and".

    Which owners occur is asked first, by grouping what the query finds: to
    check every enabled model would take a request for each. An owner that is
    not in that list is not in the condition either.

    Left out as well: contents of fields, which `get_record` checks one by
    one, and rows that belong to a row of another owned model (a file attached
    to a message), because a domain cannot tell whose that one is. Nor can it
    tell whether a row names itself; those that do are looked up and let in by
    their ids."""
    owned = await owned_by(backend, model)
    if owned is None:
        return []
    known = await _known_owner_fields(backend, model, owned)
    condition: list[Any] = [[_FIELD, "=", False]] if _FIELD in known else []
    own = [name for name, _ in owned.owners]
    behind: list[str] = []
    no_link: list[Any] = []
    if owned.link in known:
        no_link = [owned.link, "=", False]
        if await _is_readable(backend, owned.behind):
            behind = [f"{owned.link}.{name}" for name, _ in OWNED[owned.behind].owners]
            if owned.behind == ATTACHMENT:
                condition += ["|", no_link, [f"{owned.link}.{_FIELD}", "=", False]]
        else:
            condition.append(no_link)
    for link, origin in owned.origins:
        if link in known and not await _ends_there(backend, origin):
            condition.append([link, "=", False])
    query, context = domain + condition, dict(with_context)
    occurring = await _occurring(backend, model, owned, query, own, behind, context)
    candidates = sorted(occurring)
    answers = await together(_ends_there(backend, name) for name in candidates)
    readable = [name for name, answer in zip(candidates, answers, strict=True) if answer]
    themselves: dict[str, list[int]] = {}
    if owned.link and model in occurring:
        themselves = await _own_rows(backend, model, owned, query, own, behind, context)
    for name in own + behind:
        condition += ["|", no_link] if name in behind else []
        condition += ["|", [name, "=", False]]
        condition += ["|", ["id", "in", themselves[name]]] if themselves.get(name) else []
        condition.append([name, "in", readable])
    return condition


async def _own_rows(
    backend: Backend,
    model: str,
    owned: Owned,
    domain: list[Any],
    own: list[str],
    behind: list[str],
    with_context: dict[str, Any],
) -> dict[str, list[int]]:
    """For each field with the name of an owner: the rows that `domain` finds
    and that are their own owner by it, themselves or through what is behind
    them."""
    names = own + behind
    query = [*domain, *["|"] * (len(names) - 1), *([name, "=", model] for name in names)]
    more = {"limit": MAX_OWN_ROWS + 1} | with_context
    ids = await backend.call(model, "search", [query], more, write=False)
    if not isinstance(ids, list) or not all(is_record_id(i) for i in ids):
        raise unexpected_answer()
    if len(ids) > MAX_OWN_ROWS:
        raise OdooRefused(
            f"This finds more rows of {model} than can be checked for whose they are. "
            "Narrow the domain"
        )
    rows = await _owner_rows(backend, model, owned, ids) if ids else {}
    found = {
        name: [i for i, row in rows.items() if (row[name], row.get(id_name)) == (model, i)]
        for name, id_name in owned.owners
    }
    if behind:
        links = {i: _id_of(row[str(owned.link)], _called(model, i)) for i, row in rows.items()}
        pairs = OWNED[owned.behind].owners
        linked = sorted({link for link in links.values() if link})
        others: Rows = {}
        if linked:
            others = await _owner_rows(backend, owned.behind, OWNED[owned.behind], linked)
        for path, (name, id_name) in zip(behind, pairs, strict=True):
            found[path] = [
                i
                for i, link in links.items()
                if link in others and (others[link][name], others[link].get(id_name)) == (model, i)
            ]
    return found


async def _ends_there(backend: Backend, model: str) -> bool:
    """Whether what belongs to a record of `model` may be shown without a look
    at that record: the model is open, and its rows belong to nobody else."""
    if not await _is_readable(backend, model):
        return False
    if model in ONLY_POINTS:
        return True
    return model not in OWNED and not looks_owned(await outline(backend, model, TELLING))


async def _occurring(
    backend: Backend,
    model: str,
    owned: Owned,
    domain: list[Any],
    own: list[str],
    behind: list[str],
    with_context: dict[str, Any],
) -> frozenset[str]:
    if not own and not behind:
        return frozenset()
    try:
        return await _grouped(backend, model, domain, own + behind, with_context)
    except OdooLoginRefused:
        raise
    except OdooRefused:
        if not behind:
            raise
    # Before Odoo 19 there is no grouping through a link.
    found = await _grouped(backend, model, domain, own, with_context) if own else frozenset()
    remembered = _all_owners.setdefault(backend, {})
    expires, of_all = remembered.get(owned.behind, (0.0, frozenset[str]()))
    if expires <= _now():
        asked = _now()
        names = [name for name, _ in OWNED[owned.behind].owners]
        of_all = await _grouped(backend, owned.behind, [], names, {})
        remembered[owned.behind] = (asked + OWNERS_SECONDS, of_all)
    return found | of_all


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


async def visible_rows(backend: Backend, model: str, ids: list[int]) -> list[int]:
    """Those of `ids` that a search would show, archived ones included."""
    domain, context = [["id", "in", ids]], {"context": {"active_test": False}}
    condition = await owner_condition(backend, model, domain, context)
    if not condition:
        return ids
    found = await backend.call(model, "search", [domain + condition], context, write=False)
    if not isinstance(found, list):
        raise unexpected_answer()
    return [i for i in ids if i in found]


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
    existing: set[int] = set()
    chain = _Chain()
    changes = given
    todo = {model: set(rows.get(model, ())) for model in {**rows, **given}}
    seen: dict[str, set[int]] = {}
    for step in range(MAX_CHAIN + 1):
        following: dict[str, set[int]] = {}
        for model, wanted in todo.items():
            new = changes.get(model, ())
            ids = wanted | {i for changed, _ in new for i in changed}
            if not new:
                ids -= seen.get(model, set())
            if not ids and not new:
                continue
            if step == MAX_CHAIN:
                raise OdooAccessDenied(
                    f"Access denied: {_called(model, min(ids))} belongs to another record through "
                    "too many others to check"
                )
            await backend.check_access(model, "read")
            owned = await owned_by(backend, model)
            if owned is None:
                continue
            seen.setdefault(model, set()).update(ids)
            now = await _owner_rows(backend, model, owned, sorted(ids)) if ids else {}
            if step == 0:
                existing |= now.keys()
            elif missing := ids - now.keys():
                raise OdooAccessDenied(
                    f"Access denied: {_called(model, min(missing))} does not exist, so it cannot "
                    "be told whose the rows are that belong to it"
                )
            states: list[Mapping[int, Mapping[str, Any]]] = [now]
            for changed, values in new:
                states.append(
                    {i: {**now[i], **values} for i in changed if i in now}
                    if changed
                    else {_NEW: values}
                )
            for state in states:
                await _check_owners(backend, model, owned, state, operation, chain)
        for model, ids in chain.take():
            following.setdefault(model, set()).update(ids)
        todo, changes = following, {}
    chain.check_ends()
    return existing


class _Chain:
    """Which row belongs to which, among rows of owned models."""

    def __init__(self) -> None:
        self._found: list[tuple[str, set[int]]] = []
        self._after: dict[tuple[str, int], set[tuple[str, int]]] = {}
        self._links: set[tuple[tuple[str, int], tuple[str, int]]] = set()

    def add(self, row: tuple[str, int], owner: tuple[str, int], *, is_link: bool = False) -> None:
        """With `is_link`, `owner` is what the link of `row` leads to."""
        self._found.append((owner[0], {owner[1]}))
        self._after.setdefault(row, set()).add(owner)
        if is_link:
            self._links.add((row, owner))

    def take(self) -> list[tuple[str, set[int]]]:
        found, self._found = self._found, []
        return found

    def check_ends(self) -> None:
        """Rows that belong to each other in a circle belong to nobody known.
        Only a row and the one behind it may: there the latter belongs to the
        former, and the link back is none to an owner."""
        for row, owner in self._links:
            if row in self._after.get(owner, ()):
                self._after[row].discard(owner)
        left = dict(self._after)
        while ends := [row for row, owners in left.items() if left.keys().isdisjoint(owners)]:
            for row in ends:
                del left[row]
        if left:
            raise OdooAccessDenied(
                f"Access denied: {_called(*min(left))} and others belong to each other, so it "
                "cannot be told whose they are"
            )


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
    chain: _Chain,
) -> None:
    """Puts the rows of owned models that these belong to into `chain`."""
    checked: set[tuple[str, str, bool]] = set()
    for row_id, row in rows.items():
        what = f"{_called(model, row_id)} belongs to"
        if owned.link and (linked := _id_of(row.get(owned.link), what)):
            chain.add((model, row_id), (owned.behind, linked), is_link=True)
        for link, origin in owned.origins:
            if record_id := _id_of(row.get(link), what):
                await check_owner(backend, origin, what, operation)
                if await owned_by(backend, origin):
                    chain.add((model, row_id), (origin, record_id))
        for name, id_name in owned.owners:
            if _is_empty(owner := row.get(name)):
                continue
            hidden_in = "" if _is_empty(row.get(_FIELD)) else row[_FIELD]
            if not isinstance(owner, str) or not isinstance(hidden_in, str):
                raise unexpected_answer()
            record_id = _id_of(row.get(id_name), what)
            if (owner, hidden_in, bool(record_id)) not in checked:
                checked.add((owner, hidden_in, bool(record_id)))
                await check_owner(backend, owner, what, operation)
                # The content of a field, which this login may not be allowed to see.
                if hidden_in and hidden_in not in await readable_fields(backend, owner):
                    raise OdooAccessDenied(
                        f"Access denied: {what} a field of '{owner}' that this user cannot see"
                    )
            if owned.link and (owner, record_id) == (model, row_id):
                continue  # taken over from the row behind it, which names this one
            if record_id and await owned_by(backend, owner):
                chain.add((model, row_id), (owner, record_id))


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
    known = await definitions(backend, model)
    names = [name for name, _ in owned.owners]
    given: dict[str, Any] = {}
    for name in [*names, _FIELD]:
        if name in values:
            given[name] = _given_text(values[name], f"{where}.{name}")
    for _, id_name in owned.owners:
        if id_name in values:
            kind = known.get(id_name, {}).get("type")
            given[id_name] = _given_id(values[id_name], kind, f"{where}.{id_name}")
    for link in [owned.link, *(link for link, _ in owned.origins)]:
        if link and link in values:
            given[link] = values[link]  # a many2one, checked as every other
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
            owner = await _model_with_id(backend, model, link, name, model_id, where)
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
    """The links that set the name of an owner, each with that field."""
    links = dict(owned.named_by)
    for name, _ in owned.owners:
        first, *rest = related_path(known.get(name, {}))
        if rest and first != owned.link:
            links[first] = name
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


def _given_id(value: Any, kind: Any, place: str) -> Any:
    """Odoo reads "2", 2.0 and true as numbers as well, so nothing but the
    plain form is let through."""
    if value is None or value is False:
        return False
    as_text = kind in _TEXTS
    fits = isinstance(value, str) and _TEXT_ID.fullmatch(value) if as_text else is_record_id(value)
    if not fits:
        form = "a record id as text" if as_text else "a record id"
        raise OdooRefused(
            f"Invalid value for {place}: it takes {form} or false, got {repr(value)[:100]}"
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
    owned = await owned_by(backend, model)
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


async def _model_with_id(
    backend: Backend, model: str, link: str, name: str, model_id: int, where: str
) -> str:
    """The name behind an id of `ir.model`. Where that is closed, a row that
    has the same link tells it: from there the caller has the id as well."""
    if await _is_readable(backend, IR_MODEL):
        query: list[Any] = [[model_id], ["model"]]
        rows = rows_by_id(await backend.call(IR_MODEL, "read", query, {}, write=False))
        found = rows.get(model_id, {}).get("model")
    else:
        await backend.check_access(model, "read")
        more = {"limit": 1, "context": {"active_test": False}}
        ids = await backend.call(model, "search", [[[link, "=", model_id]]], more, write=False)
        query = [ids, [name]]
        answer = await backend.call(model, "read", query, {}, write=False) if ids else []
        found = next((row.get(name) for row in rows_by_id(answer).values()), None)
    if not isinstance(found, str) or not found:
        raise OdooRefused(
            f"Invalid value for {where}.{link}: it cannot be told which model {model_id} is. "
            f"Look it up in {IR_MODEL}, which has to be enabled for that"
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
    known = await definitions(backend, model)
    needed = [name for name, _ in owned.owners] or [str(owned.link)]
    needed += [_FIELD] if model == ATTACHMENT else []
    if missing := [name for name in needed if name not in known]:
        raise OdooAccessDenied(
            f"Access denied: rows of '{model}' belong to records of other models, and without "
            f"its field {missing[0]} it cannot be told to which"
        )
    names = [*needed, *(id_name for _, id_name in owned.owners), _FIELD]
    names += [link for link, _ in owned.origins]
    # A row that takes its owner from the link needs no second look there.
    if owned.link and not any(
        related_path(known[name])[0] == owned.link for name, _ in owned.owners
    ):
        names.append(owned.link)
    return [name for name in dict.fromkeys(names) if name in known]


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
    if isinstance(link, str) and _TEXT_ID.fullmatch(link):
        link = int(link)
    if not is_record_id(link):
        raise OdooAccessDenied(
            f"Access denied: {what} a record that cannot be told from {repr(link)[:100]}"
        )
    return int(link)


def _called(model: str, row_id: int) -> str:
    kind = "attachment" if model == ATTACHMENT else f"{model} record"
    return f"{kind} {row_id}" if row_id != _NEW else f"a new {kind}"


__all__ = [
    "check_changes",
    "check_linked",
    "check_owner",
    "check_rows",
    "given_owner",
    "is_open",
    "open_models",
    "owned_by",
    "owner_condition",
    "visible_rows",
]
