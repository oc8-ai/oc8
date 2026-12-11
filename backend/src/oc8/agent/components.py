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


def _heading_text(value: Any) -> Any:
    """A heading or label given as a number (a year, an index) as text. None
    stays None: a missing heading is not an empty one."""
    return value if value is None else _cell_text(value)


def _without_null_title(data: dict[str, Any]) -> dict[str, Any]:
    """`title: null` is a title that was not given. A number is its text."""
    out = dict(data)
    if out.get("title") is None:
        out.pop("title", None)
    else:
        out["title"] = _heading_text(out["title"])
    return out


class RecordCardField(BaseModel):
    model_config = _LENIENT
    label: str = Field(..., max_length=200)
    value: str = Field(..., max_length=500)

    @field_validator("value", mode="before")
    @classmethod
    def _scalar_value(cls, value: Any) -> Any:
        return _cell_text(value)

    @field_validator("label", mode="before")
    @classmethod
    def _scalar_label(cls, value: Any) -> Any:
        return _heading_text(value)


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
        out = _without_null_title(data)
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
    """A column given as its heading (text or a number), or with only one of
    key/label."""
    if isinstance(raw, str | int | float) and not isinstance(raw, bool):
        heading = _heading_text(raw)
        return {"key": heading, "label": heading}
    if isinstance(raw, dict):
        key, label = _heading_text(raw.get("key")), _heading_text(raw.get("label"))
        if key is None and isinstance(label, str):
            key = label
        if label is None and isinstance(key, str):
            label = key
        return {**raw, "key": key, "label": label}
    return raw


def _unique_keys(columns: list[Any]) -> list[tuple[str, str]]:
    """Gives every column a key of its own -- two columns under one heading
    would otherwise share one cell per row -- and returns (new key, the key
    as sent) for each column that has one."""
    seen: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for column in columns:
        if not isinstance(column, dict) or not isinstance(column.get("key"), str):
            continue
        sent = key = column["key"]
        n = 2
        while key in seen:
            key = f"{sent} ({n})"
            n += 1
        seen.add(key)
        column["key"] = key
        pairs.append((key, sent))
    return pairs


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
        out = _without_null_title(data)
        columns = out.get("columns")
        pairs: list[tuple[str, str]] = []
        if isinstance(columns, list):
            columns = out["columns"] = [_column(c) for c in columns]
            pairs = _unique_keys(columns)
        rows = out.get("rows")
        if isinstance(rows, list):
            out["rows"] = [_row(row, pairs) for row in rows]
        return out


def _row(row: Any, pairs: list[tuple[str, str]]) -> Any:
    if isinstance(row, list):
        # Cells beyond the last column have no heading to sit under.
        row = dict(zip((key for key, _sent in pairs), row, strict=False))
    elif isinstance(row, dict):
        # Keyed by the headings as sent: a renamed duplicate column still
        # shows the value of its heading.
        row = {str(k): v for k, v in row.items()}
        for key, sent in pairs:
            if key != sent and key not in row and sent in row:
                row[key] = row[sent]
    if isinstance(row, dict):
        return {k: _cell_text(v) for k, v in row.items()}
    return row


class ChartSeries(BaseModel):
    model_config = _LENIENT
    name: str = Field(..., max_length=100)
    values: list[float] = Field(..., max_length=100)

    @field_validator("name", mode="before")
    @classmethod
    def _scalar_name(cls, value: Any) -> Any:
        return _heading_text(value)


class ChartProps(BaseModel):
    """Props shared by "bar_chart" and "line_chart" -- one category axis
    (`labels`) and one or more numeric series plotted against it."""

    model_config = _LENIENT
    # The renderer leaves an empty title out.
    title: str = Field(default="", max_length=200)
    labels: list[str] = Field(..., min_length=1, max_length=100)
    series: list[ChartSeries] = Field(..., min_length=1, max_length=10)

    @model_validator(mode="before")
    @classmethod
    def _plain_shapes(cls, data: Any) -> Any:
        return _without_null_title(data) if isinstance(data, dict) else data

    @field_validator("labels", mode="before")
    @classmethod
    def _scalar_labels(cls, value: Any) -> Any:
        return [_heading_text(v) for v in value] if isinstance(value, list) else value


# ------------------------------------------------------------ rich answers
# Four layouts for answers that are more than prose (agent-control spec §7):
# a document to copy, outcome cards, a bar list with a total, a flow of
# steps. All text, no markup: the page renders `document.body` as markdown
# through the chat's own renderer (no raw HTML), everything else as text.

#: The colours a status card may take, and nothing else.
TONES = ("ok", "warn", "info", "error")
_TONE_ALIASES = {
    "success": "ok",
    "good": "ok",
    "green": "ok",
    "positive": "ok",
    "warning": "warn",
    "yellow": "warn",
    "open": "warn",
    "pending": "warn",
    "danger": "error",
    "red": "error",
    "fail": "error",
    "failed": "error",
    "blue": "info",
    "neutral": "info",
}


