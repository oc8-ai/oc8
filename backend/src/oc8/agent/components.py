"""Governed components: a small, core-owned catalogue of generic layouts an
agent may render in its run transcript instead of only prose (see
docs/superpowers/plans/2026-08-21-governed-components.md).

Core ships the LAYOUT only -- a title, an optional subtitle, a handful of
label/value pairs, an optional link. What goes INSIDE one is whatever the
agent already has from an ordinary, already-authorized MCP tool call earlier
in the same run: this module never fetches anything and names no vendor,
matching the rule the rest of oc8.agent.control_tools already holds. Every
layout here is available to every agent: components are presentation only, so
there is no per-agent grant (the legacy component_grant table is no longer
consulted).

Props are display data a model writes by hand, so a shape whose meaning is
unambiguous is taken as it comes instead of costing the person another model
step: an alias, cells given as an array, a number where text goes, a key that
does not exist (dropped and named, never rendered). What reaches the page is
still only what these models declare, with their types and lengths.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

# Unknown keys are dropped, not refused: `model_dump` carries declared fields
# only, so a dropped key cannot reach the page. `validate_props` names them.
_LENIENT = ConfigDict(extra="ignore")


def _cell_text(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    return value


class RecordCardField(BaseModel):
    model_config = _LENIENT
    label: str = Field(..., max_length=200)
    value: str = Field(..., max_length=500)

    @field_validator("value", mode="before")
    @classmethod
    def _scalar_value(cls, value: Any) -> Any:
        return _cell_text(value)


#: Other names models use for a field, tried only when the real one is absent.
_RECORD_CARD_ALIASES = {"facts": "fields"}


class RecordCardProps(BaseModel):
    """Props for the "record_card" layout: one entity, its key facts, an
    optional link back to the source system it came from."""

    model_config = _LENIENT
    title: str = Field(..., max_length=200)
    subtitle: str | None = Field(default=None, max_length=200)
    fields: list[RecordCardField] = Field(default_factory=list, max_length=20)
    link_label: str | None = Field(default=None, max_length=200)
    link_url: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for alias, real in _RECORD_CARD_ALIASES.items():
            if alias in out and real not in out:
                out[real] = out.pop(alias)
        return out

    # {"Used": "12 %"} says the same as [{"label": "Used", "value": "12 %"}].
    @field_validator("fields", mode="before")
    @classmethod
    def _mapping_as_pairs(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return [{"label": label, "value": v} for label, v in value.items()]
        return value


class DataTableColumn(BaseModel):
    model_config = _LENIENT
    key: str = Field(..., max_length=100)
    label: str = Field(..., max_length=200)


def _column(raw: Any) -> Any:
    """A column given as its heading, or with only one of key/label."""
    if isinstance(raw, str):
        return {"key": raw, "label": raw}
    if isinstance(raw, dict):
        key, label = raw.get("key"), raw.get("label")
        if isinstance(key, str) and label is None:
            return {**raw, "label": key}
        if isinstance(label, str) and key is None:
            return {**raw, "key": label}
    return raw


class DataTableProps(BaseModel):
    """Props for the "data_table" layout: a multi-row grid, e.g. a daily
    report (timesheet summary, ticket backlog). `rows` keys must match a
    `columns[].key` -- extra/missing keys just render as an empty cell,
    since this is display data, not something re-parsed downstream."""

    model_config = _LENIENT
    # The renderer leaves an empty title out.
    title: str = Field(default="", max_length=200)
    columns: list[DataTableColumn] = Field(..., min_length=1, max_length=20)
    rows: list[dict[str, str]] = Field(default_factory=list, max_length=500)
    caption: str | None = Field(default=None, max_length=500)

    # Models often send a column as just its heading, a row as an array of
    # cells in column order, and cells as raw numbers; accept all three rather
    # than burning a retry on a display-only shape.
    @model_validator(mode="before")
    @classmethod
    def _plain_shapes(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        columns = out.get("columns")
        if isinstance(columns, list):
            columns = out["columns"] = [_column(c) for c in columns]
        rows = out.get("rows")
        if isinstance(rows, list):
            keys = [
                c["key"]
                for c in (columns if isinstance(columns, list) else [])
                if isinstance(c, dict) and isinstance(c.get("key"), str)
            ]
            out["rows"] = [_row(row, keys) for row in rows]
        return out


def _row(row: Any, keys: list[str]) -> Any:
    if isinstance(row, list):
        # Cells beyond the last column have no heading to sit under.
        row = dict(zip(keys, row, strict=False))
    if isinstance(row, dict):
        return {k: _cell_text(v) for k, v in row.items()}
    return row


class ChartSeries(BaseModel):
    model_config = _LENIENT
    name: str = Field(..., max_length=100)
    values: list[float] = Field(..., max_length=100)


class ChartProps(BaseModel):
    """Props shared by "bar_chart" and "line_chart" -- one category axis
    (`labels`) and one or more numeric series plotted against it."""

    model_config = _LENIENT
    # The renderer leaves an empty title out.
    title: str = Field(default="", max_length=200)
    labels: list[str] = Field(..., min_length=1, max_length=100)
    series: list[ChartSeries] = Field(..., min_length=1, max_length=10)


#: The whole catalogue. A component_key not in here does not exist -- the
#: first of the two checks render_component makes (exists / valid props).
#: Every entry here is available to every agent; nothing is staged here that
#: isn't meant to be used yet.
COMPONENT_CATALOG: dict[str, type[BaseModel]] = {
    "record_card": RecordCardProps,
    "data_table": DataTableProps,
    "bar_chart": ChartProps,
    "line_chart": ChartProps,
}

_CHART_SHAPE = "[title], labels [text], series [{name, values [number per label]}]"
#: Each layout's props in one line, optional ones in brackets. The model reads
#: it twice: in the tool's description, and in the error for props that do
#: not fit -- one text, so the two cannot drift apart.
PROPS_SHAPE: dict[str, str] = {
    "record_card": "title, [subtitle], fields [{label, value}], [link_label, link_url]",
    "data_table": (
        "[title], columns [text], rows [{column: cell}] (one object per row), [caption]"
    ),
    "bar_chart": _CHART_SHAPE,
    "line_chart": _CHART_SHAPE,
}
_MAX_REPORTED_ERRORS = 3


class ComponentPropsError(ValueError):
    """Props that cannot be rendered. Its text is one line for the model:
    what was wrong and the shape to send -- never what was sent."""


def validate_props(component_key: str, raw: Any) -> tuple[BaseModel, list[str]]:
    """`raw` as the layout's props, plus the top-level keys that were dropped
    because the layout has no such field. Raises `ComponentPropsError`."""
    model = COMPONENT_CATALOG.get(component_key)
    if model is None:
        raise ComponentPropsError(f"no such component '{component_key}'")
    if not isinstance(raw, dict):
        raise ComponentPropsError("render_component requires a `props` object")
    try:
        props = model.model_validate(raw)
    except ValidationError as exc:
        # `loc: msg` only: pydantic's full text repeats the input and ends in
        # a documentation link, several lines per error.
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'props'}: {err['msg']}"
            for err in exc.errors(include_url=False, include_input=False)[:_MAX_REPORTED_ERRORS]
        )
        raise ComponentPropsError(
            f"invalid props for '{component_key}': {problems}. "
            f"Expected: {PROPS_SHAPE[component_key]}"
        ) from None
    known = set(model.model_fields)
    ignored = sorted(
        str(key)
        for key in raw
        if key not in known
        and not (key in _RECORD_CARD_ALIASES and model is RecordCardProps and _alias_used(raw, key))
    )
    return props, ignored


def _alias_used(raw: dict[str, Any], alias: str) -> bool:
    return _RECORD_CARD_ALIASES[alias] not in raw
