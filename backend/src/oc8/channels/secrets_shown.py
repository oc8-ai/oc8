"""What must not stand in a message to a messenger: credentials, and those in an address too.

`copilot.redaction` finds a credential by the word before it, in text a person wrote. An
address carries them in ways of its own (a signature, a session, a one-time code, a name in
front of the host), often under a name nobody lists. So whatever of an address may be one is
hidden here. That costs a card its approval on the phone, never the card."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final
from urllib.parse import unquote_plus

from oc8.copilot.redaction import redact_text

HIDDEN: Final = "[redacted]"

#: Names of a parameter whose value lets somebody in, or may. "code" and "state" are a sign-in's.
_NAMES: Final = frozenset(
    {
        *("auth", "authorization", "bearer", "code", "cookie", "cred", "credential"),
        *("credentials", "cvc", "cvv", "hash", "hmac", "jwt", "kennwort", "key", "nonce"),
        *("otp", "pass", "passcode", "passwd", "totp"),
        *("passphrase", "password", "passwort", "pin", "pw", "pwd", "secret", "session"),
        *("sid", "sig", "sign", "signature", "state", "ticket", "token"),
    }
)
#: Those of them that are ordinary fields of a record: as the name of an argument they say
#: nothing, only what stands under them does.
_ORDINARY: Final = frozenset({"code", "hash", "key", "sign", "state", "ticket"})
#: Names of an argument that end in "key" and open nothing. Any other is a credential's.
_PLAIN_KEYS: Final = frozenset(
    {
        *("key", "externalkey", "foreignkey", "groupkey", "idempotencykey", "issuekey"),
        *("parentkey", "partitionkey", "primarykey", "projectkey", "recordkey", "sortkey"),
    }
)
#: What a "code" is of when it lets nobody in.
_PLAIN_CODES: Final = frozenset(
    {
        *("account", "area", "article", "bar", "country", "currency", "default", "error"),
        *("item", "language", "postal", "product", "promo", "reference", "sku", "status"),
        *("tax", "zip"),
    }
)
_NAME_ENDS: Final = ("key", "token", "secret", "password", "signature", "session", "sessionid")
_DIGITS: Final = re.compile(r"[0-9]{4,10}")
#: Letters and digits together, too short for `_looks_random`.
_SHORT_MIX: Final = re.compile(r"(?=.*[0-9])(?=.*[A-Za-z])[A-Za-z0-9]{4,15}")
_BETWEEN: Final = re.compile(r"[\s_-]")
#: In the name of an argument these say it wherever they stand.
_ANYWHERE: Final = re.compile(
    r"(?:apikey|authorization|credential|kennwort|password|passwort|secret|token)"
)
#: Beside "tokens" they say that a number is how many of them.
_HOW_MANY: Final = frozenset({"max", "min", "input", "output", "total", "limit", "count"})
#: Where a name stands beside its "value", as in a list of headers or form fields.
_LABELS: Final = frozenset({"name", "key", "field", "header"})
_WORD: Final = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
_SPACES: Final = re.compile(r"(\s+)")
#: What parts one parameter from the next, and the address from its first.
_PARTS: Final = re.compile(r"([?#&;])")
_USER: Final = re.compile(r"(://)([^/?#\\]*)@")
_RUNS: Final = re.compile(r"[A-Za-z0-9]{12,}")


def _decoded(text: str) -> str:
    """Without the escapes that would hide a name, however often they were put on it."""
    for _ in range(5):
        plain = unquote_plus(text)
        if plain == text:
            break
        text = plain
    return text


def _letters(name: str) -> str:
    return re.sub(r"[^a-z]", "", _decoded(name).lower())


def _words(name: str) -> list[str]:
    return [word.lower() for word in _WORD.findall(_decoded(name))]


def _names_a_secret(name: str) -> bool:
    """Of a parameter in an address."""
    whole = _letters(name)
    return whole in _NAMES or whole.endswith(_NAME_ENDS) or not _NAMES.isdisjoint(_words(name))


def _argument_names_a_secret(name: str) -> bool:
    """Of an argument of a call, where some of these names are ordinary fields."""
    whole, names = _letters(name), _NAMES - _ORDINARY
    if whole in names or not names.isdisjoint(_words(name)):
        return True
    one = whole.removesuffix("s")
    if one.endswith("key"):
        return one not in _PLAIN_KEYS
    return whole.endswith(_NAME_ENDS) or bool(_ANYWHERE.search(whole))


def _is_a_count(name: str, value: Any) -> bool:
    """A number under a name like `max_tokens`, that names no other secret."""
    number = isinstance(value, int | float) and not isinstance(value, bool)
    if not number and not (isinstance(value, str) and re.fullmatch("[0-9]+", value)):
        return False
    words = _words(name)
    if words.count("tokens") != 1:
        return False
    at = words.index("tokens")
    beside = {*words[max(at - 1, 0) : at], *words[at + 1 : at + 2]}
    others = "_".join(words[:at] + words[at + 1 :])
    return not _HOW_MANY.isdisjoint(beside) and not _argument_names_a_secret(others)


def _code_of(name: str) -> str | None:
    """What the code is of that an argument is named after, "" if it does not say; None if it
    is not named after one."""
    words = ["code" if word == "codes" else word for word in _words(name)]
    if "code" in words:
        at = words.index("code")
        return words[at - 1] if at else ""
    whole = _letters(name).removesuffix("s")
    return whole.removesuffix("code") if whole.endswith("code") else None


def _is_a_secret(name: str, value: Any) -> bool:
    """What stands under an argument whose name alone does not decide it."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        return False
    plain = _decoded(str(value))
    bare = _BETWEEN.sub("", plain)
    code = _code_of(name)
    if code is not None and code not in _PLAIN_CODES:
        # `code` alone is as often a record's own, so there only digits are one.
        if _DIGITS.fullmatch(bare) or (code and _SHORT_MIX.fullmatch(bare)):
            return True
        return _looks_random(bare)
    # A key's name was looked at already, and many of them have dashes: no blanks taken out.
    if _letters(name) != "key" and _ORDINARY.isdisjoint({*_words(name)} - {"key", "code"}):
        return _names_a_secret(name) and _looks_random(plain)
    return _looks_random(bare)


