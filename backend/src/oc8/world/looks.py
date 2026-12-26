"""How a record is shown to people: the words its capa has for its fields and states,
and the link to it in its system.

Only what a `SeenRef` has is put into words, so nothing here has to ask who may see what.
What a source needs for it is read once in a question (`looked`), however many records
the answer has.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.world.contract import EntityDecl, FactType, FieldDecl
from oc8.world.sources import Login, leads_to, login_of, mapped
from oc8.world.translate import as_date, as_written, kept

if TYPE_CHECKING:
    from oc8.capas.manifest import ToolPackConnection
    from oc8.records.links import LinkContext
    from oc8.world.sight import SeenRef, WorldSight

_UNDECLARED = EntityDecl(kind="document", name="-", changed="-", created="-")


@dataclass(frozen=True)
class Word:
    """A text of the capa in English, and what its catalogs have of it."""

    text: str
    translations: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Fact:
    """A field of a record. Without a word of the capa its label is the field's name."""

    key: str
    label: str
    label_translations: Mapping[str, str]
    #: `date`: `value` is a day or a time in UTC, as ISO 8601 writes them.
    type: FactType
    value: Any
    #: What one of a few choices is called; None: `value` is what there is to show.
    value_label: str | None = None
    value_label_translations: Mapping[str, str] = field(default_factory=dict)
    #: Of `money`, as the system calls it.
    currency: str | None = None


@dataclass(frozen=True)
class Column:
    """A field of what a query finds. `type`: as of a `Fact`, `text` where a value is
    not of the declared one."""

    key: str
    label: str
    label_translations: Mapping[str, str]
    type: FactType


@dataclass(frozen=True)
class Look:
    """What the records of one source are shown with."""

    entities: Mapping[str, EntityDecl]
    i18n: Mapping[str, Mapping[str, str]]
    #: Where a link leads with the organisation's login, and with the person's own.
    of_all: LinkContext | None
    of_own: LinkContext | None

    def _word(self, text: str) -> Word:
        from oc8.capas.i18n import translations_for

        return Word(text, translations_for(self.i18n, text))

    def status(self, ref: SeenRef) -> Word | None:
        if ref.status is None:
            return None
        decl = self.entities.get(ref.entity, _UNDECLARED)
        declared = decl.shown_as.get(decl.status or "")
        return self._value(declared, ref.status) or Word(ref.status)

    def field(self, ref: SeenRef, name: str) -> Word:
        """What a field of the record is called; its name where the capa has no word."""
        declared = self.entities.get(ref.entity, _UNDECLARED).shown_as.get(name)
        return self._word(declared.label) if declared is not None else Word(name)

    def value(self, ref: SeenRef, name: str, value: Any) -> Word | None:
        """What this value of the field is called. None: it is what there is to show."""
        return self._value(self.entities.get(ref.entity, _UNDECLARED).shown_as.get(name), value)

    def _value(self, declared: FieldDecl | None, value: Any) -> Word | None:
        text = declared.values.get(as_written(value)) if declared is not None else None
        return self._word(text) if text is not None else None

    def facts(self, ref: SeenRef) -> list[Fact]:
        """In the order the capa has them. An empty field is left out, and a currency
        is told with its amounts."""
        decl = self.entities.get(ref.entity, _UNDECLARED)
        currencies = {one.currency for one in decl.shown_as.values()}
        names = [name for name in decl.facts if name in ref.facts]
        names += [name for name in ref.facts if name not in decl.facts]
        return [
            self._fact(decl, ref.facts, name)
            for name in names
            if ref.facts[name] is not None and name not in currencies
        ]

    def table(
        self, entity: str, fields: Sequence[str], records: Sequence[Mapping[str, Any]]
    ) -> tuple[list[Column], list[list[Fact]]]:
        """These fields of live `records` as facts, for each record one of every column, in
        the order of `fields`. A currency is told with its amounts."""
        decl = self.entities.get(entity, _UNDECLARED)
        shown = [decl.shown_as.get(name) for name in fields]
        currencies = {one.currency for one in shown if one is not None}
        names = [name for name in fields if name != "id" and name not in currencies]
        rows = []
        for record in records:
            values = {name: kept(record.get(name)) for name in fields}
            rows.append([self._fact(decl, values, name) for name in names])
        columns = []
        for n, name in enumerate(names):
            declared = decl.shown_as.get(name)
            label = self._word(declared.label) if declared is not None else Word(name)
            type_: FactType = declared.type if declared is not None else "text"
            if any(row[n].value is not None and row[n].type != type_ for row in rows):
                type_ = "text"
            columns.append(Column(name, label.text, label.translations, type_))
        return columns, rows

    def _fact(self, decl: EntityDecl, facts: Mapping[str, Any], name: str) -> Fact:
        declared, value = decl.shown_as.get(name), facts[name]
        label = self._word(declared.label) if declared is not None else Word(name)
        is_number = isinstance(value, int | float) and not isinstance(value, bool)
        type_: FactType = declared.type if declared is not None else "text"
        currency = None
        if type_ == "date":
            if (day := as_date(value)) is None:
                type_ = "text"
            else:
                value = day
        elif type_ in ("money", "number"):
            held = facts.get(declared.currency) if declared is not None else None
            if value is not None and held is not None:
                currency = str(held)
            type_ = type_ if is_number else "text"
        called = self._value(declared, value)
        return Fact(
            key=name,
            label=label.text,
            label_translations=label.translations,
            type=type_,
            value=value,
            value_label=called.text if called is not None else None,
            value_label_translations=called.translations if called is not None else {},
            currency=currency,
        )

    def url(self, sight: WorldSight, ref: SeenRef) -> str | None:
        """None where the capa has no address for it, or nobody can tell where it is."""
        from oc8.records.links import link_for

        released = ref.entity in sight.kinds.get(ref.source_id, ())
        context = self.of_all if released or ref.source_id not in sight.own else self.of_own
        return link_for(context, entity=ref.entity, ref=ref.record_id)


