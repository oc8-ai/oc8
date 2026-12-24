"""What a model's fields are, which of them to read, and their values as JSON.

Everything here is about fields the caller may see: Odoo leaves the others out
of `fields_get`, so a hidden field looks like one that does not exist.
"""

from __future__ import annotations

import base64
import datetime as dt
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

from mcp_bridge.backend import Backend
from mcp_bridge.errors import OdooAccessDenied, OdooRefused, OdooUnreachable
from mcp_bridge.properties import PROPERTY_TYPES, is_link, linked_model, without_names

#: One model's fields as `fields_get` describes them. Shared: do not change it.
Definitions = Mapping[str, dict[str, Any]]

#: Rows of `read` by record id.
Rows = dict[int, dict[str, Any]]

ALL_FIELDS = "__all__"
MAX_DEFAULT_FIELDS = 15
DEFINITION_SECONDS = 300.0
MAX_CACHED_MODELS = 64
MAX_OUTLINES = 1000

#: What `definitions` asks Odoo for.
ATTRIBUTES = (
    "type",
    "string",
    "required",
    "readonly",
    "relation",
    "relation_field",
    "related",
    "selection",
    "store",
    "definition_record",
    "definition_record_field",
)
TO_MANY = frozenset({"one2many", "many2many"})
RELATIONAL = TO_MANY | {"many2one"}
#: Who changed a record when: on every model, and rarely what is asked for.
BOOKKEEPING = frozenset({"create_uid", "create_date", "write_uid", "write_date"})


class OpenFields(dict[str, dict[str, Any]]):
    """The fields of a model without those in `closed`, which show data of a
    model that is not open (see `related`), and those in `secret`, which may
    hold a password or key. Each closed one is there with that model."""

    def __init__(
        self, fields: Definitions, closed: Mapping[str, str], secret: Collection[str]
    ) -> None:
        super().__init__(fields)
        self.closed = closed
        self.secret = secret


def closed_fields(defs: Definitions) -> Mapping[str, str]:
    return defs.closed if isinstance(defs, OpenFields) else {}


def secret_fields(defs: Definitions) -> Collection[str]:
    return defs.secret if isinstance(defs, OpenFields) else ()


def check_not_closed(model: str, defs: Definitions, name: str) -> None:
    """Say why the field is not in `defs`, if that is because it is closed."""
    if name in secret_fields(defs):
        raise OdooAccessDenied(
            f"Access denied: Field '{name}' on '{model}' may hold a password or key, and such a "
            "field is never read on a direct connection."
        )
    origin = closed_fields(defs).get(name)
    if origin is None:
        return
    whose = f"'{origin}'" if origin else "a model that cannot be told"
    raise OdooAccessDenied(
        f"Access denied: Field '{name}' on '{model}' shows data of {whose}, which is not open or "
        "can hold rows of closed models. Which models are open, is set under the areas of the "
        "Odoo login in oc8."
    )


_VALUE_TYPES = frozenset(
    {
        "char",
        "integer",
        "float",
        "monetary",
        "boolean",
        "date",
        "datetime",
        "selection",
        "many2one",
    }
)
#: Fields that tell most about a record, best first.
_COMMON = (
    "name",
    "active",
    "state",
    "stage_id",
    "ref",
    "code",
    "default_code",
    "email",
    "phone",
    "partner_id",
    "date",
    "date_order",
    "invoice_date",
    "invoice_date_due",
    "date_deadline",
    "amount_total",
    "amount_residual",
    "expected_revenue",
    "list_price",
    "currency_id",
    "priority",
    "parent_id",
    "child_ids",
    "category_id",
    "tag_ids",
    "user_id",
    "user_ids",
    "team_id",
    "project_id",
    "product_id",
    "city",
    "country_id",
    "company_id",
)
_RANK = {name: rank for rank, name in enumerate(_COMMON)}