def _tone(value: Any) -> Any:
    """A tone as models spell it ("success", "warning", "Green") as one of
    `TONES`; anything else is "info" -- a colour is never worth a refusal."""
    if value is None:
        return "info"
    text = str(value).strip().lower()
    text = _TONE_ALIASES.get(text, text)
    return text if text in TONES else "info"


class DocumentProps(BaseModel):
    """Props for "document": a titled text the person will copy or keep (a
    prompt, a mail draft, instructions). `body` is markdown."""

    model_config = _LENIENT
    title: str = Field(..., max_length=200)
    body: str = Field(..., min_length=1, max_length=20_000)

    @model_validator(mode="before")
    @classmethod
    def _plain_shapes(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = _without_null_title(data)
        for alias in ("content", "text", "markdown"):
            if "body" not in out and alias in out:
                out["body"] = out.pop(alias)
        return out


class StatusCardItem(BaseModel):
    model_config = _LENIENT
    title: str = Field(..., max_length=200)
    subtitle: str | None = Field(default=None, max_length=300)

    @field_validator("title", "subtitle", mode="before")
    @classmethod
    def _scalar(cls, value: Any) -> Any:
        return _heading_text(value)


class StatusCard(BaseModel):
    model_config = _LENIENT
    tone: str = "info"
    #: The pill: "Akzeptiert", "Offen", "Fehler".
    label: str | None = Field(default=None, max_length=60)
    title: str = Field(..., max_length=200)
    subtitle: str | None = Field(default=None, max_length=300)
    #: More lines under the title, each with its own subtitle.
    items: list[StatusCardItem] = Field(default_factory=list, max_length=6)

    @field_validator("tone", mode="before")
    @classmethod
    def _known_tone(cls, value: Any) -> Any:
        return _tone(value)

    @field_validator("label", "title", "subtitle", mode="before")
    @classmethod
    def _scalar(cls, value: Any) -> Any:
        return _heading_text(value)


class StatusCardsProps(BaseModel):
    """Props for "status_cards": two to four outcomes side by side, each
    coloured by its tone (ok, warn, info, error)."""

    model_config = _LENIENT
    title: str = Field(default="", max_length=200)
    cards: list[StatusCard] = Field(..., min_length=1, max_length=4)

    @model_validator(mode="before")
    @classmethod
    def _plain_shapes(cls, data: Any) -> Any:
        return _without_null_title(data) if isinstance(data, dict) else data


class ProgressRow(BaseModel):
    model_config = _LENIENT
    label: str = Field(..., max_length=200)
    value: float = Field(..., ge=0)
    #: What is shown beside the bar instead of the number ("~800 Tokens").
    display: str | None = Field(default=None, max_length=60)

    @field_validator("label", "display", mode="before")
    @classmethod
    def _scalar(cls, value: Any) -> Any:
        return _heading_text(value)


class ProgressBarsProps(BaseModel):
    """Props for "progress_bars": labelled bars against one scale (`max`, or
    the largest value), with an optional total line (`total_label`)."""

    model_config = _LENIENT
    title: str = Field(default="", max_length=200)
    rows: list[ProgressRow] = Field(..., min_length=1, max_length=30)
    unit: str | None = Field(default=None, max_length=30)
    max: float | None = Field(default=None, gt=0)
    total_label: str | None = Field(default=None, max_length=200)
    caption: str | None = Field(default=None, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def _plain_shapes(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = _without_null_title(data)
        rows = out.get("rows")
        if isinstance(rows, dict):
            # {"Triage": 470} says the same as [{"label": "Triage", "value": 470}].
            out["rows"] = [{"label": k, "value": v} for k, v in rows.items()]
        return out


class FlowStep(BaseModel):
    model_config = _LENIENT
    title: str = Field(..., max_length=200)
    detail: str | None = Field(default=None, max_length=300)

    @model_validator(mode="before")
    @classmethod
    def _text_step(cls, data: Any) -> Any:
        if isinstance(data, str | int | float) and not isinstance(data, bool):
            return {"title": _heading_text(data)}
        if isinstance(data, dict):
            out = dict(data)
            if "detail" not in out and "subtitle" in out:
                out["detail"] = out.pop("subtitle")
            return out
        return data


class FlowBranch(BaseModel):
    model_config = _LENIENT
    tone: str = "info"
    label: str | None = Field(default=None, max_length=60)
    title: str = Field(..., max_length=200)
    detail: str | None = Field(default=None, max_length=300)

    @field_validator("tone", mode="before")
    @classmethod
    def _known_tone(cls, value: Any) -> Any:
        return _tone(value)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        if isinstance(data, dict) and "detail" not in data and "subtitle" in data:
            out = dict(data)
            out["detail"] = out.pop("subtitle")
            return out
        return data


class StepsFlowProps(BaseModel):
    """Props for "steps_flow": steps in order, joined by arrows, ending
    optionally in two to four branches (outcomes) side by side."""

    model_config = _LENIENT
    title: str = Field(default="", max_length=200)
    steps: list[FlowStep] = Field(..., min_length=1, max_length=12)
    branches: list[FlowBranch] = Field(default_factory=list, max_length=4)

    @model_validator(mode="before")
    @classmethod
    def _plain_shapes(cls, data: Any) -> Any:
        return _without_null_title(data) if isinstance(data, dict) else data


#: The whole catalogue. A component_key not in here does not exist -- the
#: first of the two checks render_component makes (exists / valid props).
#: Every entry here is available to every agent; nothing is staged here that
#: isn't meant to be used yet.
COMPONENT_CATALOG: dict[str, type[BaseModel]] = {
    "record_card": RecordCardProps,
    "data_table": DataTableProps,
    "bar_chart": ChartProps,
    "line_chart": ChartProps,
    "document": DocumentProps,
    "status_cards": StatusCardsProps,
    "progress_bars": ProgressBarsProps,
    "steps_flow": StepsFlowProps,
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
    "document": "title, body (markdown)",
    "status_cards": (
        "[title], cards [{tone ok|warn|info|error, [label], title, [subtitle], "
        "[items [{title, [subtitle]}]]}]"
    ),
    "progress_bars": (
        "[title], rows [{label, value, [display]}], [unit, max, total_label, caption]"
    ),
    "steps_flow": (
        "[title], steps [{title, [detail]}], [branches [{tone, [label], title, [detail]}]]"
    ),
}
_MAX_REPORTED_ERRORS = 3
#: Bounds on what goes back to the model. A key name is text the model chose
#: itself: it is cut, and only a few are listed.
_MAX_NAME_CHARS = 40
_MAX_NAMES = 5
_MAX_LINE_CHARS = 300
#: The item model of each list field, for naming dropped nested keys.
_NESTED: dict[type[BaseModel], dict[str, type[BaseModel]]] = {
    RecordCardProps: {"fields": RecordCardField},
    DataTableProps: {"columns": DataTableColumn},
    ChartProps: {"series": ChartSeries},
    StatusCardsProps: {"cards": StatusCard},
    ProgressBarsProps: {"rows": ProgressRow},
    StepsFlowProps: {"steps": FlowStep, "branches": FlowBranch},
}


#: Other names a layout (or a list item) takes for a field, so a near-miss
#: is not reported as left out.
_ALIASES: dict[type[BaseModel], dict[str, str]] = {
    RecordCardProps: _RECORD_CARD_ALIASES,
    DocumentProps: {"content": "body", "text": "body", "markdown": "body"},
    FlowStep: {"subtitle": "detail"},
    FlowBranch: {"subtitle": "detail"},
}


class ComponentPropsError(ValueError):
    """Props that cannot be rendered. Its text is one line for the model, at
    most `_MAX_LINE_CHARS` long: what was wrong and the shape to send --
    never what was sent."""


def _short(name: object) -> str:
    text = " ".join(str(name).split())
    return text if len(text) <= _MAX_NAME_CHARS else text[: _MAX_NAME_CHARS - 1] + "…"


def left_out_note(ignored: list[str]) -> str:
    """The sentence the tool result ends with when keys were dropped, or ""."""
    if not ignored:
        return ""
    names = ", ".join(_short(name) for name in ignored[:_MAX_NAMES])
    more = len(ignored) - _MAX_NAMES
    tail = f" and {more} more" if more > 0 else ""
    return f" Left out (no such field): {names}{tail}."


def validate_props(component_key: str, raw: Any) -> tuple[BaseModel, list[str]]:
    """`raw` as the layout's props, plus the keys that were dropped because
    the layout has no such field -- top-level ones by name, those of list
    items as `fields[].name`. Raises `ComponentPropsError`."""
    model = COMPONENT_CATALOG.get(component_key)
    if model is None:
        raise ComponentPropsError(f"no such component '{_short(component_key)}'")
    if not isinstance(raw, dict):
        raise ComponentPropsError("render_component requires a `props` object")
    try:
        props = model.model_validate(raw)
    except ValidationError as exc:
        # `loc: msg` only: pydantic's full text repeats the input and ends in
        # a documentation link, several lines per error. A `loc` can hold a
        # key the model chose, so each part is cut.
        expected = f". Expected: {PROPS_SHAPE[component_key]}"
        head = f"invalid props for '{component_key}': "
        problems = "; ".join(
            f"{'.'.join(_short(part) for part in err['loc']) or 'props'}: {err['msg']}"
            for err in exc.errors(include_url=False, include_input=False)[:_MAX_REPORTED_ERRORS]
        )
        room = _MAX_LINE_CHARS - len(head) - len(expected)
        if len(problems) > room:
            problems = problems[: max(0, room - 1)] + "…"
        raise ComponentPropsError(f"{head}{problems}{expected}") from None
    aliases = _ALIASES.get(model, {})
    known = set(model.model_fields)
    ignored: set[str] = set()
    for key, value in raw.items():
        # An alias counts as its field unless the field itself was sent too.
        real = aliases.get(key, key) if aliases.get(key) not in raw else key
        if real not in known:
            ignored.add(str(key))
            continue
        item_model = _NESTED.get(model, {}).get(real)
        if item_model is not None and isinstance(value, list):
            item_known = set(item_model.model_fields) | set(_ALIASES.get(item_model, {}))
            for item in value:
                if isinstance(item, dict):
                    ignored.update(f"{real}[].{k}" for k in item if k not in item_known)
    return props, sorted(ignored)
