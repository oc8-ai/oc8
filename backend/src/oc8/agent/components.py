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

import json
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


#: How a table column's cells are shown. `badge` draws the cell as a pill.
COLUMN_FORMATS = ("text", "number", "currency", "percent", "date", "badge")


def _one_of(value: Any, allowed: tuple[str, ...], default: str) -> str:
    """`value` lower-cased if it is one of `allowed`, else `default` -- a
    display hint is never worth a refusal."""
    text = str(value).strip().lower() if value is not None else ""
    return text if text in allowed else default


class DataTableColumn(BaseModel):
    model_config = _LENIENT
    key: str = Field(..., max_length=100)
    label: str = Field(..., max_length=200)
    align: str = "left"
    format: str = "text"

    @field_validator("align", mode="before")
    @classmethod
    def _known_align(cls, value: Any) -> str:
        return _one_of(value, ("left", "right", "center"), "left")

    @field_validator("format", mode="before")
    @classmethod
    def _known_format(cls, value: Any) -> str:
        return _one_of(value, COLUMN_FORMATS, "text")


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
    #: Headers sort the rows on click.
    sortable: bool = True
    #: One tone per row (ok, warn, info, error, or none), in row order.
    row_tones: list[str | None] = Field(default_factory=list, max_length=500)

    @field_validator("row_tones", mode="before")
    @classmethod
    def _known_row_tones(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        return [None if v in (None, "", "none") else _tone(v) for v in value]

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


class BarChartProps(ChartProps):
    """ "bar_chart": ChartProps, and `stacked` puts the series in one bar
    per label instead of side by side."""

    stacked: bool = False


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


# ------------------------------------------------------------ display toolkit
# A general toolkit shared by the chat and an agent's Live tab (agent-control
# spec §7, follow-up): every field is text, a number, a bool or a choice from a
# fixed list; markdown fields go through the page's chat renderer, which shows
# no raw HTML. Lists and texts are bounded so no call can produce a giant card.

_MD = 8_000  # a markdown field
_SHORT = 200
_LINE = 500


def _with_aliases(data: Any, aliases: dict[str, str]) -> Any:
    """`data` with each alias renamed to its field, unless the field was sent."""
    if not isinstance(data, dict):
        return data
    out = _without_null_title(data) if "title" in data else dict(data)
    for alias, real in aliases.items():
        if alias in out and real not in out:
            out[real] = out.pop(alias)
    return out


class _Text(BaseModel):
    """Base for toolkit items: numbers given where text goes become text."""

    model_config = _LENIENT

    @model_validator(mode="before")
    @classmethod
    def _scalars_as_text(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for name, info in cls.model_fields.items():
            if name in out and info.annotation in (str, str | None):
                out[name] = _heading_text(out[name])
        return out


class CalloutProps(_Text):
    """A highlighted note: info, success, warning or error."""

    tone: str = "info"
    title: str | None = Field(default=None, max_length=_SHORT)
    body: str = Field(..., min_length=1, max_length=_MD)

    @field_validator("tone", mode="before")
    @classmethod
    def _known(cls, value: Any) -> str:
        tone = str(_tone(value))
        return {"ok": "success", "warn": "warning"}.get(tone, tone)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"text": "body", "content": "body", "message": "body"})


class KeyValueItem(_Text):
    label: str = Field(..., max_length=_SHORT)
    value: str = Field(..., max_length=_LINE)