#: Types that can hold a secret. "Has a password" as a yes/no is none, and a
#: link to a record shows its name only.
_SECRET_TYPES = frozenset({"char", "text", "html", "json", "binary"})
#: Matched against the technical name and the label: a field made in Studio is
#: called x_studio_char_1 and only its label says "Password".
_SECRET = re.compile(
    r"passw|passphrase|passcode|kennwort|token(?![ _]type)|credential|secret(?!ar)|signup_url"
    r"|hmac|webhook|sha[ _](?:request|response)|access[ _]code"
    r"|(?<![^\W_])(?:pass|pwd|pin|otp|totp|cvv|cvc)(?![^\W_])"
    r"|(?<![^\W_])(?:api|private|access|auth|client|encryption|signing|transaction|signature"
    r"|licen[cs]e|merchant|shared|security|master)[ _-]?keys?(?![^\W\d_])",
    re.IGNORECASE,
)

_ZONED_TIME = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d(?::?\d\d)?)",
    re.ASCII | re.IGNORECASE,
)
_ODOO_TIME = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?", re.ASCII)

_now = time.monotonic

# ---- field metadata ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Cached:
    expires: float
    fields: Definitions


#: Per backend, because what `fields_get` lists depends on the login's rights.
_Caches = WeakKeyDictionary[Backend, OrderedDict[str, _Cached]]
_cache: _Caches = WeakKeyDictionary()
_outlines: _Caches = WeakKeyDictionary()


async def definitions(backend: Backend, model: str) -> Definitions:
    """The fields of `model`. Check access to the model first."""
    return await _remembered(backend, model, lambda: _fetch_definitions(backend, model))


async def _fetch_definitions(backend: Backend, model: str) -> Definitions:
    fields = await backend.call(
        model, "fields_get", [], {"attributes": list(ATTRIBUTES)}, write=False
    )
    return as_definitions(fields)


def as_definitions(answer: Any) -> Definitions:
    if not isinstance(answer, dict) or not all(isinstance(d, dict) for d in answer.values()):
        raise unexpected_answer()
    return answer


async def outline(backend: Backend, model: str, names: Collection[str]) -> Definitions:
    """Which of these fields a model has, for a look at many models."""
    query = {"attributes": ["type"], "allfields": sorted(names)}

    async def fetch() -> Definitions:
        return as_definitions(await backend.call(model, "fields_get", [], query, write=False))

    return await _remembered(backend, f"{model} {' '.join(sorted(names))}", fetch, _outlines)


async def property_definitions(backend: Backend, model: str, field: str) -> Definitions:
    """The properties of the `properties` field `field`, by technical name.

    `fields_get` does not list them: each record they belong to (the project of
    a task) defines its own. Reading them there needs access to that model.
    """
    key = f"{model}.{field}"
    return await _remembered(
        backend, key, lambda: _fetch_property_definitions(backend, model, field)
    )


#: How many records are searched for property definitions.
_MAX_DEFINING_RECORDS = 500


async def _fetch_property_definitions(backend: Backend, model: str, field: str) -> Definitions:
    source = _source(await definitions(backend, model), field)
    if source is None:
        return {}
    owner, column = source
    await backend.check_access(owner, "read")
    archived_too = {"context": {"active_test": False}}
    ids = await backend.call(
        owner,
        "search",
        [[[column, "!=", False]]],
        {"limit": _MAX_DEFINING_RECORDS, **archived_too},
        write=False,
    )
    rows = await backend.call(owner, "read", [ids, [column]], {}, write=False) if ids else []
    return _merged(rows, column)


async def definitions_of(
    backend: Backend, model: str, field: str, owner_ids: Collection[int]
) -> dict[int, Definitions] | None:
    """Like `property_definitions`, but what each of these records defines, and
    as it is now. None if `fields_get` does not tell where that is."""
    source = _source(await definitions(backend, model), field)
    if source is None:
        return None
    owner, column = source
    await backend.check_access(owner, "read")
    query = [list(owner_ids), [column]]
    rows = rows_by_id(await backend.call(owner, "read", query, {}, write=False))
    if missing := [i for i in owner_ids if i not in rows]:
        raise OdooRefused(f"Record(s) not found: {owner} with ID(s) {missing}")
    return {i: _merged([rows[i]], column) for i in owner_ids}


