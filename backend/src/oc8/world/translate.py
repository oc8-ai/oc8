"""What a fetched record is to the map, by what its capa declares. Pure: nothing
is asked and nothing stored here.

A field that was not asked for is not known, which is not the same as empty: it is
left out, and what is stored of it stays (`Translated`). Of a link only the id is
taken, never the text beside it (`contract.LinkDecl`).
"""

from __future__ import annotations

import datetime as dt
import math
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

from oc8.models.world import NAME_CHARS
from oc8.world.contract import WITHIN_A_THING, Condition, EntityDecl
from oc8.world.keys import normalise

_EPOCH: Final = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


class Unreadable(ValueError):
    """The record says not even which it is or when it changed. Without its
    content: it is data of the system."""


@dataclass(frozen=True)
class LinkTo:
    kind: str
    entity: str
    record_id: str

    @property
    def names_another(self) -> bool:
        """As `LinkDecl.names_another`."""
        return self.kind not in WITHIN_A_THING


@dataclass(frozen=True)
class Watched:
    """A field whose change is an event, as it is now and in the form it is
    stored in. Without `field`: that the record was created."""

    what: str
    field: str = ""
    value: Any = None
    #: Only a change to one of these is one. Empty: any change.
    to: tuple[Any, ...] = ()
    #: Stored as the status, otherwise as a fact.
    is_status: bool = False
    #: It shows another record's text, which may be reworded there.
    is_relation: bool = False


@dataclass(frozen=True)
class Translated:
    #: Columns of `WorldRef`, only those that are known.
    ref: dict[str, Any]
    #: Rule -> value, None for none; a rule whose field is not known is missing.
    keys: dict[str, str | None]
    links: frozenset[LinkTo]
    events: tuple[Watched, ...]
    #: It comes in only when another record names it (`only_when_linked`).
    waits: bool


def translate(decl: EntityDecl, record: Mapping[str, Any]) -> Translated:
    """`record`: its `id` and the fields it was asked for."""
    part = decl.part_of
    is_part = part is not None and _holds(part.when, record) is True
    name = record.get(decl.name)
    kind = _kind(decl, record)
    if part is not None and is_part:
        name, kind = record.get(part.name or decl.name), part.kind
    record_id = str(record["id"])
    if _clean(record_id) != record_id:
        raise Unreadable("id")
    created = _time(record.get(decl.created))
    ref: dict[str, Any] = {
        "record_id": record_id,
        "kind": kind,
        "name": (_text(name) or record_id)[:NAME_CHARS],
        "created_there": created,
        "changed_there": changed_at(decl, record) or created or _EPOCH,
        "facts": {field: kept(record[field]) for field in decl.facts if field in record},
    }
    if decl.status is None or decl.status in record:
        ref["status"] = _text(record.get(decl.status)) if decl.status else None
    if decl.due is None or decl.due in record:
        ref["due_on"] = _day(record.get(decl.due)) if decl.due else None
    _put(ref, "is_open", decl.open_when, record, without=None)
    _put(ref, "archived", decl.archived_when, record, without=False)
    if is_part:
        ref["roles"] = []
    else:
        roles = {
            role.role: _holds(role.when, record)
            for role in decl.roles
            if linked_id(record.get(role.field)) is not None
        }
        if None not in roles.values():
            ref["roles"] = sorted({role for role, has in roles.items() if has})
    links = _links(decl, record, is_part=is_part)
    return Translated(
        ref=ref,
        keys=dict.fromkeys(decl.keys) if is_part else _keys(decl, record, links),
        links=links,
        events=_events(decl, record),
        waits=_holds(decl.only_when_linked, record) is True if decl.only_when_linked else False,
    )


def keys_of_waiting(decl: EntityDecl, record: Mapping[str, Any]) -> set[tuple[Any, str]]:
    """The keys (rule, value) of a record that comes in only when another names it, or
    may be one. None of any other."""
    if decl.only_when_linked is None or _holds(decl.only_when_linked, record) is False:
        return set()
    part = decl.part_of
    if part is not None and _holds(part.when, record) is True:
        return set()
    found = _keys(decl, record, _links(decl, record, is_part=False))
    return {(rule, value) for rule, value in found.items() if value is not None}


def changed_at(decl: EntityDecl, record: Mapping[str, Any]) -> dt.datetime | None:
    """When the record changed in its system; None: it does not say."""
    value = record.get(decl.changed)
    found = _time(value)
    if found is None and not _is_empty(value):
        raise Unreadable("change time")
    return found


def linked_id(value: Any) -> int | str | None:
    """The id a link holds, whatever stands beside it."""
    if isinstance(value, Mapping):
        value = value.get("id")
    elif isinstance(value, list | tuple):
        value = value[0] if value else None
    if isinstance(value, bool) or not isinstance(value, int | str) or value == "":
        return None
    return value


def as_id(record_id: str) -> int | str:
    """A stored id as the system's filters take it: a number stays a number."""
    return int(record_id) if re.fullmatch(r"0|[1-9][0-9]{0,18}", record_id) else record_id