class KeyValueGroup(_Text):
    title: str | None = Field(default=None, max_length=_SHORT)
    items: list[KeyValueItem] = Field(..., min_length=1, max_length=30)

    @field_validator("items", mode="before")
    @classmethod
    def _mapping(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return [{"label": k, "value": v} for k, v in value.items()]
        return value


class KeyValueProps(_Text):
    """Label/value pairs, optionally in titled groups."""

    title: str = Field(default="", max_length=_SHORT)
    items: list[KeyValueItem] = Field(default_factory=list, max_length=40)
    groups: list[KeyValueGroup] = Field(default_factory=list, max_length=8)

    @field_validator("items", mode="before")
    @classmethod
    def _mapping(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return [{"label": k, "value": v} for k, v in value.items()]
        return value

    @model_validator(mode="after")
    def _something(self) -> KeyValueProps:
        if not self.items and not self.groups:
            raise ValueError("give items or groups")
        return self


class StatTile(_Text):
    label: str = Field(..., max_length=_SHORT)
    value: str = Field(..., max_length=60)
    #: The change, as written ("+12 %", "-8"): its sign draws the arrow.
    delta: str | None = Field(default=None, max_length=40)
    #: Whether the change is good, bad or neutral -- the colour only, never
    #: the arrow's direction (fewer open tickets is down, and good).
    tone: str = "neutral"
    hint: str | None = Field(default=None, max_length=_SHORT)

    @model_validator(mode="before")
    @classmethod
    def _trend_as_tone(cls, data: Any) -> Any:
        """`trend: up|down` (what models also send) is read as the colour:
        up good, down bad."""
        if isinstance(data, dict) and "trend" in data and "tone" not in data:
            out = dict(data)
            trend = str(out.pop("trend")).strip().lower()
            out["tone"] = {"up": "good", "down": "bad"}.get(trend, "neutral")
            return out
        return data

    @field_validator("tone", mode="before")
    @classmethod
    def _known(cls, value: Any) -> str:
        mapped = {"ok": "good", "positive": "good", "warn": "bad", "negative": "bad"}.get(
            str(value).strip().lower(), value
        )
        return _one_of(mapped, ("good", "bad", "neutral"), "neutral")


class StatTilesProps(_Text):
    """KPI tiles: a big value each, an optional delta and hint."""

    title: str = Field(default="", max_length=_SHORT)
    tiles: list[StatTile] = Field(..., min_length=1, max_length=8)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"stats": "tiles", "items": "tiles"})


CHECK_STATES = ("done", "open", "blocked")


class ChecklistItem(_Text):
    text: str = Field(..., max_length=_LINE)
    state: str = "open"
    note: str | None = Field(default=None, max_length=_LINE)

    @model_validator(mode="before")
    @classmethod
    def _plain(cls, data: Any) -> Any:
        if isinstance(data, str | int | float) and not isinstance(data, bool):
            return {"text": _heading_text(data)}
        if isinstance(data, dict):
            out = _with_aliases(data, {"title": "text", "label": "text", "status": "state"})
            if isinstance(out.get("done"), bool) and "state" not in out:
                out["state"] = "done" if out.pop("done") else "open"
            return out
        return data

    @field_validator("state", mode="before")
    @classmethod
    def _known(cls, value: Any) -> str:
        mapped = {"completed": "done", "todo": "open", "pending": "open"}.get(
            str(value).strip().lower(), value
        )
        return _one_of(mapped, CHECK_STATES, "open")


class ChecklistProps(_Text):
    """Items that are done, open or blocked, each with an optional note."""

    title: str = Field(default="", max_length=_SHORT)
    items: list[ChecklistItem] = Field(..., min_length=1, max_length=50)


class TimelineEvent(_Text):
    date: str = Field(..., max_length=60)
    title: str = Field(..., max_length=_SHORT)
    detail: str | None = Field(default=None, max_length=_LINE)
    tone: str = "info"

    @field_validator("tone", mode="before")
    @classmethod
    def _known(cls, value: Any) -> str:
        return str(_tone(value))

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"when": "date", "time": "date", "subtitle": "detail"})


class TimelineProps(_Text):
    """Dated events in order, each tinted by a tone."""

    title: str = Field(default="", max_length=_SHORT)
    events: list[TimelineEvent] = Field(..., min_length=1, max_length=40)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"items": "events"})