def _source(fields: Definitions, field: str) -> tuple[str, str] | None:
    """The model that defines the properties of `field`, and its field."""
    link = fields.get(str(fields[field].get("definition_record")), {})
    owner, column = link.get("relation"), fields[field].get("definition_record_field")
    return (owner, column) if isinstance(owner, str) and isinstance(column, str) else None


def related_path(definition: Mapping[str, Any]) -> list[str]:
    """The fields a related field goes through; `[""]` for another one."""
    related = definition.get("related") or ""
    return related.split(".") if isinstance(related, str) else [str(part) for part in related]


def _merged(rows: Iterable[Mapping[str, Any]], column: str) -> Definitions:
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        for item in row.get(column) or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                known = found.setdefault(item["name"], {"type": item.get("type"), "relations": []})
                if is_link(item) and linked_model(item) not in known["relations"]:
                    known["relations"].append(linked_model(item))
    return found


async def _remembered(
    backend: Backend,
    key: str,
    fetch: Callable[[], Any],
    caches: _Caches | None = None,
) -> Definitions:
    most = MAX_CACHED_MODELS if caches is None else MAX_OUTLINES
    cache = (_cache if caches is None else caches).setdefault(backend, OrderedDict())
    cached = cache.get(key)
    if cached is None or cached.expires <= _now():
        asked = _now()
        cached = _Cached(asked + DEFINITION_SECONDS, await fetch())
        cache[key] = cached
    cache.move_to_end(key)
    while len(cache) > most:
        cache.popitem(last=False)
    return cached.fields


# ---- which fields to read ----------------------------------------------------


def is_password_like(name: str, definition: Mapping[str, Any]) -> bool:
    """Whether the field looks like it holds a password, key or token."""
    if definition.get("type") not in _SECRET_TYPES:
        return False
    return bool(_SECRET.search(name) or _SECRET.search(str(definition.get("string") or "")))


def default_fields(defs: Definitions) -> list[str]:
    """What to read when nobody said which fields: at most 15.

    First `id` and `display_name`, then what the model requires, then the
    fields in `_COMMON`, then other stored fields with a simple value. Never a
    file, HTML or something password-like.
    """

    def usable(name: str) -> bool:
        kind = defs[name].get("type")
        return kind not in ("binary", "html") and not is_password_like(name, defs[name])

    def by_rank(names: Iterable[str]) -> list[str]:
        return sorted(names, key=lambda name: (_RANK.get(name, len(_RANK)), name))

    candidates = [name for name in defs if usable(name)]
    chosen: list[str] = [name for name in ("id", "display_name") if name in candidates]
    chosen += by_rank(name for name in candidates if defs[name].get("required"))
    chosen += by_rank(name for name in candidates if name in _RANK)
    chosen += sorted(
        name
        for name in candidates
        if defs[name].get("store")
        and defs[name].get("type") in _VALUE_TYPES
        and name not in BOOKKEEPING
    )
    return list(dict.fromkeys(chosen))[:MAX_DEFAULT_FIELDS]


@dataclass(frozen=True, slots=True)
class Selection:
    """The fields one read asks for; `id` is always among them, first."""

    names: list[str]
    method: str  # "smart_defaults", "all" or "explicit"
    withheld: list[str]

    @property
    def withheld_note(self) -> str | None:
        if not self.withheld:
            return None
        return (
            f"Credential-like field(s) withheld: {', '.join(self.withheld)} — request explicitly "
            "by name to include (use the 'fields' parameter)."
        )


