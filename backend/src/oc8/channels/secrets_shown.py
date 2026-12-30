"""What must not stand in a message to a messenger: credentials, and those in an address too.

`copilot.redaction` finds a credential by the word before it, in text a person wrote. An
address carries them in ways of its own (a signature, a session, a one-time code, a name in
front of the host), often under a name nobody lists. So whatever of an address may be one is
hidden here. That costs a card its approval on the phone, never the card."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import unquote_plus

from oc8.copilot.redaction import redact_text, redact_value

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
_NAME_ENDS: Final = ("key", "token", "secret", "password", "signature", "session", "sessionid")
_KEYS: Final = (
    *("accesskey", "apikey", "authkey", "encryptionkey", "masterkey", "privatekey"),
    *("secretkey", "sharedkey", "signingkey", "sshkey"),
)
#: Arguments a one-time code is handed over in: digits there are one.
_ONE_TIME: Final = frozenset(
    {
        *("code", "accesscode", "confirmationcode", "logincode", "onetimecode"),
        *("securitycode", "smscode", "verificationcode"),
    }
)
_DIGITS: Final = re.compile(r"[0-9]{4,10}")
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


def _names_a_secret(name: str, *, argument: bool = False) -> bool:
    """`argument`: of a call, and not a parameter of an address."""
    names = _NAMES - _ORDINARY if argument else _NAMES
    ends = (*_KEYS, *_NAME_ENDS[1:]) if argument else _NAME_ENDS
    whole = _letters(name)
    words = {word.lower() for word in _WORD.findall(_decoded(name))}
    return whole in names or whole.endswith(ends) or bool(words & names)


def _is_a_secret(name: str, value: Any) -> bool:
    """What stands under an argument whose name alone says nothing."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        return False
    plain = str(value)
    if _letters(name) in _ONE_TIME and _DIGITS.fullmatch(re.sub(r"[\s-]", "", plain)):
        return True
    return _names_a_secret(name) and _looks_random(_decoded(plain))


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


def safe_value(value: Any) -> Any:
    """The same for the arguments of a call: every text in them, the names too, and what
    stands under a name that says it is a credential, whatever it looks like. Under a name
    that may be one or an ordinary field (`_ORDINARY`), if it looks like one."""

    def each(inner: Any, name: str = "") -> Any:
        if _is_a_secret(name, inner):
            return HIDDEN
        if isinstance(inner, str):
            return safe_text(inner)
        if isinstance(inner, list):
            return [each(item, name) for item in inner]
        if isinstance(inner, Mapping):
            return {safe_text(str(key)): under(str(key), item) for key, item in inner.items()}
        return inner

    def under(name: str, item: Any) -> Any:
        empty = item is None or item in ("", [], {})
        hidden = not empty and _names_a_secret(name, argument=True)
        return HIDDEN if hidden else each(item, name)

    return redact_value(each(value))