class ComparisonOption(_Text):
    name: str = Field(..., max_length=_SHORT)
    summary: str | None = Field(default=None, max_length=_LINE)
    pros: list[str] = Field(default_factory=list, max_length=8)
    cons: list[str] = Field(default_factory=list, max_length=8)
    recommended: bool = False

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"title": "name", "label": "name"})

    @field_validator("pros", "cons", mode="before")
    @classmethod
    def _texts(cls, value: Any) -> Any:
        return [_heading_text(v) for v in value] if isinstance(value, list) else value

    @field_validator("pros", "cons")
    @classmethod
    def _bounded(cls, value: list[str]) -> list[str]:
        if any(len(v) > _LINE for v in value):
            raise ValueError(f"each point at most {_LINE} characters")
        return value


class ComparisonProps(_Text):
    """Two to four options side by side, with pros, cons and a pick."""

    title: str = Field(default="", max_length=_SHORT)
    options: list[ComparisonOption] = Field(..., min_length=2, max_length=4)


class CardLink(_Text):
    """A link to an oc8 object (kind + id), never a URL the model wrote."""

    kind: str = Field(..., max_length=40)
    id: str = Field(..., max_length=100, pattern=r"^[A-Za-z0-9-]+$")
    label: str | None = Field(default=None, max_length=_SHORT)


class GridCard(_Text):
    title: str = Field(..., max_length=_SHORT)
    subtitle: str | None = Field(default=None, max_length=_SHORT)
    badges: list[str] = Field(default_factory=list, max_length=6)
    body: str | None = Field(default=None, max_length=2_000)
    link: CardLink | None = None

    @field_validator("badges", mode="before")
    @classmethod
    def _texts(cls, value: Any) -> Any:
        return [_heading_text(v) for v in value] if isinstance(value, list) else value

    @field_validator("badges")
    @classmethod
    def _bounded(cls, value: list[str]) -> list[str]:
        return [v[:40] for v in value]


class CardsGridProps(_Text):
    """Generic cards in a grid: title, subtitle, badges, short markdown."""

    title: str = Field(default="", max_length=_SHORT)
    cards: list[GridCard] = Field(..., min_length=1, max_length=12)


#: Layouts that may not sit inside a tab or an accordion section: nesting
#: stops at two levels.
_CONTAINERS = frozenset({"tabs", "accordion"})


class NestedComponent(BaseModel):
    model_config = _LENIENT
    component_key: str = Field(..., max_length=40)
    props: dict[str, Any]

    @model_validator(mode="after")
    def _valid(self) -> NestedComponent:
        if self.component_key in _CONTAINERS:
            raise ValueError("a tab or section cannot hold tabs or an accordion")
        props, _ignored = validate_props(self.component_key, self.props)
        self.props = props.model_dump(mode="json")
        return self


class Section(_Text):
    title: str = Field(..., max_length=_SHORT)
    body: str | None = Field(default=None, max_length=_MD)
    component: NestedComponent | None = None

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"label": "title", "content": "body", "markdown": "body"})

    @model_validator(mode="after")
    def _something(self) -> Section:
        if not self.body and self.component is None:
            raise ValueError("a section needs a body or a component")
        return self


class SectionsProps(_Text):
    """Props of "tabs" and "accordion": titled sections, each markdown or one
    nested layout (not tabs or accordion again)."""

    title: str = Field(default="", max_length=_SHORT)
    sections: list[Section] = Field(..., min_length=1, max_length=8)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"tabs": "sections", "items": "sections"})


class CodeProps(_Text):
    """A code block with its language and an optional file name."""

    code: str = Field(..., min_length=1, max_length=20_000)
    language: str | None = Field(default=None, max_length=30, pattern=r"^[\w+#.-]*$")
    filename: str | None = Field(default=None, max_length=_SHORT)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"source": "code", "lang": "language", "content": "code"})