def kept(value: Any) -> Any:
    """A value as the map stores it: a text, a number, true, or None for an empty
    one. Of a relation its text."""
    if _is_empty(value):
        return None
    if isinstance(value, list | tuple):
        # `[id, text]`; a list of anything else is no single value.
        if len(value) == 2 and isinstance(value[1], str) and not isinstance(value[0], list):
            return _text(value[1])
        return None
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if isinstance(value, bool | int | float) else None


def _is_empty(value: Any) -> bool:
    return value is None or value is False or value == "" or value == [] or value == {}


def _clean(value: str) -> str:
    """Without what the database cannot store."""
    return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _text(value: Any) -> str | None:
    if isinstance(value, str):
        return _clean(value).strip()[:NAME_CHARS] or None
    found = kept(value)
    return None if found is None else str(found)


def _time(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        found = dt.datetime.fromisoformat(value)
        # Without a zone a system means UTC.
        return found.astimezone(dt.UTC) if found.tzinfo else found.replace(tzinfo=dt.UTC)
    except (ValueError, OverflowError):
        return None


def as_date(value: Any) -> str | None:
    """A kept day or time as ISO 8601 writes it; None: it is neither."""
    found = _time(value)
    if found is None:
        return None
    is_day = isinstance(value, str) and len(value.strip()) == len("2026-01-31")
    return found.date().isoformat() if is_day else found.isoformat()


def as_written(value: Any) -> str:
    """A value as JSON writes it, which is how a declaration names it."""
    return str(value).lower() if isinstance(value, bool) else str(value)


def _day(value: Any) -> dt.date | None:
    found = _time(value)
    return found.date() if found is not None else None


# ---------------------------------------------------------------- conditions


def _holds(condition: Condition | None, record: Mapping[str, Any]) -> bool | None:
    """None: a field it tests was not asked for."""
    if condition is None:
        return True
    if any(field not in record for field, _, _ in condition):
        return None
    return all(_passes(record[field], operator, to) for field, operator, to in condition)


def _passes(value: Any, operator: str, to: Any) -> bool:
    if isinstance(value, list | tuple | Mapping):
        value = linked_id(value)
    if operator in ("in", "not in"):
        return any(same(value, one) for one in to) == (operator == "in")
    if operator in ("=", "!="):
        return same(value, to) == (operator == "=")
    if _is_empty(value) or isinstance(value, str) != isinstance(to, str):
        return False
    compared: dict[str, bool] = {
        "<": value < to,
        "<=": value <= to,
        ">": value > to,
        ">=": value >= to,
    }
    return compared[operator]


def same(value: Any, to: Any) -> bool:
    if _is_empty(value) or _is_empty(to):
        return _is_empty(value) and _is_empty(to)
    # 1 is not true.
    return isinstance(value, bool) == isinstance(to, bool) and bool(value == to)


def _put(
    ref: dict[str, Any],
    column: str,
    condition: Condition | None,
    record: Mapping[str, Any],
    *,
    without: bool | None,
) -> None:
    if condition is None:
        ref[column] = without
    elif (held := _holds(condition, record)) is not None:
        ref[column] = held


# --------------------------------------------------------------------- parts


def _kind(decl: EntityDecl, record: Mapping[str, Any]) -> str:
    for field, kinds in decl.kind_when.items():
        value = record.get(field)
        written = as_written(value)
        if written in kinds:
            return kinds[written]
    return decl.kind


def _links(decl: EntityDecl, record: Mapping[str, Any], *, is_part: bool) -> frozenset[LinkTo]:
    if is_part and decl.part_of is not None:
        found = [("part_of", decl.part_of.entity, record.get(decl.part_of.field))]
    else:
        found = [
            (link.kind, link.entity, record.get(link.field))
            for link in decl.links
            if _holds(link.when, record) is True
        ]
    return frozenset(
        LinkTo(kind, entity, _clean(str(to)))
        for kind, entity, value in found
        if (to := linked_id(value)) is not None
    )


def _keys(
    decl: EntityDecl, record: Mapping[str, Any], links: Collection[LinkTo]
) -> dict[str, str | None]:
    found: dict[str, str | None] = {}
    for rule, field in decl.keys.items():
        if field in record:
            value = _text(record[field])
            found[rule] = normalise(rule, value) if value is not None else None
    if "vat" in found and any(link.kind == "works_at" for link in links):
        # Its employer's, which the system writes on every employee.
        found["vat"] = None
    return found


def _events(decl: EntityDecl, record: Mapping[str, Any]) -> tuple[Watched, ...]:
    found = []
    for event in decl.events:
        if not event.field:
            found.append(Watched(event.what))
        elif event.field in record:
            is_status = event.field == decl.status
            value = record[event.field]
            found.append(
                Watched(
                    event.what,
                    event.field,
                    _text(value) if is_status else kept(value),
                    tuple(event.to),
                    is_status,
                    event.field in decl.shows,
                )
            )
    return tuple(found)
