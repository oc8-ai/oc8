"""iCalendar (RFC 5545) and vCard (RFC 6350) content lines, read and written
safely. Both formats share one grammar (RFC 5545 §3.1, RFC 6350 §3.3):

    name *(";" param-name ["=" param-value *("," param-value)]) ":" value

folded at 75 octets, with `BEGIN:`/`END:` lines nesting components. The
calendar and contacts tools need no more: the server expands recurrences,
so there is no RRULE engine, and nothing here interprets a property it
does not need, which keeps the bridge on the standard library.

Rules that hold everywhere:

* **Edit in place.** `parse` gives a tree of `Component`s and `Prop`s. A
  property that is not changed is written back exactly as it was read,
  folding aside: unknown and vendor properties (`X-…`), alarms and time
  zone definitions survive an update untouched. A changed property is
  written anew from its name, parameters and value.
* **Text cannot add lines.** `text_prop` turns line breaks into the escaped
  `\\n`, drops every other control character and escapes `\\ ; ,`;
  `address_prop` checks the address and refuses a name with a quote or a
  control character. `serialize` refuses anything that would still break
  a line or a parameter, whoever built the property, so no property and no
  component can be smuggled in.
* **Bounded.** One calendar object or vCard is at most `MAX_BYTES` (1 MB);
  components nest at most `MAX_DEPTH` (8) deep and hold at most
  `MAX_LINES` (5,000) properties and components each. Nesting is walked
  with an explicit stack, never by recursion.
* **Clean failures.** Anything malformed is a `MailError` with wording of
  our own, naming at most a line number and never the content.

Parameter values are kept as written, without RFC 6868 `^` decoding.
Property and parameter names are upper-cased; vCard group prefixes stay in
the name (`ITEM1.EMAIL`), and `Prop.key` is the name without them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from .mailbox import _ADDRESS, MailError, time_zone

MAX_BYTES = 1024 * 1024
MAX_DEPTH = 8
MAX_LINES = 5_000
_FOLD = 75

_NAME = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)?")
_COMPONENT = re.compile(r"[A-Za-z0-9-]+")
_PARAM_NAME = re.compile(r"[A-Za-z0-9-]+")
_PARAM_TEXT = re.compile(r'[^";:,]*')
_BARE = re.compile(r"[A-Za-z0-9._-]+")
# Never in a line, read or written: every control character but HTAB.
_LINE_BAD = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
# Never in a parameter value we build: controls (C0, DEL, C1), the Unicode
# line and paragraph separators, and the quote that would end the value.
_WRITE_BAD = re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029"]')
# Never in a value or parameter value we write anew: the above, C1 controls
# and the Unicode line and paragraph separators. A line read from a server
# and left unchanged is written back as it was.
_RENDER_BAD = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]")
_UNFOLD = re.compile(rb"\r?\n[ \t]")
_NEWLINE = re.compile(r"\r\n|[\r\n\u2028\u2029]")
_TEXT_STRIP = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
_VALUE_STRIP = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_ESCAPE = re.compile(r"\\(.)", re.DOTALL)
_DATE = re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})")
_DATE_TIME = re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})(Z?)")

_Snapshot = tuple[str, tuple[tuple[str, tuple[str, ...]], ...], str]


@dataclass
class Prop:
    """One content line. `value` is raw, still escaped; `params` maps the
    upper-cased parameter name to its values, unquoted (a vCard 2.1 bare
    parameter such as `TEL;WORK:` has no values)."""

    name: str
    params: dict[str, list[str]]
    value: str
    _raw: str | None = field(default=None, init=False, repr=False, compare=False)
    _origin: _Snapshot | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def key(self) -> str:
        """The name without a vCard group prefix, upper-cased."""
        return self.name.rpartition(".")[2].upper()

    def _snapshot(self) -> _Snapshot:
        params = tuple((k, tuple(v)) for k, v in self.params.items())
        return (self.name, params, self.value)


@dataclass
class Component:
    name: str
    props: list[Prop]
    children: list[Component]

    def find(self, name: str) -> list[Prop]:
        """This component's own properties called `name`, case and vCard
        group ignored (`find("EMAIL")` finds `item1.EMAIL`)."""
        wanted = name.upper()
        return [p for p in self.props if wanted in (p.key, p.name.upper())]

    def first(self, name: str) -> Prop | None:
        found = self.find(name)
        return found[0] if found else None


def _invalid(number: int) -> MailError:
    return MailError(f"The calendar or contact data is not valid (line {number}).")


def _size(limit: int) -> str:
    mb = 1024 * 1024
    return f"{limit // mb} MB" if limit % mb == 0 else f"{limit} bytes"


def _lines(data: bytes) -> list[tuple[int, str]]:
    """Unfolded logical lines, numbered from 1. CRLF or bare LF ends a
    line; a leading space or tab continues the line before. Folds are
    removed from the bytes in one pass before decoding, which takes linear
    time however often a line is folded and also joins a fold that splits
    a UTF-8 sequence."""
    try:
        text = _UNFOLD.sub(b"", data).decode("utf-8")
    except UnicodeDecodeError:
        raise MailError("The calendar or contact data is not valid UTF-8.") from None
    lines: list[tuple[int, str]] = []
    for line in text.removeprefix("\ufeff").split("\n"):
        line = line.removesuffix("\r")
        if line[:1] in (" ", "\t"):
            raise _invalid(len(lines) + 1)  # a continuation with nothing before it
        if line:
            lines.append((len(lines) + 1, line))
    return lines


def _parse_line(line: str, number: int) -> Prop:
    if _LINE_BAD.search(line):
        raise _invalid(number)
    match = _NAME.match(line)
    if not match:
        raise _invalid(number)
    name, i, end = match.group().upper(), match.end(), len(line)
    params: dict[str, list[str]] = {}
    while i < end and line[i] == ";":
        match = _PARAM_NAME.match(line, i + 1)
        if not match:
            raise _invalid(number)
        values = params.setdefault(match.group().upper(), [])
        i = match.end()
        if i < end and line[i] == "=":
            while True:
                i += 1
                if i < end and line[i] == '"':
                    close = line.find('"', i + 1)
                    if close < 0:
                        raise _invalid(number)
                    values.append(line[i + 1 : close])
                    i = close + 1
                else:
                    match = _PARAM_TEXT.match(line, i)
                    if match is None:  # cannot happen: `*` matches the empty string
                        raise _invalid(number)
                    values.append(match.group())
                    i = match.end()
                if i >= end or line[i] != ",":
                    break
    if i >= end or line[i] != ":":
        raise _invalid(number)
    prop = Prop(name, params, line[i + 1 :])
    prop._raw, prop._origin = line, prop._snapshot()
    return prop


def _add(parent: Component) -> None:
    if len(parent.props) + len(parent.children) >= MAX_LINES:
        raise MailError(
            f"The calendar or contact data has more than {MAX_LINES:,} lines in one part."
        )


def parse(data: bytes, *, max_bytes: int) -> Component:
    """The one top-level component in `data` (a VCALENDAR or a VCARD)."""
    if len(data) > max_bytes:
        raise MailError(f"The calendar or contact data is larger than {_size(max_bytes)}.")
    if b"\x00" in data:
        raise MailError("The calendar or contact data is not valid (it contains a NUL byte).")
    root: Component | None = None
    stack: list[Component] = []
    for number, line in _lines(data):
        prop = _parse_line(line, number)
        if prop.name in ("BEGIN", "END"):
            if prop.params or not _COMPONENT.fullmatch(prop.value):
                raise _invalid(number)
            name = prop.value.upper()
            if prop.name == "END":
                if not stack or stack[-1].name != name:
                    raise _invalid(number)
                stack.pop()
                continue
            if root is not None and not stack:
                raise _invalid(number)  # a second top-level component
            if len(stack) >= MAX_DEPTH:
                raise MailError(
                    f"The calendar or contact data nests deeper than {MAX_DEPTH} levels."
                )
            component = Component(name, [], [])
            if stack:
                _add(stack[-1])
                stack[-1].children.append(component)
            else:
                root = component
            stack.append(component)
        elif stack:
            _add(stack[-1])
            stack[-1].props.append(prop)
        else:
            raise _invalid(number)  # a property outside any component
    if root is None or stack:
        raise MailError("The calendar or contact data is not valid (it is incomplete).")
    return root


def _unwritable(what: str) -> MailError:
    return MailError(f"This calendar or contact data cannot be written: {what}.")


def _render(prop: Prop) -> str:
    if prop._raw is not None and prop._origin == prop._snapshot():
        return prop._raw
    if not _NAME.fullmatch(prop.name):
        raise _unwritable("a property name is not valid")
    parts = [prop.name]
    for name, values in prop.params.items():
        if not _PARAM_NAME.fullmatch(name):
            raise _unwritable("a parameter name is not valid")
        if not values:
            parts.append(f";{name}")
            continue
        written = []
        for value in values:
            if '"' in value or _RENDER_BAD.search(value):
                raise _unwritable("a parameter value has a quote or a control character")
            bare = name != "CN" and _BARE.fullmatch(value)
            written.append(value if bare else f'"{value}"')
        parts.append(f";{name}={','.join(written)}")
    if _RENDER_BAD.search(prop.value):
        raise _unwritable("a value has a control character")
    return "".join(parts) + ":" + prop.value


def _fold(line: str) -> bytes:
    """`line` folded at 75 octets, never inside a UTF-8 sequence."""
    data = line.encode("utf-8")
    chunks: list[bytes] = []
    start, limit = 0, _FOLD
    while len(data) - start > limit:
        end = start + limit
        while data[end] & 0xC0 == 0x80:  # a continuation byte: step back
            end -= 1
        chunks.append(data[start:end])
        start, limit = end, _FOLD - 1  # the leading space counts
    chunks.append(data[start:])
    return b"\r\n ".join(chunks)


def serialize(root: Component) -> bytes:
    """`root` as CRLF lines folded at 75 octets."""
    lines: list[str] = []
    stack: list[tuple[Component, bool]] = [(root, False)]
    while stack:
        component, done = stack.pop()
        if done:
            lines.append(f"END:{component.name}")
            continue
        if not _COMPONENT.fullmatch(component.name):
            raise _unwritable("a component name is not valid")
        lines.append(f"BEGIN:{component.name}")
        lines.extend(_render(p) for p in component.props)
        stack.append((component, True))
        stack.extend((child, False) for child in reversed(component.children))
    return b"".join(_fold(line) + b"\r\n" for line in lines)


def _unescape(raw: str) -> str:
    text = _ESCAPE.sub(lambda m: "\n" if m.group(1) in "nN" else m.group(1), raw)
    return _VALUE_STRIP.sub("", text)


def text_value(prop: Prop) -> str:
    """A TEXT value unescaped: `\\n` is a line break, `\\; \\, \\\\` the
    character itself. Control characters other than line break and tab are
    dropped."""
    return _unescape(prop.value)


def text_parts(prop: Prop, separator: str = ";") -> list[str]:
    """A structured value (vCard N, ADR, ORG) split at unescaped
    `separator`s, each part unescaped."""
    parts, current, escaped = [], [], False
    for char in prop.value:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            current.append(char)
            escaped = True
        elif char == separator:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return [_unescape(part) for part in parts]


def _name(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise MailError("This is not a valid calendar or contact property name.")
    return name.upper()


def _params(params: dict[str, str]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for key, value in params.items():
        name = key.replace("_", "-").upper()
        if not _PARAM_NAME.fullmatch(name):
            raise MailError("This is not a valid calendar or contact parameter name.")
        if _WRITE_BAD.search(value):
            raise MailError(
                "A calendar or contact parameter must not contain quotes or control characters."
            )
        result[name] = [value]
    return result


def text_prop(name: str, value: str, **params: str) -> Prop:
    """A TEXT property from text the agent wrote. Line breaks (CR, LF,
    U+2028, U+2029) become the escaped `\\n`; other control characters are
    dropped; `\\ ; ,` are escaped. Parameter names are given with `_` for
    `-` (`X_FOO="1"`)."""
    text = _TEXT_STRIP.sub("", _NEWLINE.sub("\n", value))
    escaped = (
        text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    )
    return Prop(_name(name), _params(params), escaped)


def address_prop(name: str, email: str, cn: str = "", **params: str) -> Prop:
    """An ORGANIZER or ATTENDEE: `mailto:<email>`, with the display name as
    a quoted CN. The address must be a plain mail address; a name with a
    quote or a control character is refused."""
    if _WRITE_BAD.search(email) or not _ADDRESS.fullmatch(email):
        raise MailError("A calendar address is not a valid email address.")
    result: dict[str, list[str]] = {}
    if cn:
        if _WRITE_BAD.search(cn):
            raise MailError(
                "A name in an invitation must not contain quotes or control characters."
            )
        result["CN"] = [cn]
    result.update(_params(params))
    return Prop(_name(name), result, f"mailto:{email}")


def _zone(name: str) -> ZoneInfo | None:
    if not name.strip():
        return None
    try:
        return ZoneInfo(time_zone(name))
    except MailError:
        return None


def to_datetime(
    prop: Prop, default_zone: ZoneInfo, notes: list[str] | None = None
) -> tuple[datetime | date, bool]:
    """A DATE or DATE-TIME value as `(value, all_day)`. A date is all-day; a
    UTC time (`…Z`) is in UTC; a time with a TZID is in that IANA zone;
    a floating time is in `default_zone`. A TZID that is not an IANA name
    (Windows names such as "W. Europe Standard Time") is read in
    `default_zone` too, and a note saying so is added to `notes`. A local
    time that a DST switch skips or repeats is read as RFC 5545 §3.3.5
    says: with the offset before the switch."""
    bad = MailError("An event has a date or time that cannot be read.")
    kind = [v.upper() for v in prop.params.get("VALUE", [])]
    match = _DATE.fullmatch(prop.value)
    if match:
        if kind not in ([], ["DATE"]):
            raise bad
        try:
            y, mo, d = (int(g) for g in match.groups())
            return date(y, mo, d), True
        except ValueError:
            raise bad from None
    match = _DATE_TIME.fullmatch(prop.value)
    if not match or kind not in ([], ["DATE-TIME"]):
        raise bad
    try:
        y, mo, d, h, mi, s = (int(g) for g in match.groups()[:6])
        naive = datetime(y, mo, d, h, mi, s)
    except ValueError:
        raise bad from None
    if match.group(7):
        return naive.replace(tzinfo=UTC), False
    zone = default_zone
    tzids = prop.params.get("TZID")
    if tzids:
        known = _zone(tzids[0])
        if known is not None:
            zone = known
        elif notes is not None:
            note = (
                "Some times use a time zone that is not an IANA name; "
                f"they were read in {default_zone.key or str(default_zone)}."
            )
            if note not in notes:
                notes.append(note)
    return naive.replace(tzinfo=zone), False


def utc_stamp(value: datetime) -> str:
    """`value`, which must carry a time zone, as `YYYYMMDDTHHMMSSZ`."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise MailError("A time without a time zone cannot be written as UTC.")
    v = value.astimezone(UTC)
    return f"{v.year:04d}{v.month:02d}{v.day:02d}T{v.hour:02d}{v.minute:02d}{v.second:02d}Z"