class DiffProps(_Text):
    """A change: `before` and `after`, or a unified diff in `patch`."""

    before: str | None = Field(default=None, max_length=10_000)
    after: str | None = Field(default=None, max_length=10_000)
    patch: str | None = Field(default=None, max_length=20_000)
    filename: str | None = Field(default=None, max_length=_SHORT)
    language: str | None = Field(default=None, max_length=30, pattern=r"^[\w+#.-]*$")

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"diff": "patch", "unified": "patch", "old": "before"})

    @model_validator(mode="after")
    def _something(self) -> DiffProps:
        if self.patch is None and (self.before is None or self.after is None):
            raise ValueError("give before and after, or patch")
        return self


class PieChartProps(_Text):
    """Shares of a whole; `donut` leaves the middle open for the total."""

    title: str = Field(default="", max_length=_SHORT)
    labels: list[str] = Field(..., min_length=1, max_length=12)
    values: list[float] = Field(..., min_length=1, max_length=12)
    donut: bool = False

    @field_validator("labels", mode="before")
    @classmethod
    def _texts(cls, value: Any) -> Any:
        return [_heading_text(v) for v in value] if isinstance(value, list) else value

    @model_validator(mode="after")
    def _matching(self) -> PieChartProps:
        if len(self.labels) != len(self.values):
            raise ValueError("one value per label")
        if any(v < 0 for v in self.values):
            raise ValueError("values cannot be negative")
        return self


class QuoteProps(_Text):
    """A quotation and who said or wrote it."""

    text: str = Field(..., min_length=1, max_length=4_000)
    source: str | None = Field(default=None, max_length=_SHORT)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"quote": "text", "author": "source", "body": "text"})


class DividerProps(_Text):
    """A rule between parts of an answer, with an optional label."""

    label: str | None = Field(default=None, max_length=80)


class ImageProps(_Text):
    """An image from the run's own files (`file_id`) or an https URL, which
    the page loads only when the person asks."""

    file_id: str | None = Field(
        default=None,
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
    )
    url: str | None = Field(default=None, max_length=2048, pattern=r"^https://")
    alt: str = Field(default="", max_length=_SHORT)
    caption: str | None = Field(default=None, max_length=_LINE)

    @model_validator(mode="after")
    def _one_source(self) -> ImageProps:
        if (self.file_id is None) == (self.url is None):
            raise ValueError("give exactly one of file_id or url")
        return self


TREE_TONES = ("neutral", "ok", "warn", "error", "info", "muted")
#: A tree's bounds: levels below the root, children per node, nodes in all.
TREE_DEPTH = 4
TREE_CHILDREN = 6
TREE_NODES = 40


class TreeNode(_Text):
    title: str = Field(..., max_length=_SHORT)
    subtitle: str | None = Field(default=None, max_length=_LINE)
    tone: str = "neutral"
    badge: str | None = Field(default=None, max_length=40)
    children: list[TreeNode] = Field(default_factory=list, max_length=TREE_CHILDREN)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        if isinstance(data, str | int | float) and not isinstance(data, bool):
            return {"title": _heading_text(data)}
        return _with_aliases(
            data, {"name": "title", "label": "title", "detail": "subtitle", "nodes": "children"}
        )

    @field_validator("tone", mode="before")
    @classmethod
    def _known(cls, value: Any) -> str:
        mapped = {"success": "ok", "warning": "warn", "danger": "error", "red": "error"}.get(
            str(value).strip().lower(), value
        )
        return _one_of(mapped, TREE_TONES, "neutral")


def _tree_size(node: TreeNode, depth: int = 0) -> tuple[int, int]:
    """(nodes, deepest level) under and including `node`."""
    count, deepest = 1, depth
    for child in node.children:
        c, d = _tree_size(child, depth + 1)
        count, deepest = count + c, max(deepest, d)
    return count, deepest