#: Of a source whose capa declares nothing any more.
NO_LOOK: Final = Look({}, {}, None, None)


async def looked(db: AsyncSession, sight: WorldSight) -> None:
    """Have `sight.looks` for every source the asker may see something of. How many
    there are says nothing of their records."""
    ids = {id_ for id_, kinds in sight.kinds.items() if kinds} | sight.own.keys()
    if ids <= sight.looks.keys():
        return
    from oc8.capas.discovery import find_plugin

    source = m.WorldSource
    rows = await db.execute(
        select(source, m.McpConnection)
        .join(m.McpConnection, m.McpConnection.id == source.connection_id)
        .where(one_of(source.id, ids))
    )
    looks: dict[uuid.UUID, Look] = {}
    for one, conn in rows.tuples().all():
        if (found := mapped(conn)) is None:
            continue
        declared, world = found
        plugin = find_plugin(str((conn.config or {}).get("_plugin_name", "")))
        own = sight.own.get(one.id)
        looks[one.id] = Look(
            world.entities,
            plugin.i18n if plugin is not None else {},
            _leading_to(one, conn, declared, await login_of(db, one)),
            _leading_to(one, conn, declared, own.login) if own is not None else None,
        )
    sight.looks.update(looks)


def _leading_to(
    source: m.WorldSource,
    conn: m.McpConnection,
    declared: ToolPackConnection,
    login: Login | None,
) -> LinkContext | None:
    from oc8.connections.integrations import integration_of_row
    from oc8.records.links import link_context

    integration = integration_of_row(conn)
    if login is None or integration is None or not leads_to(conn, login, source):
        return None
    env: dict[str, str] = {}
    if isinstance(login, m.Credential):
        # The plain fields only: a secret is not in them.
        values = login.field_values or {}
        fields = integration.credential_env_fields
        env = {name: str(values[of]) for name, of in fields.items() if values.get(of)}
        base = declared.record_url.base_url_path if declared.record_url else []
        if base[:1] == ["env"] and base[-1] in fields and base[-1] not in env:
            return None  # else the capa's example address would be taken
    return link_context(conn, env)


__all__ = ["NO_LOOK", "Column", "Fact", "Look", "Word", "looked"]