def _looks_random(text: str) -> bool:
    """A long run of letters and digits that is no word and no number."""
    for run in _RUNS.findall(text):
        letters = any(c.isalpha() for c in run)
        digits = any(c.isdigit() for c in run)
        mixed = any(c.islower() for c in run) and any(c.isupper() for c in run)
        if letters and digits and (mixed or len(run) >= 16):
            return True
        if mixed and len(run) >= 20:
            return True
    return False


def _safe_part(part: str) -> str:
    name, equals, value = part.partition("=")
    if not equals:
        return HIDDEN if _looks_random(_decoded(part)) else part
    plain = _decoded(value)
    if value and (_names_a_secret(name) or _looks_random(plain)):
        return f"{name}={HIDDEN}"
    # An address in an address.
    if plain != part and _safe_word(plain) != plain:
        return f"{name}={HIDDEN}"
    return part


def _safe_word(word: str) -> str:
    """`word`, a piece of text without a space in it, without what it carries if it is an
    address."""
    if "://" not in word and not ("=" in word and _PARTS.search(word)):
        return word
    word = _USER.sub(rf"\1{HIDDEN}@", word)
    first, *rest = _PARTS.split(word)
    path = "/".join(HIDDEN if _looks_random(_decoded(each)) else each for each in first.split("/"))
    return path + "".join(
        each if number % 2 == 0 else _safe_part(each) for number, each in enumerate(rest)
    )


def safe_text(text: str) -> str:
    """`text` as a messenger may show it. Anything hidden makes it differ."""
    return redact_text("".join(_safe_word(word) for word in _SPACES.split(text)))


def _is_a_pair(value: Any) -> bool:
    """A name and its value as a list of the two."""
    return isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)


def _tells(names: Sequence[str], value: Any) -> bool:
    """Whether one of the names makes a secret of anything in `value`."""
    if isinstance(value, Mapping):
        return any(_tells(names, inner) for inner in value.values())
    if isinstance(value, list):
        return any(_tells(names, inner) for inner in value)
    return any(_is_a_secret(name, value) for name in names)


def safe_value(value: Any) -> Any:
    """The same for the arguments of a call: every text in them, the names too, and what
    stands under a name that says it is a credential, whatever it looks like. Under a name
    that may be a credential's or an ordinary field's, if it looks like one, however deep it
    stands there."""

    def each(inner: Any, names: Sequence[str] = ()) -> Any:
        """`names`: all those it stands under."""
        if isinstance(inner, list):
            if any(_is_a_pair(item) and _tells(names, item) for item in inner):
                # Which of the two halves is the secret one, nobody can tell.
                return HIDDEN
            return [
                [each(item[0], names), under([item[0], *names], item[1])]
                if _is_a_pair(item)
                else each(item, names)
                for item in inner
            ]
        if isinstance(inner, Mapping):
            labels = [
                label
                for key, label in inner.items()
                if str(key).lower() in _LABELS and isinstance(label, str)
            ]
            return {
                safe_text(str(key)): under(
                    [str(key), *(labels if str(key).lower() == "value" else ()), *names], item
                )
                for key, item in inner.items()
            }
        if _tells(names, inner):
            return HIDDEN
        return safe_text(inner) if isinstance(inner, str) else inner

    def under(names: Sequence[str], item: Any) -> Any:
        if item is None or item in ("", [], {}):
            return item
        names = [name for name in names if not _is_a_count(name, item)]
        return HIDDEN if any(map(_argument_names_a_secret, names)) else each(item, names)

    return each(value)