class TreeProps(_Text):
    """A hierarchy drawn top-down: an org chart, an ownership structure,
    a decision tree. Children sit side by side under drawn connectors; a
    phone shows it as an indented list. `footnote` nodes sit apart below."""

    title: str = Field(default="", max_length=_SHORT)
    root: TreeNode
    footnote: list[TreeNode] = Field(default_factory=list, max_length=4)
    caption: str | None = Field(default=None, max_length=_LINE)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        return _with_aliases(data, {"tree": "root", "notes": "footnote", "later": "footnote"})

    @model_validator(mode="after")
    def _bounded(self) -> TreeProps:
        count, deepest = _tree_size(self.root)
        if deepest > TREE_DEPTH:
            raise ValueError(f"at most {TREE_DEPTH} levels below the root")
        if count + len(self.footnote) > TREE_NODES:
            raise ValueError(f"at most {TREE_NODES} nodes")
        if any(n.children for n in self.footnote):
            raise ValueError("footnote nodes have no children")
        return self


#: The whole catalogue. A component_key not in here does not exist -- the
#: first of the two checks render_component makes (exists / valid props).
#: Every entry here is available to every agent; nothing is staged here that
#: isn't meant to be used yet.
COMPONENT_CATALOG: dict[str, type[BaseModel]] = {
    "record_card": RecordCardProps,
    "data_table": DataTableProps,
    "bar_chart": BarChartProps,
    "line_chart": ChartProps,
    "document": DocumentProps,
    "status_cards": StatusCardsProps,
    "progress_bars": ProgressBarsProps,
    "steps_flow": StepsFlowProps,
    "callout": CalloutProps,
    "key_value": KeyValueProps,
    "stat_tiles": StatTilesProps,
    "checklist": ChecklistProps,
    "timeline": TimelineProps,
    "comparison": ComparisonProps,
    "cards_grid": CardsGridProps,
    "tabs": SectionsProps,
    "accordion": SectionsProps,
    "code": CodeProps,
    "diff": DiffProps,
    "pie_chart": PieChartProps,
    "quote": QuoteProps,
    "divider": DividerProps,
    "image": ImageProps,
    "tree": TreeProps,
}