def select_fields(model: str, defs: Definitions, requested: list[str] | None) -> Selection:
    """None and an empty list mean the default, `__all__` every field."""
    named = [name for name in requested or [] if name != ALL_FIELDS]
    require_fields(model, defs, named)
    secret = sorted(n for n in defs if is_password_like(n, defs[n]) and n not in named)
    if not requested:
        names, method = default_fields(defs), "smart_defaults"
    elif ALL_FIELDS in requested:
        hidden = set(secret)
        names, method = [name for name in defs if name not in hidden], "all"
    else:
        names, method, secret = named, "explicit", []
    return Selection(list(dict.fromkeys(["id", *names])), method, secret)


def require_fields(model: str, defs: Definitions, names: Collection[str]) -> None:
    """Raise for names that are not fields of `model`, or closed ones."""
    for name in names:
        check_not_closed(model, defs, name)
    unknown = [name for name in dict.fromkeys(names) if name not in defs]
    if unknown:
        one = len(unknown) == 1
        raise OdooRefused(
            f"Invalid field{'' if one else 's'} {', '.join(map(repr, unknown))} on {model}: "
            f"{'it does' if one else 'they do'} not exist, or this user cannot see "
            f"{'it' if one else 'them'}"
        )


# ---- values ------------------------------------------------------------------


def binary_uri(model: str, record_id: int, field: str) -> str:
    return f"odoo://{model}/record/{record_id}/{field}"


def record_values(
    model: str,
    row: Mapping[str, Any],
    names: Collection[str],
    defs: Definitions,
    open_models: Collection[str] = frozenset(),
) -> dict[str, Any]:
    """One row of `read` as it goes to the agent: `id` and `names`, no more.

    A file is replaced by the address it can be read at, a time gets its zone;
    everything else stays as Odoo sent it, `false` for an empty value included.
    Properties show the names of linked records only for `open_models`, which
    `properties.open_models` finds out.
    """
    values: dict[str, Any] = {"id": row["id"]}
    for name in names:
        if name in row:
            value, kind = row[name], defs[name].get("type")
            if kind == "binary":
                values[name] = binary_uri(model, row["id"], name) if value else False
            elif kind in PROPERTY_TYPES:
                values[name] = plain(without_names(value, open_models))
            elif kind == "datetime" and isinstance(value, str) and _ODOO_TIME.fullmatch(value):
                values[name] = f"{value.replace(' ', 'T')}+00:00"
            else:
                values[name] = plain(value)
    return values


def iso_time(value: dt.datetime) -> str:
    """Odoo's times are UTC, and come without a zone."""
    aware = value.astimezone(dt.UTC) if value.tzinfo else value.replace(tzinfo=dt.UTC)
    return aware.isoformat()


def odoo_time(value: dt.datetime) -> str:
    """The form Odoo itself writes, as in a group's domain."""
    utc = value.astimezone(dt.UTC) if value.tzinfo else value
    return utc.strftime("%Y-%m-%d %H:%M:%S")


def writable_time(value: Any) -> Any:
    """A time with a zone, as `record_values` gives it, in the form Odoo takes.
    Anything else stays as it is, for Odoo to judge."""
    if not isinstance(value, str) or not _ZONED_TIME.fullmatch(value):
        return value
    try:
        utc = dt.datetime.fromisoformat(value.upper()).astimezone(dt.UTC)
    except (ValueError, OverflowError):
        return value
    return utc.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")


def plain(value: Any, time_text: Callable[[dt.datetime], str] = iso_time) -> Any:
    """`value` with only what JSON knows: bytes become base64."""
    if isinstance(value, Mapping):
        return {str(key): plain(item, time_text) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [plain(item, time_text) for item in value]
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, dt.datetime):
        return time_text(value)
    if isinstance(value, dt.date):
        return value.isoformat()
    return value


def rows_by_id(answer: Any) -> Rows:
    if not isinstance(answer, list) or not all(isinstance(r, dict) and "id" in r for r in answer):
        raise unexpected_answer()
    return {row["id"]: row for row in answer}


def unexpected_answer() -> OdooUnreachable:
    return OdooUnreachable("Odoo's answer does not have the expected form.")
