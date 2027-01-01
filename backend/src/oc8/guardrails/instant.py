"""Free text to a rule, at once and without a model ("Verstanden als …").

`parse_instant` reads the few shapes people type most -- amounts and
ranges, recipient domains, a daily or hourly cap, a plain state -- in
German or English, and returns a `RuleDraft`, never accepted: the person
accepts it. Anything else (and anything ambiguous) returns None and goes to
the interpreter (`copilot.guardrail_interpret.interpret_rule_text`). The
browser runs a port of this parser on the same test vectors
(`tests/guardrails/fixtures/instant_parse_cases.json`).

Grammar (case-insensitive; an amount is `5000`, `5.000`, `5,000` or
`5.000,50`, with `€`, `EUR` or `Euro` before or after -- a number without a
currency is not an amount; one separator before exactly three digits,
"1.500" or "1,500", groups thousands only in the text's own language, a dot
in German and a comma in English, and is None otherwise or when the
language is unclear):

- "bis / bis zu / up to X €" -> amount `lte X` -> auto, state approval;
  "unter / below / under X €" the same with `lt`;
- "über / above / over X €" -> `gt X` -> approval (`never` when the text
  says nie), state None; "ab / from X €" the same with `gte`;
- "zwischen X und Y € / between X and Y" -> `between [X, Y]` -> auto, state
  approval;
- "nur (an) @dom / nur an dom.tld / only to dom / nur an a@dom" ->
  recipient `ends_with "@dom"` (`eq` for a whole address) -> auto, state
  approval; "nur interne Empfänger / only internal recipients" the same
  once per internal domain, public mail providers left out (none left:
  None);
- "nie an @dom / never to a@dom" -> recipient -> never, state
  None. A whole address only catches its `+tag` subaddresses, so the draft
  carries the hint `exact_address_deny` (a domain or an allow-list is the
  robust form);
- "höchstens N pro Tag / Stunde", "at most / max N per day / hour" ->
  `limit {max N, per}` on a connection, state None;
- the state words alone: "nie / niemals / never" -> never, "nur mit
  Freigabe / always ask / only with approval" -> approval, "selbstständig /
  on its own" -> auto. A negated "on its own" ("nicht selbstständig", "nie
  ohne Freigabe") means approval.

Restrictions are never inverted, and never loosened. On every path (no
shape, limit, allow, lower, deny), once the shape, its state and an
optional otherwise-marker with its state are taken out, every other word
must be on an allowlist (`_FILLER_TOKENS`; the id and one-word label of the
scope's own connection; and an action's own label and the object nouns it
names, "Rechnungen" for "Rechnung senden", only when the scope is exactly
that action): a word the parser does not know could restrict ("verboten",
"Rücksprache", "must be approved") or narrow ("nur Rechnungen", "nur
nachts"), and a label, a noun or another connection's name on a wider or
different scope names actions the rule does not narrow to, so the text
goes to the interpreter. Each side names one state at most (exactly one
without a shape, or before a deny shape). Without a scope hint the parser
never drafts "on its own" (neither the state nor a condition's `then`).
After an otherwise-marker ("darüber", "sonst", "ansonsten", "otherwise",
"above that", "else", only after the shape) exactly one state may follow
-- a phrase or a state word, nothing dangling ("darüber nur mit"); it
says what holds the rest
("bis 5000 € selbst, darüber nie"; a bare "nicht" there means never). A
negation before a deny shape whose other words are filler means never
("keine Mails an @x.de"); a bare negation anywhere else is None. An
amount above `MAX_AMOUNT` is None.

Fields. The amount is the scope's only capa number field (`value_eur`
first, else exactly one capa number attribute). The recipient is the text
arg field `to`, `recipient`, `recipients`, `email`, `cc` or `bcc`; an
allow-list needs exactly one of them (it could not hold the others), a
deny-list names each. Address rules use only the forms the evaluator reads
safely: `ends_with "@domain"` or `eq` with a whole address, lowercase ASCII.

Scope: `scope_hint`, else the one connection the text names by label or
name, else every action. A hint on an own action is read for its tool and
the draft put on the own action (`onto_own_action`, fail-closed). A limit
needs a connection: the hint's (its tool, or the tools of its kind, become
the limit's tools) or the named one.

Every draft passes `status.check_rule` as `checkable` -- a draft on an
own action may also be `pending` only until its tool listing is known
(`onto_own_action`); anything else is None. One shape per text: two, an
exception ("außer", "except"), a sum over time ("pro Monat",
"insgesamt") or a second amount or address left over is None. So is any
digit outside ASCII (Arabic-Indic, say), and a count above `MAX_LIMIT`,
and any dotless or dotted I (U+0131, U+0130).
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal

from oc8.guardrails.addresses import (
    ascii_lower,
    has_at_lookalike,
    is_free_mail,
    normalised_address,
)
from oc8.guardrails.catalog import ConnectionActions, FieldOption, scope_actions, scope_fields
from oc8.guardrails.evaluate import condition_loosens, kinds_of
from oc8.guardrails.facts import VALUE_EUR
from oc8.guardrails.model import (
    STATE_RANK,
    ActionKind,
    GuardrailRule,
    Op,
    OwnAction,
    RuleCondition,
    RuleLimit,
    RuleScope,
    RuleStatus,
    State,
)
from oc8.guardrails.recipients import RECIPIENT_PATHS

#: The hint on a deny of a whole address (decision 7).
EXACT_ADDRESS_DENY = "exact_address_deny"

#: The largest amount a rule names; above it is no amount but a typo.
MAX_AMOUNT: Final = 1e12

#: The largest count a usage limit names, per day or hour; above it is a typo.
MAX_LIMIT: Final = 1_000_000

#: The longest text the parser reads; longer text goes to the interpreter.
_MAX_TEXT = 500


@dataclass(frozen=True)
class RuleDraft:
    """A rule read from free text, never accepted, with what it was
    understood as; `hints` are codes the browser words."""

    rule: GuardrailRule
    understood_as_de: str
    understood_as_en: str
    via: Literal["instant", "model"]
    hints: tuple[str, ...] = field(default=())


# -- the words ----------------------------------------------------------------------

_I = re.IGNORECASE

_NUM = r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_CUR = r"(?:€|\beuros?\b|\beur\b)"
_AMT = rf"(?:{_CUR}\s?)?(?<![\d.,])(?:{_NUM})(?![\d])(?:\s?{_CUR})?"

_UPPER = re.compile(
    rf"\b(?P<w>bis zu|bis|up to|höchstens|hoechstens|maximal|max\.?|at most|unter|below|under|"
    rf"less than|weniger als)\s+(?P<a>{_AMT})",
    _I,
)
_LOWER = re.compile(
    rf"\b(?P<w>über|ueber|ab|above|over|from|more than|mehr als)\s+(?P<a>{_AMT})", _I
)
_BETWEEN = re.compile(
    rf"\b(?:zwischen|between)\s+(?P<a>{_AMT})\s+(?:und|and|-)\s+(?P<b>{_AMT})", _I
)
_LIMIT = re.compile(
    r"\b(?:höchstens|hoechstens|maximal|max\.?|at most|no more than|up to|bis zu)\s+"
    r"(?P<n>\d+)\s+(?:(?P<what>[^\s\d]+)\s+)?(?:pro|per|je|am|a|an|each)\s+"
    r"(?P<per>tag|stunde|day|hour)\b",
    _I,
)
_INTERNAL = re.compile(
    r"\b(?:nur\s+(?:an\s+)?interne\s+empfänger|nur\s+intern\b|"
    r"only\s+(?:to\s+)?internal\s+recipients|internal\s+recipients\s+only|internal\s+only)",
    _I,
)
#: An address, `@domain` or a bare domain: lowercase ASCII LDH only.
_LDH = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_TARGET = (
    rf"(?<![\w\"'.+\-@])(?:[a-z0-9!#$%&*+/=?^_`{{|}}~-]+(?:\.[a-z0-9!#$%&*+/=?^_`{{|}}~-]+)*"
    rf"@{_LDH}(?:\.{_LDH})+|@{_LDH}(?:\.{_LDH})+|{_LDH}(?:\.{_LDH})*\.[a-z]{{2,}})(?![\w@\-])"
)
_TARGETS = rf"{_TARGET}(?:\s*(?:,|\bund\b|\band\b|\boder\b|\bor\b)\s*{_TARGET})*"
_RECIPIENT = re.compile(
    rf"(?:\b(?P<only>nur|only|ausschließlich|ausschliesslich|exclusively)\s+)?"
    rf"(?:\b(?P<to>an|to|nach)\s+)?(?P<t>{_TARGETS})",
    _I,
)
_ONE_TARGET = re.compile(_TARGET, _I)
#: What the grammar cannot hold: an exception, or a sum over time ("bis
#: 5.000 € pro Monat" is no per-call amount).
_UNSUPPORTED = re.compile(
    r"\b(?:außer|ausser|except|unless|es sei denn|sofern nicht|insgesamt|in total|in summe|"
    r"total|summe|sum)\b",
    _I,
)
_PER_PERIOD = re.compile(
    r"\b(?:pro|per|je|im|in the|a|an|each)\s+(?:tag|stunde|woche|monat|jahr|day|hour|week|"
    r"month|year)\b",
    _I,
)

#: Phrases read before the single state words, so "ohne Freigabe" is not
#: read as "Freigabe".
_APPROVAL_PHRASES = re.compile(
    r"\b(?:(?:nicht|nie|niemals) ohne (?:freigabe|zu fragen)|(?:not|never) without "
    r"(?:approval|asking)|nur mit freigabe|only with approval|always ask|immer fragen|"
    r"mit freigabe|with approval)\b",
    _I,
)
#: "nicht selbstständig": a negated "on its own". Approval where it holds a
#: call; with an allow shape it is unclear which side it negates.
_NEGATED_AUTO = re.compile(
    r"\b(?:nicht|nie|niemals|not|never)\s+(?:selbstständig|selbständig|selbststaendig|"
    r"selbstaendig|selbst|allein|alleine|automatisch|on its own|by itself|automatically)\b",
    _I,
)
_AUTO_PHRASES = re.compile(
    r"\b(?:ohne freigabe|without approval|ohne (?:zu )?(?:nach)?fragen|without asking|on its own|"
    r"by itself)\b",
    _I,
)
_NEVER_WORDS = re.compile(r"\b(?:nie|niemals|never)\b", _I)
#: Negations that are no state on their own: only an otherwise-marker binds
#: them ("darüber nicht"); anywhere else the interpreter decides.
_NEGATIONS = re.compile(r"\b(?:nicht|not|kein|keine|keinen|keinem|keiner|keines|no)\b", _I)
_OTHERWISE = re.compile(
    r"\b(?:darüber|darueber|drüber|sonst|ansonsten|andernfalls|otherwise|above that|else)\b",
    _I,
)
_APPROVAL_WORDS = re.compile(
    r"\b(?:freigabe|fragen|frag|nachfragen|rückfrage|ask|approval|genehmigung)\b", _I
)
_AUTO_WORDS = re.compile(
    r"\b(?:selbstständig|selbständig|selbststaendig|selbstaendig|selbst|allein|alleine|"
    r"automatisch|automatically)\b",
    _I,
)

_RECIPIENT_DOMAIN_KEY = "recipient_domain"


#: Shapes that let a call run on its own under a condition.
_ALLOW_SHAPES: frozenset[str] = frozenset({"upper", "between", "allow", "internal"})


@dataclass(frozen=True)
class _Shape:
    kind: Literal["upper", "lower", "between", "allow", "deny", "internal", "limit"]
    start: int
    end: int
    op: Op | None = None
    values: tuple[Any, ...] = ()
    #: Words inside the shape's span that must be filler too ("höchstens
    #: 20 Mails pro Tag").
    words: tuple[str, ...] = ()


#: Words that only German or only English uses, to read "1.500" / "1,500".
_GERMAN_WORDS: frozenset[str] = frozenset(
    {
        "bis", "über", "ueber", "ab", "unter", "zwischen", "und", "höchstens", "hoechstens",
        "maximal", "weniger", "mehr", "als", "nur", "nie", "niemals", "nicht", "kein", "keine",
        "ohne", "mit", "freigabe", "fragen", "frag", "selbst", "selbstständig", "selbständig",
        "selbststaendig", "selbstaendig", "allein", "alleine", "automatisch", "sonst",
        "ansonsten", "darüber", "darueber", "drüber", "andernfalls", "darf", "er", "ist",
        "pro", "tag", "stunde", "für", "die", "der", "das", "den", "dem", "rechnungen",
        "rechnung", "zahlungen", "zahlung", "nachrichten", "nachricht", "immer",
    }
)  # fmt: skip
_ENGLISH_WORDS: frozenset[str] = frozenset(
    {
        "up", "to", "above", "over", "from", "below", "under", "less", "more", "than",
        "between", "and", "at", "most", "only", "never", "not", "no", "without", "with",
        "approval", "ask", "always", "on", "its", "own", "by", "itself", "automatically",
        "otherwise", "else", "may", "can", "for", "the", "per", "day", "hour", "each",
        "invoices", "invoice", "payments", "payment", "messages", "message",
    }
)  # fmt: skip

Lang = Literal["de", "en"] | None


def _language(text: str) -> Lang:
    """German or English when the text uses words of only that one, else None."""
    tokens = set(_TOKEN.findall(text.lower()))
    de, en = bool(tokens & _GERMAN_WORDS), bool(tokens & _ENGLISH_WORDS)
    if de == en:
        return None
    return "de" if de else "en"


def _number(raw: str, lang: Lang) -> float | int | None:
    """An amount as German or English writes it (module docstring). One
    separator before exactly three digits ("1.500", "1,500") groups
    thousands only in the text's own language (a dot in German, a comma in
    English); otherwise it could be a decimal, so None."""
    text = raw.strip()
    single = re.fullmatch(r"\d{1,3}([.,])\d{3}", text)
    if single is not None and single.group(1) != {"de": ".", "en": ","}.get(lang or ""):
        return None
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?", text):
        text = text.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?", text):
        text = text.replace(",", "")
    else:
        text = text.replace(",", ".")
    try:
        value = float(text)
    except ValueError:
        return None
    if not value <= MAX_AMOUNT:
        return None  # no real amount; the interpreter decides
    return int(value) if value.is_integer() else value


def _amount(raw: str, lang: Lang) -> float | int | None:
    """The number of an amount phrase that names its currency, else None."""
    if not re.search(_CUR, raw, _I):
        return None
    found = re.search(rf"(?<![\d.,])(?:{_NUM})(?![\d])", raw)
    return _number(found.group(0), lang) if found else None


def _targets(raw: str) -> list[str] | None:
    """Each address or domain of a target list, as a condition value:
    `@domain` or a whole address, lowercase ASCII; None when one does not
    parse."""
    out: list[str] = []
    for found in _ONE_TARGET.finditer(raw):
        token = ascii_lower(found.group(0))
        if "@" in token and not token.startswith("@"):
            address = normalised_address(token)
            if address is None:
                return None
            value = address
        else:
            domain = token.removeprefix("@")
            if normalised_address(f"x@{domain}") is None:
                return None
            value = f"@{domain}"
        if value not in out:
            out.append(value)
    return out or None


def _shapes(text: str) -> list[_Shape] | None:
    """Every shape the text holds, or None when one of them is malformed."""
    lang = _language(text)
    found: list[_Shape] = []
    for m in _LIMIT.finditer(text):
        if re.search(_CUR, m.group(0), _I):
            continue  # an amount over time, not a count
        if int(m.group("n")) > MAX_LIMIT:
            return None  # no real count; the interpreter decides
        per = m.group("per").lower()
        found.append(
            _Shape(
                "limit",
                m.start(),
                m.end(),
                values=(int(m.group("n")), "day" if per in ("tag", "day") else "hour"),
                words=(m.group("what"),) if m.group("what") else (),
            )
        )
    for m in _BETWEEN.finditer(text):
        a, b = m.group("a"), m.group("b")
        if not re.search(_CUR, a + " " + b, _I):
            continue
        low = _number(re.sub(_CUR, "", a, flags=_I), lang)
        high = _number(re.sub(_CUR, "", b, flags=_I), lang)
        if low is None or high is None or not low < high:
            return None
        found.append(_Shape("between", m.start(), m.end(), "between", (low, high)))
    for pattern, kind in ((_UPPER, "upper"), (_LOWER, "lower")):
        for m in pattern.finditer(text):
            value = _amount(m.group("a"), lang)
            if value is None:
                continue
            word = m.group("w").lower()
            op: Op
            if kind == "upper":
                op = (
                    "lt"
                    if word in ("unter", "below", "under", "less than", "weniger als")
                    else "lte"
                )
            else:
                op = "gte" if word in ("ab", "from") else "gt"
            found.append(_Shape(kind, m.start(), m.end(), op, (value,)))  # type: ignore[arg-type]
    for m in _INTERNAL.finditer(text):
        found.append(_Shape("internal", m.start(), m.end()))
    for m in _RECIPIENT.finditer(text):
        raw = m.group("t")
        if m.group("to") is None and "@" not in raw:
            continue  # a bare domain needs "an" / "to" before it
        targets = _targets(raw)
        if targets is None:
            return None
        kind = "allow" if m.group("only") else "deny"
        found.append(_Shape(kind, m.start(), m.end(), values=tuple(targets)))  # type: ignore[arg-type]
    # A shape inside another one's span is part of it (the between's bounds).
    kept = [
        s
        for s in found
        if not any(o is not s and o.start <= s.start and s.end <= o.end and o != s for o in found)
    ]
    return sorted(kept, key=lambda s: s.start)


def _without(text: str, shape: _Shape | None) -> str:
    if shape is None:
        return text
    return text[: shape.start] + " " + text[shape.end :]


#: What `_States.one` returns when a text names two states.
_CONFLICT: Final = "conflict"


@dataclass(frozen=True)
class _States:
    never: bool
    approval: bool
    auto: bool
    #: A bare "nicht", "keine", "not", "no" the phrases did not take up.
    negation: bool

    def one(self, *, negation_is_never: bool = False) -> Any:
        """The one state named: a `State`, None for none, `_CONFLICT`."""
        never = self.never or (negation_is_never and self.negation)
        flags: tuple[tuple[State, bool], ...] = (
            ("never", never),
            ("approval", self.approval),
            ("auto", self.auto),
        )
        named = [state for state, on in flags if on]
        if len(named) > 1:
            return _CONFLICT
        return named[0] if named else None


#: Words that say nothing about the state or the scope, on any scope.
_FILLER_TOKENS: frozenset[str] = frozenset(
    {
        # who may
        "darf",
        "er",
        "may",
        "can",
        # "ist ok"
        "ist",
        "ok",
        "okay",
        # articles and prepositions
        "an",
        "to",
        "für",
        "for",
        "die",
        "der",
        "das",
        "den",
        "dem",
        "the",
        "a",
        # the currency
        "€",
        "eur",
        "euro",
        "euros",
    }
)
#: What an action is about, one group per object. A noun is filler only on
#: a scope of exactly one action whose label names its object ("Rechnungen"
#: on "Rechnung senden"); on a wider scope it narrows to the actions it
#: names, which the rule would not.
_OBJECT_NOUNS: tuple[frozenset[str], ...] = (
    frozenset({"rechnung", "rechnungen", "invoice", "invoices"}),
    frozenset({"zahlung", "zahlungen", "payment", "payments"}),
    frozenset(
        {
            "mail", "mails", "e-mail", "e-mails", "email", "emails",
            "nachricht", "nachrichten", "message", "messages",
        }
    ),
)  # fmt: skip
#: "on its own" and its kin: the only state an allow shape's own words say.
_AUTO_TOKENS: frozenset[str] = frozenset(
    {
        "selbst", "selbstständig", "selbständig", "selbststaendig", "selbstaendig",
        "on", "its", "own", "automatically", "allein", "alleine",
    }
)  # fmt: skip
#: The single words that name a state after an otherwise-marker; "nur",
#: "mit", "ohne", "immer" count only inside a phrase ("nur mit Freigabe").
_STATE_WORDS: frozenset[str] = _AUTO_TOKENS - {"on", "its", "own"} | frozenset(
    {
        "nie", "niemals", "never", "nicht", "not", "no", "kein", "keine",
        "fragen", "frag", "nachfragen", "ask", "approval", "freigabe",
    }
)  # fmt: skip
_NEGATION_TOKENS: frozenset[str] = frozenset(
    {"nicht", "not", "kein", "keine", "keinen", "no", "nie", "niemals", "never"}
)
_TOKEN = re.compile("[^\\s,.;:!?()\"\u201e\u201c\u201d'\u201a\u2018\u2019\u2013\u2014/]+")


def _filler(catalog: Sequence[ConnectionActions], scope: RuleScope) -> frozenset[str]:
    """The filler words for a rule on `scope`: `_FILLER_TOKENS`; the scope's
    own connection id and (when one word) its label; and -- only on a scope
    of exactly one action -- that action's own label and the object nouns
    it names. Anything else is never filler: another connection's name
    names a scope the rule is not on, a label can say "sperren" or
    "löschen", and a noun ("Rechnungen") on a wider scope names actions the
    rule does not narrow to."""
    words: set[str] = set(_FILLER_TOKENS)
    conn = next((c for c in catalog if c.connection == scope.connection), None)
    if conn is None:
        return frozenset(words)
    words.add(conn.connection.lower())
    label = _TOKEN.findall(conn.label.lower())
    if len(label) == 1:
        words.add(label[0])
    if scope.tool is not None:
        action = next((a for a in conn.actions if a.tool == scope.tool), None)
        if action is not None:
            named = set(_TOKEN.findall(action.label.lower()))
            words.update(named)
            for nouns in _OBJECT_NOUNS:
                if nouns & named:
                    words.update(nouns)
    return frozenset(words)


def _state_count(segment: str, filler: frozenset[str], singles: frozenset[str]) -> int | None:
    """How many states `segment` names -- each phrase or state word in
    `singles` counts once -- or None when a word is neither a state nor
    filler."""
    count = 0
    for phrase in (_APPROVAL_PHRASES, _NEGATED_AUTO, _AUTO_PHRASES):
        count += len(phrase.findall(segment))
        segment = phrase.sub(" ", segment)
    for token in _TOKEN.findall(segment.lower()):
        if token in singles:
            count += 1
        elif token not in filler:
            return None
    return count


def _one_state(segment: str, filler: frozenset[str], singles: frozenset[str]) -> bool:
    """Whether `segment` names exactly one state -- one phrase or one state
    word -- and nothing but filler besides."""
    return _state_count(segment, filler, singles) == 1


def _at_most_one_state(segment: str, filler: frozenset[str]) -> bool:
    """Whether `segment` names no state or one, and nothing but filler
    besides (a shape that has a default: "bis 5000 €", "über 1.000 €")."""
    return _state_count(segment, filler, _STATE_WORDS) in (0, 1)


def _split_otherwise(rest: str) -> tuple[str, str | None]:
    """The text before an otherwise-marker ("darüber", "sonst", ...) and
    after it; None after when there is none."""
    found = _OTHERWISE.search(rest)
    if found is None:
        return rest, None
    return rest[: found.start()], rest[found.end() :]


def _states(rest: str) -> _States:
    approval = bool(_APPROVAL_PHRASES.search(rest))
    rest = _APPROVAL_PHRASES.sub(" ", rest)
    negated_auto = bool(_NEGATED_AUTO.search(rest))
    rest = _NEGATED_AUTO.sub(" ", rest)
    auto = bool(_AUTO_PHRASES.search(rest))
    rest = _AUTO_PHRASES.sub(" ", rest)
    return _States(
        never=bool(_NEVER_WORDS.search(rest)),
        approval=approval or negated_auto or bool(_APPROVAL_WORDS.search(rest)),
        auto=auto or bool(_AUTO_WORDS.search(rest)),
        negation=bool(_NEGATIONS.search(rest)),
    )


# -- scope and fields ---------------------------------------------------------------


def _names(text: str, conn: ConnectionActions) -> bool:
    for name in {conn.label, conn.connection}:
        if name and re.search(rf"(?<![\w-]){re.escape(ascii_lower(name))}(?![\w-])", text, _I):
            return True
    return False


def _named_scope(text: str, catalog: Sequence[ConnectionActions]) -> RuleScope | None:
    """The one connection the text names; `{}` for none, None for several."""
    named = [c for c in catalog if _names(text, c)]
    if len(named) > 1:
        return None
    return RuleScope(connection=named[0].connection) if named else RuleScope()


def _limit_scope(
    text: str, catalog: Sequence[ConnectionActions], hint: RuleScope | None
) -> tuple[RuleScope, list[str] | None] | None:
    if hint is None:
        named = _named_scope(text, catalog)
        if named is None or named.connection is None:
            return None
        return named, None
    if hint.connection is None:
        return None
    scope = RuleScope(connection=hint.connection)
    if hint.tool is not None:
        return scope, [hint.tool]
    if hint.kind is None and not hint.except_tools:
        return scope, None
    conn = next((c for c in catalog if c.connection == hint.connection), None)
    # A limit counts every call of a tool: only those whose calls are of the kind
    # by themselves, not one that has it with certain arguments only.
    tools = [
        a.tool
        for a in (scope_actions(hint, conn) if conn is not None else [])
        if hint.kind is None or hint.kind in kinds_of(a.tier, a.right)
    ]
    return (scope, tools) if tools else None


def _amount_field(fields: Sequence[FieldOption]) -> FieldOption | None:
    numbers = [f for f in fields if f.type == "number" and f.ref.source == "capa"]
    euro = [f for f in numbers if f.ref.key == VALUE_EUR]
    if euro:
        return euro[0]
    return numbers[0] if len(numbers) == 1 else None


def _recipient_fields(fields: Sequence[FieldOption]) -> list[FieldOption] | None:
    """The recipient fields of the scope; None when one cannot take an
    address rule (a capa `recipient_domain` holds bare domains)."""
    out: list[FieldOption] = []
    for f in fields:
        if f.ref.source == "capa" and f.ref.key == _RECIPIENT_DOMAIN_KEY:
            return None
        if f.ref.source == "arg" and (f.ref.path or "").lower() in RECIPIENT_PATHS:
            if f.type != "text":
                return None
            out.append(f)
    return out


# -- reading it back ----------------------------------------------------------------

_STATE_DE: dict[str, str] = {"auto": "selbstständig", "approval": "mit Freigabe", "never": "nie"}
_STATE_EN: dict[str, str] = {"auto": "on its own", "approval": "with approval", "never": "never"}
_OP_DE: dict[str, str] = {
    "gt": "über",
    "gte": "ab",
    "lt": "unter",
    "lte": "bis",
    "eq": "ist",
    "neq": "ist nicht",
    "ends_with": "endet auf",
    "contains": "enthält",
    "one_of": "ist einer von",
    "not_one_of": "ist keiner von",
    "before": "vor",
    "after": "nach",
    "all_in_domains": "bei",
}
_OP_EN: dict[str, str] = {
    "gt": "over",
    "gte": "from",
    "lt": "under",
    "lte": "up to",
    "eq": "is",
    "neq": "is not",
    "ends_with": "ends with",
    "contains": "contains",
    "one_of": "is one of",
    "not_one_of": "is none of",
    "before": "before",
    "after": "after",
    "all_in_domains": "at",
}
_KIND_DE: dict[ActionKind, str] = {
    "read": "Alles, was liest",
    "change": "Alles, was etwas ändert",
    "write": "Alles, was schreibt",
    "outward": "Alles, was nach außen geht",
    "delete": "Alles, was löscht",
}
_KIND_EN: dict[ActionKind, str] = {
    "read": "Everything that reads",
    "change": "Everything that changes something",
    "write": "Everything that writes",
    "outward": "Everything that goes outward",
    "delete": "Everything that deletes",
}
#: Beside an action whose calls are not all of the rule's kind.
_ONLY_DE: dict[ActionKind, str] = {
    "read": "nur was liest",
    "change": "nur was etwas ändert",
    "write": "nur was schreibt",
    "outward": "nur was nach außen geht",
    "delete": "nur was löscht",
}
_ONLY_EN: dict[ActionKind, str] = {
    "read": "only what reads",
    "change": "only what changes something",
    "write": "only what writes",
    "outward": "only what goes outward",
    "delete": "only what deletes",
}


def _euro(value: Any, *, de: bool) -> str:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return str(value)
    whole = float(value).is_integer()
    text = f"{value:,.0f}" if whole else f"{value:,.2f}"
    if de:
        text = text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")
        return f"{text} €"
    return f"€{text}"


def _value(cond: RuleCondition, *, de: bool) -> str:
    euro = cond.field.source == "capa" and cond.field.key == VALUE_EUR

    def one(v: Any) -> str:
        return _euro(v, de=de) if euro else str(v)

    if cond.op == "between" and isinstance(cond.value, list) and len(cond.value) == 2:
        low, high = one(cond.value[0]), one(cond.value[1])
        return f"zwischen {low} und {high}" if de else f"between {low} and {high}"
    if cond.op == "within_days":
        return f"innerhalb von {cond.value} Tagen" if de else f"within {cond.value} days"
    if isinstance(cond.value, list):
        listed = ", ".join(one(v) for v in cond.value)
    else:
        listed = one(cond.value)
    word = (_OP_DE if de else _OP_EN)[cond.op]
    return f"{word} {listed}"


def _domains_text(cond: RuleCondition, rule: GuardrailRule, *, de: bool) -> str:
    """An `all_in_domains` condition: its domains with `@`, in rule order. A
    loosening one needs every recipient in them; a holding one any one, or
    a subdomain (`compare`), so it says that."""
    domains = [f"@{d}" for d in cond.value] if isinstance(cond.value, list) else [str(cond.value)]
    last = " oder " if de else " or "
    listed = ", ".join(domains[:-1]) + last + domains[-1] if len(domains) > 1 else "".join(domains)
    word = (_OP_DE if de else _OP_EN)[cond.op]
    if condition_loosens(cond, rule):
        return (
            f"jeder Empfänger {word} {listed} ist" if de else f"every recipient is {word} {listed}"
        )
    if de:
        return f"ein Empfänger {word} {listed} ist (auch Subdomains)"
    return f"any recipient is {word} {listed} (subdomains too)"


def _scope_text(
    scope: RuleScope,
    catalog: Sequence[ConnectionActions],
    *,
    de: bool,
    own_actions: Sequence[OwnAction] = (),
) -> str:
    conn = next((c for c in catalog if c.connection == scope.connection), None)
    conn_label = conn.label if conn is not None else (scope.connection or "")
    if scope.own_action is not None:
        # An own action is named by its label, never by the generic tool it
        # is cut from: the rule holds only that call.
        own = next((a for a in own_actions if a.id == scope.own_action), None)
        if own is not None and (own.connection, own.tool) == (scope.connection, scope.tool):
            return f"{own.label} ({conn_label})"
        unknown = "Unbekannte eigene Aktion" if de else "Unknown own action"
        return f"{unknown} ({conn_label})"
    if scope.tool is not None:
        action = (
            next((a for a in conn.actions if a.tool == scope.tool), None)
            if conn is not None
            else None
        )
        text = f"{action.label if action else scope.tool} ({conn_label})"
        if scope.kind is not None and not (action and action.always_has_kind(scope.kind)):
            text += f", {(_ONLY_DE if de else _ONLY_EN)[scope.kind]}"
        return text
    if scope.kind is not None:
        kind = (_KIND_DE if de else _KIND_EN)[scope.kind]
        text = f"{kind} ({conn_label})" if scope.connection else kind
    elif scope.connection is not None:
        text = f"Alle Aktionen von {conn_label}" if de else f"Every action of {conn_label}"
    else:
        text = "Alle Aktionen" if de else "Every action"
    if scope.except_tools:
        text += (" außer " if de else " except ") + ", ".join(scope.except_tools)
    return text


def _field_label(cond: RuleCondition, labels: dict[tuple[str, str | None], str]) -> str:
    """A condition field's label: the catalog's; for a record field the
    full field path of its check path (what is compared, from which read)."""
    cp = cond.field.check_path
    if cp is not None:
        return cp.field
    return labels.get(
        (cond.field.source, cond.field.path or cond.field.key),
        cond.field.path or cond.field.key or "?",
    )


def understood_as(
    rule: GuardrailRule,
    catalog: Sequence[ConnectionActions],
    own_actions: Sequence[OwnAction] = (),
) -> tuple[str, str]:
    """What `rule` does, in German and in English, worded from the rule
    itself -- never from a model's prose -- so the person accepts what
    runs. A rule on an own action is named by the own action's label
    (`own_actions`: those the rule may be read with)."""
    labels: dict[tuple[str, str | None], str] = {
        (f.ref.source, f.ref.path or f.ref.key): f.label for f in scope_fields(rule.scope, catalog)
    }
    out: list[str] = []
    for de in (True, False):
        states = _STATE_DE if de else _STATE_EN
        parts: list[str] = []
        for cond in rule.conditions:
            then = cond.then or rule.state
            said = states[then] if then is not None else ("wie bisher" if de else "as before")
            if cond.op == "all_in_domains":
                what = _domains_text(cond, rule, de=de)
            else:
                what = f"{_field_label(cond, labels)} {_value(cond, de=de)}"
            parts.append(f"{'wenn' if de else 'if'} {what}: {said}")
        if rule.limit is not None:
            per = {"day": ("Tag", "day"), "hour": ("Stunde", "hour")}[rule.limit.per]
            tools = f" ({', '.join(rule.limit.tools)})" if rule.limit.tools else ""
            parts.append(
                f"höchstens {rule.limit.max} pro {per[0]}{tools}"
                if de
                else f"at most {rule.limit.max} per {per[1]}{tools}"
            )
        if rule.state is not None:
            if rule.conditions:
                parts.append(f"{'sonst' if de else 'otherwise'} {states[rule.state]}")
            else:
                parts.append(states[rule.state])
        scope = _scope_text(rule.scope, catalog, de=de, own_actions=own_actions)
        out.append(f"{scope}: " + "; ".join(parts))
    return out[0], out[1]


def draft_hints(rule: GuardrailRule) -> tuple[str, ...]:
    """The hints a draft carries: a deny of a whole address catches only
    its `+tag` subaddresses (decision 7)."""
    for cond in rule.conditions:
        then = cond.then or rule.state
        if (
            then == "never"
            and cond.op in ("eq", "one_of")
            and any(
                isinstance(v, str) and "@" in v and not v.startswith("@")
                for v in (cond.value if isinstance(cond.value, list) else [cond.value])
            )
        ):
            return (EXACT_ADDRESS_DENY,)
    return ()


# -- the parser ---------------------------------------------------------------------


def _new_id() -> str:
    return f"r-{uuid.uuid4().hex[:12]}"


def _conditions(
    shape: _Shape,
    fields: Sequence[FieldOption],
    then: State,
    internal_domains: Sequence[str],
) -> list[RuleCondition] | None:
    if shape.kind in ("upper", "lower", "between"):
        amount = _amount_field(fields)
        if amount is None or shape.op is None:
            return None
        value: Any = list(shape.values) if shape.op == "between" else shape.values[0]
        return [RuleCondition(field=amount.ref, type="number", op=shape.op, value=value, then=then)]
    recipients = _recipient_fields(fields)
    if not recipients:
        return None
    if shape.kind == "internal":
        values = []
        for domain in internal_domains:
            clean = ascii_lower(domain.strip()).removeprefix("@")
            if is_free_mail(clean):
                continue  # a public provider is never internal
            if normalised_address(f"x@{clean}") is None:
                return None
            if f"@{clean}" not in values:
                values.append(f"@{clean}")
        if not values:
            return None
    else:
        values = [str(v) for v in shape.values]
    if shape.kind in ("allow", "internal") and len(recipients) != 1:
        return None  # an allow-list on one field cannot hold the others
    return [
        RuleCondition(
            field=f.ref,
            type="text",
            op="ends_with" if v.startswith("@") else "eq",
            value=v,
            then=then,
        )
        for f in recipients
        for v in values
    ]


#: Why a rule is `pending` while its tool listing or its connection's
#: actions are not known in this process: a later refresh decides.
LISTING_UNKNOWN: Final = frozenset({"schema_unknown", "catalog_unknown"})


def waits_for_listing(status: RuleStatus) -> bool:
    """Whether `status` is `pending` only until the listing is known."""
    return status.check == "pending" and status.detail.get("reason") in LISTING_UNKNOWN


def checks_out_or_waits(status: RuleStatus) -> bool:
    """`checkable`, or `pending` only until the listing is known."""
    return status.check == "checkable" or waits_for_listing(status)


def reading_scope(hint: RuleScope | None) -> RuleScope | None:
    """The scope text on `hint` is read for: an own action's text for the own
    action's tool (the parsers and the interpreter's model know tools, not
    own actions); `onto_own_action` puts the reading back on it."""
    if hint is not None and hint.own_action is not None:
        return hint.model_copy(update={"own_action": None})
    return hint


def onto_own_action(
    draft: RuleDraft,
    hint: RuleScope | None,
    catalog: Sequence[ConnectionActions],
    own_actions: Sequence[OwnAction],
) -> RuleDraft | None:
    """A draft read for an own action's tool (`reading_scope`), put on the
    own action `hint` names -- the one way a reading reaches an own action
    (the instant parser, the interpreter, and so the rule editor, the
    Copilot and the background reading alike). An own action is a subset of
    its tool's calls, so this only narrows. Fail-closed: None (not
    understood) unless the draft's scope is exactly the hint's tool scope
    and it has no limit (an own action's limit is never counted), and the
    rule on the own action checks out -- `checkable`, or `pending` only
    because the tool's listing is not known here yet (`LISTING_UNKNOWN`):
    such a draft is returned and its caller shows it pending (the editor)
    or asks again later (the background reading), never "not understood".
    "Verstanden als …" is worded again with the own action's label. A draft
    for a hint without an own action is returned as it is."""
    from oc8.guardrails.status import check_rule

    if hint is None or hint.own_action is None:
        return draft
    rule = draft.rule
    if rule.scope != reading_scope(hint) or rule.limit is not None:
        return None
    try:
        moved = GuardrailRule.model_validate(
            {**rule.model_dump(mode="json"), "scope": hint.model_dump(mode="json")}
        )
    except ValueError:
        return None
    if not checks_out_or_waits(check_rule(moved, catalog, own_actions)):
        return None
    de, en = understood_as(moved, catalog, own_actions)
    return RuleDraft(
        rule=moved.model_copy(update={"understood_as": de}),
        understood_as_de=de,
        understood_as_en=en,
        via=draft.via,
        hints=draft.hints,
    )


def parse_instant(
    text: str,
    *,
    catalog: Sequence[ConnectionActions],
    scope_hint: RuleScope | None,
    internal_domains: Sequence[str],
    own_actions: Sequence[OwnAction] = (),
) -> RuleDraft | None:
    """`text` as a rule draft, or None for the interpreter; see the module
    docstring. `own_actions`: those the draft may be read with (an
    own-action hint's own action among them). Text on an own action is
    read for its tool and put on the own action (`onto_own_action`)."""
    from oc8.guardrails.status import check_rule

    if scope_hint is not None and scope_hint.own_action is not None:
        draft = parse_instant(
            text,
            catalog=catalog,
            scope_hint=reading_scope(scope_hint),
            internal_domains=internal_domains,
            own_actions=own_actions,
        )
        return onto_own_action(draft, scope_hint, catalog, own_actions) if draft else None

    raw = text.strip()
    if not raw or len(raw) > _MAX_TEXT or has_at_lookalike(raw):
        return None
    if any(c.isdecimal() and not c.isascii() for c in raw):
        return None  # digits of another script: the browser cannot read them alike
    if "\u0131" in raw or "\u0130" in raw:
        return None  # dotless and dotted I: Python and the browser fold them apart
    norm = ascii_lower(unicodedata.normalize("NFC", raw))
    if _UNSUPPORTED.search(norm):
        return None
    shapes = _shapes(norm)
    if shapes is None or len(shapes) > 1:
        return None
    shape = shapes[0] if shapes else None
    rest = _without(norm, shape)
    if re.search(_CUR, rest, _I) or "@" in rest or _PER_PERIOD.search(rest):
        return None
    head, tail = _split_otherwise(rest)
    if tail is not None and shape is not None and len(head) < shape.start:
        return None  # "sonst bis 5000 € nie": the otherwise of what?
    first = _states(head)
    other = _states(tail) if tail is not None else None
    # The filler words belong to the scope the rule is on: the hint, else
    # the one connection the text names.
    on = scope_hint if scope_hint is not None else _named_scope(norm, catalog)
    if on is None:
        return None  # two connections named: which one?
    words = _filler(catalog, on)
    if shape is not None and not all(w.lower() in words for w in shape.words):
        return None  # "höchstens 20 Zahlungen pro Tag" on all of Odoo
    # Every path: once the shape and the states are taken out, every word
    # left must be filler. A word the parser does not know could narrow
    # ("nur Rechnungen") or forbid ("verboten"), so the interpreter decides.
    if tail is not None and not _one_state(tail, words, _STATE_WORDS):
        return None  # "darüber nur mit", "sonst nicht nie": which state?
    if shape is None:
        # "selbstständig", "nur mit Freigabe": the state is all there is.
        if not _one_state(head, words, _STATE_WORDS):
            return None
    elif shape.kind == "deny":
        # "keine Mails an @x.de": one negation, the rest filler.
        if not _one_state(head, words, _NEGATION_TOKENS):
            return None
        first = replace(first, never=True, negation=False)
    elif not _at_most_one_state(head, words):
        return None  # allow, lower, limit: one state at most, or the default
    if first.negation or (other is not None and other.negation and shape is None):
        return None  # a bare "nicht" / "keine": which way?

    scope: RuleScope | None
    limit: RuleLimit | None = None
    conditions: list[RuleCondition] = []
    state: State | None
    if shape is None or shape.kind == "limit":
        if other is not None:
            return None  # "sonst …" needs something it is the otherwise of
        said = first.one()
        if said is _CONFLICT:
            return None
        if shape is None:
            if said is None:
                return None
            scope = scope_hint if scope_hint is not None else _named_scope(norm, catalog)
            if scope is None:
                return None
            state = said
        else:
            if (
                said is not None
                and scope_hint is not None
                and (
                    scope_hint.tool is not None
                    or scope_hint.kind is not None
                    or scope_hint.except_tools
                )
            ):
                # A limit lives on the connection; its state would hold every
                # action there, wider than the hinted action or kind.
                return None
            found = _limit_scope(norm, catalog, scope_hint)
            if found is None:
                return None
            scope, tools = found
            limit = RuleLimit(max=int(shape.values[0]), per=shape.values[1], tools=tools)
            state = said
    else:
        scope = scope_hint if scope_hint is not None else _named_scope(norm, catalog)
        if scope is None:
            return None
        fields = scope_fields(scope, catalog)
        otherwise = other.one(negation_is_never=True) if other is not None else None
        if otherwise is _CONFLICT:
            return None
        if shape.kind in _ALLOW_SHAPES:
            # What runs on its own under the condition; only an explicit
            # "darüber / sonst …" may say what holds the rest.
            if first.never or first.approval:
                return None
            if otherwise == "auto":
                return None
            state = otherwise or "approval"
            then: State = "auto"
        else:  # lower, deny: what holds the call, and what else runs
            said = first.one()
            if said is _CONFLICT or said == "auto":
                return None  # "über 1.000 € selbstständig": which way?
            if shape.kind == "deny" and said != "never":
                return None  # "an @firma.de" alone says neither only nor never
            then = said or "approval"
            if otherwise is not None and STATE_RANK[otherwise] >= STATE_RANK[then]:
                return None  # the rest held at least as strictly: which way?
            state = otherwise
        found_conditions = _conditions(shape, fields, then, internal_domains)
        if found_conditions is None:
            return None
        conditions = found_conditions
    if scope_hint is None and (state == "auto" or any(cond.then == "auto" for cond in conditions)):
        return None  # never "on its own" for a scope the person did not pick
    try:
        rule = GuardrailRule(
            id=_new_id(),
            scope=scope,
            state=state,
            conditions=conditions,
            limit=limit,
            text=raw,
            accepted=False,
            origin="user",
        )
    except ValueError:
        return None
    if check_rule(rule, catalog, own_actions).check != "checkable":
        return None
    de, en = understood_as(rule, catalog, own_actions)
    return RuleDraft(
        rule=rule.model_copy(update={"understood_as": de}),
        understood_as_de=de,
        understood_as_en=en,
        via="instant",
        hints=draft_hints(rule),
    )