_CHART_SHAPE = "[title], labels [text], series [{name, values [number per label]}]"
_SECTIONS_SHAPE = "sections [{title, body (md) | component {component_key, props}}]"
#: Each layout's props in one line, optional ones in brackets. The model reads
#: it twice: in the tool's description, and in the error for props that do
#: not fit -- one text, so the two cannot drift apart.
PROPS_SHAPE: dict[str, str] = {
    "record_card": "title, [subtitle], fields [{label, value}], [link_label, link_url]",
    "data_table": (
        "[title], columns [text | {key, label, [align], [format "
        "text|number|currency|percent|date|badge]}], rows [{column: cell}], "
        "[row_tones, sortable, caption]"
    ),
    "bar_chart": _CHART_SHAPE + ", [stacked]",
    "line_chart": _CHART_SHAPE,
    "pie_chart": "[title], labels, values, [donut]",
    "document": "title, body (md)",
    "status_cards": (
        "[title], cards [{tone, [label], title, [subtitle], [items [{title, [subtitle]}]]}]"
    ),
    "progress_bars": (
        "[title], rows [{label, value, [display]}], [unit, max, total_label, caption]"
    ),
    "steps_flow": (
        "[title], steps [{title, [detail]}], [branches [{tone, [label], title, [detail]}]]"
    ),
    "callout": "[tone info|success|warning|error], [title], body (md)",
    "key_value": "[title], items [{label, value}] | groups [{[title], items}]",
    "stat_tiles": "[title], tiles [{label, value, [delta (signed), tone good|bad|neutral, hint]}]",
    "checklist": "[title], items [{text, [state done|open|blocked], [note]}]",
    "timeline": "[title], events [{date, title, [detail], [tone]}]",
    "comparison": "[title], options [{name, [summary], [pros], [cons], [recommended]}]",
    "cards_grid": (
        "[title], cards [{title, [subtitle], [badges], [body (md)], [link {kind, id, [label]}]}]"
    ),
    "tabs": "[title], " + _SECTIONS_SHAPE,
    "accordion": "[title], " + _SECTIONS_SHAPE,
    "code": "code, [language, filename]",
    "diff": "before + after | patch (unified), [filename, language]",
    "quote": "text, [source]",
    "divider": "[label]",
    "image": "file_id (a file of this run) | url (https), [alt, caption]",
    "tree": (
        "[title], root {title, [subtitle, tone neutral|ok|warn|error|info|muted, badge], "
        "[children [node]]}, [footnote [node], caption]"
    ),
}
#: When each layout fits, in a few words (the tool's description).
USE_FOR: dict[str, str] = {
    "record_card": "one record",
    "data_table": "rows of records",
    "bar_chart": "amounts per category",
    "line_chart": "a trend over time",
    "pie_chart": "shares of a whole",
    "document": "a text to copy (prompt, draft)",
    "status_cards": "2-4 outcomes",
    "progress_bars": "amounts on one scale",
    "steps_flow": "a process or plan",
    "callout": "a note that must not be missed",
    "key_value": "facts about one thing",
    "stat_tiles": "headline figures",
    "checklist": "what is done and open",
    "timeline": "what happened when",
    "comparison": "options to choose from",
    "cards_grid": "several similar items",
    "tabs": "alternatives to switch between",
    "accordion": "detail to fold away",
    "code": "code or config",
    "diff": "a change to text or code",
    "quote": "quoting a source",
    "divider": "parting a long answer",
    "image": "a picture",
    "tree": "a hierarchy or structure",
}
#: The most a layout's props may weigh, as JSON text.
MAX_PROPS_CHARS = 48_000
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
    BarChartProps: {"series": ChartSeries},
    StatusCardsProps: {"cards": StatusCard},
    ProgressBarsProps: {"rows": ProgressRow},
    StepsFlowProps: {"steps": FlowStep, "branches": FlowBranch},
    KeyValueProps: {"items": KeyValueItem, "groups": KeyValueGroup},
    StatTilesProps: {"tiles": StatTile},
    ChecklistProps: {"items": ChecklistItem},
    TimelineProps: {"events": TimelineEvent},
    ComparisonProps: {"options": ComparisonOption},
    CardsGridProps: {"cards": GridCard},
    SectionsProps: {"sections": Section},
    TreeProps: {"footnote": TreeNode},
}


#: Other names a layout (or a list item) takes for a field, so a near-miss
#: is not reported as left out.
_ALIASES: dict[type[BaseModel], dict[str, str]] = {
    RecordCardProps: _RECORD_CARD_ALIASES,
    DocumentProps: {"content": "body", "text": "body", "markdown": "body"},
    CalloutProps: {"text": "body", "content": "body", "message": "body"},
    StatTilesProps: {"stats": "tiles", "items": "tiles"},
    StatTile: {"trend": "tone"},
    ChecklistItem: {"title": "text", "label": "text", "status": "state", "done": "state"},
    TimelineProps: {"items": "events"},
    TimelineEvent: {"when": "date", "time": "date", "subtitle": "detail"},
    ComparisonOption: {"title": "name", "label": "name"},
    SectionsProps: {"tabs": "sections", "items": "sections"},
    Section: {"label": "title", "content": "body", "markdown": "body"},
    CodeProps: {"source": "code", "lang": "language", "content": "code"},
    DiffProps: {"diff": "patch", "unified": "patch", "old": "before"},
    QuoteProps: {"quote": "text", "author": "source", "body": "text"},
    TreeProps: {"tree": "root", "notes": "footnote", "later": "footnote"},
    TreeNode: {"name": "title", "label": "title", "detail": "subtitle", "nodes": "children"},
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
    if len(json.dumps(raw, default=str)) > MAX_PROPS_CHARS:
        raise ComponentPropsError(
            f"props for '{component_key}' are too large (at most {MAX_PROPS_CHARS} "
            "characters): shorten the text or split it into several components"
        )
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
