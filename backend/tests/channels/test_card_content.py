"""What a messenger shows of a request, and what its mark stands for. Pure: no database.

The systems and the channel are invented ones: nothing here depends on a name."""

from __future__ import annotations

import json
import random
import re
import uuid
from dataclasses import replace
from typing import Any

import pytest

from oc8 import models as m
from oc8.approvals.repo import RULE_LIMIT_KEY, RULE_LIMIT_TEXT
from oc8.channels import ChannelCapabilities
from oc8.channels.content import WAITS, card_content, content_mark, for_channel
from oc8.channels.dispatch import notice_for
from oc8.channels.notice import ApprovalNotice

CARD = uuid.UUID("11111111-2222-3333-4444-555555555555")
TEXT = "Guten Tag,\n\ndie Ware kommt am Montag.\n\nGruß\nAnna"
ARGUMENTS: dict[str, Any] = {
    "recipient": {"address": "a@kunde.example", "copies": ["b@kunde.example", "c@kunde.example"]},
    "text": TEXT,
    "urgent": True,
    "tries": 3,
    "answer_to": None,
    "tags": [],
}
CAPS = ChannelCapabilities(max_classification="confidential", max_text=4000, returns_mark=True)


def _card(**kw: Any) -> m.ApprovalRequest:
    payload = {
        "tool": "zz_send",
        "arguments": ARGUMENTS,
        "connection_id": "c-1",
        "connection_name": "zz_unknown",
        **kw.pop("payload", {}),
    }
    return m.ApprovalRequest(
        **{
            "id": CARD,
            "tenant_id": uuid.uuid4(),
            "action_type": "tool_send",
            "title": "Nora wants to call zz_send",
            "detail": "Senden an den Kunden",
            "status": "pending",
            "payload": payload,
            **kw,
        }
    )


def _question(*options: dict[str, str], **kw: Any) -> m.ApprovalRequest:
    return _card(action_type="decision", payload={"options": list(options)}, **kw)


FULL = {"key": "full", "label": "Voll erstatten", "detail": "249 EUR an Frau Berger"}
HALF = {"key": "half", "label": "Halb erstatten", "detail": "124,50 EUR"}


def _size(notice: ApprovalNotice) -> int:
    """Every character of it, as a channel without any markup of its own."""
    return (
        len(notice.title)
        + len(notice.detail)
        + len(notice.amount_text)
        + len(notice.hint)
        + sum(len(f.label) + len(f.value) for f in notice.fields)
        + sum(len(o.label) + len(o.detail) for o in notice.options)
    )


def _shown(card: m.ApprovalRequest, caps: ChannelCapabilities = CAPS, **kw: Any) -> ApprovalNotice:
    notice = notice_for(card, classification=kw.pop("classification", "internal"))
    return for_channel(notice, caps, text_size=kw.pop("text_size", _size), **kw)


# ------------------------------------------------------------------ the content


def test_a_card_of_an_unknown_system_shows_recipient_and_full_text() -> None:
    shown = _shown(_card())
    assert [(f.label, f.value) for f in shown.fields] == [
        ("System", "zz_unknown"),
        ("Tool", "zz_send"),
        ("recipient.address", "a@kunde.example"),
        ("recipient.copies 1", "b@kunde.example"),
        ("recipient.copies 2", "c@kunde.example"),
        ("text", TEXT),
        ("urgent", "true"),
        ("tries", "3"),
        ("answer_to", "null"),
        ("tags", "[]"),
    ]
    assert shown.may_approve and shown.mark == content_mark(_card())
    assert shown.open_url.endswith(f"/approvals?approval={CARD}")


def test_a_preview_stands_on_top_and_replaces_nothing() -> None:
    shown = _shown(_card(payload={"preview": "Mail an Kunde Berger"}))
    assert shown.detail == "Mail an Kunde Berger\nSenden an den Kunden"
    assert "a@kunde.example" in [f.value for f in shown.fields]


@pytest.mark.parametrize("decider", ["member", "department"])
@pytest.mark.parametrize(
    ("account", "name", "said"),
    [
        ("own", "Anna", "Anna's own"),
        ("organisation", "Anna", "the organisation's"),
        ("own", "", None),
        (None, "Anna", None),
        ("zz_later", "Anna", None),
    ],
)
def test_an_own_card_names_the_system_and_whose_login(
    account: str | None, name: str, said: str | None, decider: str
) -> None:
    """To everybody who reads it alike: the department's approvers get one too."""
    info = {"decider": decider, "tool_key": "zz", "label": "Post von Zz", "account": account}
    shown = _shown(_card(payload={"direct_access": {**info, "member_name": name}}))
    assert [(f.label, f.value) for f in shown.fields[:2]] == [
        ("System", "Post von Zz (zz_unknown)"),
        ("Login", said or "not known"),
    ]
    assert shown.may_approve is (said is not None)


@pytest.mark.parametrize(
    "secret",
    [
        {"arguments": {"to": "a", "password": "hunter2hunter2"}},
        {"arguments": {"to": {"deep": [{"api_key": "sk-1234567890abcdef"}]}}},
        {"preview": "Anmelden mit password=hunter2hunter2"},
    ],
)
def test_a_secret_is_not_shown_and_nothing_with_one_is_approved(secret: dict[str, Any]) -> None:
    shown = _shown(_card(payload=secret))
    assert "hunter2" not in repr(shown) and "sk-1234" not in repr(shown)
    assert not shown.may_approve and shown.mark == ""


@pytest.mark.parametrize(
    "key",
    [
        *("passwd", "pwd", "passphrase", "private_key", "accessKey", "otp", "PIN", "session"),
        *("sessionId", "cookie", "kennwort", "totp", "to%6ben"),
    ],
)
@pytest.mark.parametrize("value", ["blau", 4711, ["blau", 4711], {"x": {"y": "blau"}}])
def test_what_stands_under_the_name_of_a_credential_is_hidden_whatever_it_is(
    key: str, value: Any
) -> None:
    for arguments in ({key: value}, {"tief": [{"to": "a", key: value}]}):
        shown = _shown(_card(payload={"arguments": arguments}))
        assert "blau" not in repr(shown.fields) and "4711" not in repr(shown.fields)
        assert key in repr(shown.fields), "that there is one is told"
        assert not shown.may_approve and shown.mark == ""


@pytest.mark.parametrize(
    "arguments",
    [
        {"state": "sale"},
        {"country_code": "DE"},
        {"postal_code": "80331"},
        {"code": "SO-2026"},
        {"code": 7},
        {"key": "sort", "sort_key": "name"},
        {"ticket": 123456},
        {"hash": "md5", "sign": True},
        {"ticket": "SO-2026-000123"},
        {"primary_key": 123456, "foreign_key": "a-1", "issue_key": "ZZ-1234"},
        {"projectKey": "ZZ", "idempotency_key": "0b9d1c52-7f7e-4a1b-9a39-2f1f6c1d3e4a"},
        *(
            {f"{of}_code": "123456"}
            for of in (
                *("country", "postal", "zip", "currency", "product", "language"),
                *("item", "tax", "error", "status", "area", "account"),
            )
        ),
        {"zipcode": "80331", "billingZipCode": "80331", "product_code": "AB-1234"},
        {"discount_code": "sommer"},
        *(
            {name: "12345678"}
            for name in ("default_code", "promo_code", "article_code", "sku_code", "barcode")
        ),
        {"reference_code": "AB12-CD34"},
        {"max_tokens": 4096, "output_tokens": 1.5, "maxTokens": "100", "tokens_limit": 7},
        {"headers": [{"name": "Accept", "value": "blau"}], "pairs": [["Accept", "blau"]]},
    ],
)
def test_an_ordinary_field_is_shown_and_costs_no_approval(arguments: dict[str, Any]) -> None:
    for each in (arguments, {"tief": [arguments]}):
        shown = _shown(_card(payload={"arguments": each}))
        assert "redacted" not in repr(shown.fields) and shown.may_approve


@pytest.mark.parametrize(
    "arguments",
    [
        {"code": "123456"},
        {"max_tokens": "blau"},
        {"max_tokens": "12 34"},
        {"tokens": 4096},
        {"access_tokens": 123456},
        {"passwords": 123456},
        {"max_passwords": 123456},
        {"secret_max_tokens": 123456},
        {"api_key_max_tokens": 123456},
        {"fields": [{"Name": "password", "Value": "blau"}]},
        {"fields": [{"KEY": "session", "VALUE": "blau"}]},
        {"fields": [{"name": "x", "key": "password", "value": "blau"}]},
        {"fields": [{"field": "Kennwort", "header": "x", "value": {"tief": "blau"}}]},
        {"token": 4096},
        {"token_of_mine": "blau"},
        {"fields": [{"name": "password", "value": "blau"}]},
        {"fields": [{"key": "session", "value": "blau"}]},
        {"headers": [["Authorization", "blau"]]},
        {"one_time_codes": [["mail", "482913"]]},
        {"one_time_codes": [["482913", "mail"]]},
        {"one_time_codes": [["mail", ["482913"]]]},
        {"one_time_codes": {"mail": "482913"}},
        {"code": 1234},
        {"code": "123 456"},
        {"code": ["123456"]},
        {"verification_code": "1234567890"},
        {"otp_code": "12"},
        {"account_verification_code": "123456"},
        {"invite_code": "AB12-CD34"},
        {"pairingCode": "ab 12"},
        {"backup_codes": ["12345678", "ab12-cd34"]},
        {"verificationcode": "1234"},
        {"license_key": "blau"},
        {"zz_key": "blau"},
        {"signing_keys": ["blau"]},
        {"key": "AB12-CD34-EF56-GH78"},
        {"ticket": "0b9d1c52-7f7e-4a1b-9a39-2f1f6c1d3e4a"},
        {"state": "Ab3d Ef6h_Ij9k-Lm2n"},
        {"api_key": "blau"},
        {"ssh-key": "blau"},
        {"access_token": "blau"},
        {"key": "Ab3dEf6hIj9kLm2n"},
        {"state": "Ab3dEf6hIj9kLm2n"},
        {"file_hash": "0123456789abcdef0123456789abcdef"},
        {"url": "https://zz.example/r?state=blau"},
        {"url": "https://zz.example/r?country_code=blau"},
    ],
)
def test_what_looks_like_a_secret_in_an_ordinary_field_is_hidden(arguments: dict[str, Any]) -> None:
    for each in (arguments, {"tief": [arguments]}):
        shown = _shown(_card(payload={"arguments": each}))
        assert "redacted" in repr(shown.fields) and not shown.may_approve


def test_pairs_under_the_name_of_a_secret_are_hidden_as_a_whole() -> None:
    arguments = {"one_time_codes": [["mail", "482913"], ["phone", "later"]]}
    shown = _shown(_card(payload={"arguments": arguments}))
    assert shown.fields[-1].label == "one_time_codes" and shown.fields[-1].value == "[redacted]"
    assert "mail" not in repr(shown.fields[2:]) and not shown.may_approve


@pytest.mark.parametrize("names", [("password", "x"), ("x", "password"), ("password", "")])
@pytest.mark.parametrize("value_first", [False, True])
def test_the_whole_value_is_hidden_whatever_else_would_hide_a_part_of_it(
    names: tuple[str, str], value_first: bool
) -> None:
    value = {"value": {"old": "blau", "token": "x"}}
    labels = dict(zip(("name", "key"), names, strict=True))
    pair = {**value, **labels} if value_first else {**labels, **value}
    shown = _shown(_card(payload={"arguments": {"fields": [pair]}}))
    assert "blau" not in repr(shown.fields) and not shown.may_approve
    assert "[redacted]" in [f.value for f in shown.fields if f.label == "fields 1.value"]


def test_a_name_that_is_a_credential_itself_is_hidden_too() -> None:
    for arguments in (
        {"https://zz.example/r?token=geheim7": "a"},
        {"tief": {"https://zz.example/r?token=geheim7": 1}},
    ):
        shown = _shown(_card(payload={"arguments": arguments}))
        assert "geheim7" not in repr(shown) and not shown.may_approve


def test_an_empty_credential_hides_nothing() -> None:
    shown = _shown(_card(payload={"arguments": {"to": "a", "session": None, "pin": ""}}))
    assert shown.may_approve


def test_a_note_for_the_company_is_shown() -> None:
    card = _card(action_type="memory_write", payload={"tier": "company", "content": "Rabatt: 3 %"})
    shown = _shown(card)
    assert ("Note", "Rabatt: 3 %") in [(f.label, f.value) for f in shown.fields]
    assert shown.may_approve


@pytest.mark.parametrize("kind", ["copilot.agent_builder", "hire_agent", "zz_later"])
def test_what_a_card_does_not_say_is_not_approved_from_it(kind: str) -> None:
    assert not card_content(_card(action_type=kind)).complete
    assert not _shown(_card(action_type=kind)).may_approve


def test_an_answer_says_what_it_means() -> None:
    """The run that carries it out is told `label (detail)`."""
    shown = _shown(_question(FULL, HALF))
    assert [(o.key, o.label, o.detail) for o in shown.options] == [
        ("full", "Voll erstatten", "249 EUR an Frau Berger"),
        ("half", "Halb erstatten", "124,50 EUR"),
    ]


def _web(
    arguments: dict[str, Any], scope: str = "zz.example", decider: str = "member"
) -> ApprovalNotice:
    info = {"decider": decider, "tool_key": "", "label": scope, "web_scope": scope}
    info["account"] = None  # type: ignore[assignment]
    card = _card()
    card.payload = {"tool": "zz_open", "arguments": arguments, "direct_access": info}
    return _shown(card)


def test_an_own_web_card_shows_the_whole_address_and_the_search_words() -> None:
    url = "https://zz.example/a/b?x=anna+lohn&seite=2#teil"
    whole = _web({"url": url})
    assert whole.may_approve and [f.value for f in whole.fields if f.label == "Address"] == [url]
    words = _web({"query": "lohn von anna"}, "web_search")
    assert words.may_approve and words.fields[-1].value == "lohn von anna"
    assert words.fields[-1].label == "Search words"


@pytest.mark.parametrize("web", [False, True], ids=["call", "web"])
def test_a_card_its_rule_no_longer_answers_says_so(web: bool) -> None:
    """Told again on a messenger, it is the same card: a yes given to it counts."""
    card = _card()
    if web:
        info = {"decider": "member", "label": "zz.example", "web_scope": "zz.example"}
        arguments = {"url": "https://zz.example/a"}
        card.payload = {"tool": "zz_open", "arguments": arguments, "direct_access": info}
    before = _shown(card)
    card.payload = {**card.payload, RULE_LIMIT_KEY: True}
    told = _shown(card)
    assert RULE_LIMIT_TEXT not in before.detail
    assert told.detail.splitlines()[-1] == RULE_LIMIT_TEXT
    assert (told.mark, told.may_approve) == (before.mark, before.may_approve)


def test_a_departments_web_card_after_it_says_the_same_and_needs_no_login() -> None:
    url = "https://zz.example/a"
    shown = _web({"url": url}, decider="department")
    assert shown.may_approve and "Login" not in [f.label for f in shown.fields]
    assert ("Address", url) in [(f.label, f.value) for f in shown.fields]


@pytest.mark.parametrize(
    "url",
    [
        "https://zz.example/r?token=SECRET&q=1",
        "https://zz.example/r?q=1&key=SECRET",
        "https://zz.example/r?q=1;password=SECRET",
        "https://zz.example/r?sig=SECRET",
        "https://zz.example/r?X-Zz-Signature=SECRET",
        "https://zz.example/r?sessionId=SECRET",
        "https://zz.example/r?code=SECRET",
        "https://zz.example/r#access_token=SECRET",
        "https://zz.example/r?to%6ben=SECRET",
        "https://zz.example/r?to%256ben=SECRET",
        "https://zz.example/r?next=https%3A%2F%2Fzz.example%2F%3Ftoken%3DSECRET",
        "https://anna:SECRET@zz.example/r",
        "https://SECRET@zz.example/r",
        "https://a@SECRET@zz.example/r",
        "zz.example/r?token=SECRET",
    ],
)
def test_a_credential_in_an_address_is_not_shown_and_not_approved(url: str) -> None:
    for arguments in ({"url": url}, {"text": f"Siehe {url} bitte", "tief": [{"x": url}]}):
        shown = _web({k: _with(v, "geheim7") for k, v in arguments.items()})
        assert "geheim7" not in repr(shown) and not shown.may_approve
    title = _shown(_card(title=f"Bitte {url.replace('SECRET', 'geheim7')} lesen"))
    assert "geheim7" not in repr(title) and not title.may_approve


def _with(value: Any, secret: str) -> Any:
    return json.loads(json.dumps(value).replace("SECRET", secret))


@pytest.mark.parametrize(
    "url",
    [
        "https://zz.example/r?x=Ab3dEf6hIj9kLm2n",
        "https://zz.example/r?x=0123456789abcdef0123456789abcdef",
        "https://zz.example/s/Ab3dEf6hIj9kLm2n",
        "https://zz.example/r?Ab3dEf6hIj9kLm2n",
    ],
)
def test_what_looks_like_a_credential_under_no_known_name_is_hidden_too(url: str) -> None:
    shown = _web({"url": url})
    assert "Ab3dEf6" not in repr(shown) and "0123456789abcdef" not in repr(shown)
    assert not shown.may_approve


@pytest.mark.parametrize(
    "url",
    [
        "https://zz.example/The-Best-10-Phones-of-2026",
        "https://zz.example/artikel/lohnverhandlung-im-mittelstand.html?seite=2&sort=name",
        "https://zz.example/a?q=was+ist+ein+token",
        "https://zz.example/a?id=20261230120000",
    ],
)
def test_an_ordinary_address_is_shown_as_it_is(url: str) -> None:
    shown = _web({"url": url})
    assert shown.may_approve and shown.fields[-1].value == url


# ------------------------------------------------- every argument, exactly once


@pytest.mark.parametrize("swapped", [False, True])
def test_another_argument_never_takes_the_place_of_the_address(swapped: bool) -> None:
    opened, other = "https://zz.example/pay", "https://zz.example/hilfe"
    pairs = [("url", opened), ("Address", other)]
    shown = _web(dict(reversed(pairs) if swapped else pairs))
    told = [(f.label, f.value) for f in shown.fields]
    assert ("url", opened) in told and ("Address", opened) not in told
    assert ("Address", other) not in told, "what does nothing is no line of oc8's"
    assert ('argument "Address"', other) in told


@pytest.mark.parametrize("name", ["System", "tool", "Login ", "FILE", "File 2", "\u0405ystem"])
def test_an_argument_cannot_pass_for_a_line_of_ours(name: str) -> None:
    shown = _shown(_card(payload={"arguments": {name: "harmlos"}}))
    (field,) = [f for f in shown.fields if f.value == "harmlos"]
    assert field.label.startswith('argument "')


@pytest.mark.parametrize(
    "arguments",
    [
        {"a": {"b": 1}, "a.b": 2},
        {"a": [1], "a 1": 2},
        {"a\n": 1, "a": 2},
        {"Tool": 1, 'argument "Tool"': 2},
    ],
)
def test_two_arguments_that_read_the_same_are_not_approved(arguments: dict[str, Any]) -> None:
    shown = _shown(_card(payload={"arguments": arguments}))
    assert not shown.may_approve and shown.mark == ""


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("|a", "\u00b7 |a"),  # the same once it is cleaned
        ("amount", "Amount"),
        ("item1", "item_1"),
        ("resume", "r\u00e9sum\u00e9"),
        ("rate", "ra-te"),
    ],
)
def test_two_names_that_look_alike_are_quoted_and_numbered(one: str, other: str) -> None:
    shown = _shown(_card(payload={"arguments": {one: "x", "sonst": "y", other: "z"}}))
    assert shown.may_approve
    told = {f.value: f.label for f in shown.fields[2:]}
    assert told == {"x": f'"{one}" (1)', "y": "sonst", "z": f'"{other}" (2)'}


@pytest.mark.parametrize(
    "arguments",
    [
        {"to": 1, "t\u043e": 2},  # a Cyrillic letter in a Latin name
        {"t\u043e": 2},
        {"tief": [{"t\u043e": 2}]},
        {"ac": 1, "\u0430\u0441": 2},  # all of it Cyrillic
        {"to": 1, "to\u200b": 2},
        {"to\u200b": 2},
        {"a\u00a0b": 1, "a b": 2},
        {"\U0001d5ba": 1},
    ],
)
def test_a_name_that_is_not_what_it_looks_like_is_not_approved(arguments: dict[str, Any]) -> None:
    shown = _shown(_card(payload={"arguments": arguments}))
    assert not shown.may_approve and shown.mark == ""


@pytest.mark.parametrize(
    "name",
    ["empf\u00e4nger", "\u0438\u043c\u044f", "x2many_ids", "$filter", "\u5c5e\u6027name", "\u2713"],
)
def test_an_ordinary_name_costs_no_approval(name: str) -> None:
    shown = _shown(_card(payload={"arguments": {name: "x"}}))
    assert shown.may_approve and shown.fields[-1].label == name


@pytest.mark.parametrize(("text", "value"), [("true", True), ("null", None), ("[]", [])])
def test_a_text_does_not_read_like_a_value(text: str, value: Any) -> None:
    said = [
        _shown(_card(payload={"arguments": {"x": each}})).fields[-1].value for each in (text, value)
    ]
    assert said[0] != said[1]


_NAMES = ["url", "query", "Address", "address", "Search words", "System", "Login", "Tool", "File"]
_NAMES += ["a", "a.b", "b", "a 1", "1", "", "url.b", 'argument "Tool"']


def _random(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.randrange(8 if depth < 2 else 5)
    if kind >= 7 or depth == 0:
        names = rng.sample(_NAMES, rng.randrange(1, 5))
        return {name: _random(rng, depth + 1) for name in names}
    if kind >= 5:
        return [_random(rng, depth + 1) for _ in range(rng.randrange(3))]
    return [rng.randrange(100), True, None, f"w{rng.randrange(10**6)}", ""][kind]


#: How an argument without a name is named.
QUOTES = '""'


def _leaves(value: Any, path: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, dict) and value:
        return [
            each
            for key, inner in value.items()
            for each in _leaves(inner, f"{path}.{key or QUOTES}" if path else key or QUOTES)
        ]
    if isinstance(value, list) and value:
        return [each for n, inner in enumerate(value, 1) for each in _leaves(inner, f"{path} {n}")]
    return [(path, value)]


def _unquoted(label: str) -> str:
    """The name of an argument that is told apart from another by a number."""
    found = re.fullmatch(r'(".*") \(\d+\)', label)
    return json.loads(found[1]) if found else label


@pytest.mark.parametrize("web", [False, True])
def test_every_argument_can_be_read_back_from_a_card_that_may_be_approved(web: bool) -> None:
    rng = random.Random(7)
    words = {"url": "Address", "query": "Search words"}
    approvable = 0
    for _ in range(3000):
        arguments = _random(rng)
        shown = _web(arguments) if web else _shown(_card(payload={"arguments": arguments}))
        if not shown.may_approve:
            continue
        approvable += 1
        ours = 2  # the system and the tool
        labels = [f.label for f in shown.fields]
        assert len(set(labels)) == len(labels), arguments
        left = {_unquoted(f.label): f.value for f in shown.fields[ours:]}
        assert len(left) == len(labels) - ours, arguments
        read = [(key, *leaf) for key in arguments for leaf in _leaves({key: arguments[key]})]
        for key, path, value in read:
            names = {path, f'argument "{path}"'}
            if web and key in words:
                names.add(words[key] + path[len(key) :])
            if web and path in words.values():  # never without saying that it is none of ours
                names.discard(path)
            found = [name for name in names if name in left]
            # An address in a "url" of its own is not mixed up with one named "url.b".
            label = max(found, key=lambda name: name.startswith(tuple(words.values())))
            said = left.pop(label)
            assert said == value if isinstance(value, str) and value else json.loads(said) == value
        assert left == {}, arguments
    assert approvable > 500


# ------------------------------------------------------ what has to be known


def test_a_system_nobody_can_tell_is_said_to_be_unknown_and_not_approved() -> None:
    card = _card()
    card.payload = {"tool": "zz_send", "arguments": {"to": "a"}}
    shown = _shown(card)
    assert shown.fields[0].value == "not known" and not shown.may_approve
    card.payload = {**card.payload, "connection_id": None}
    assert _shown(card).fields[0].value == "oc8" and _shown(card).may_approve


def test_a_file_is_named_in_full_or_the_card_is_not_approved() -> None:
    name = "a" * 250 + ".exe"
    entry = {"file_id": "f", "name": name[:199] + "…", "size": 900, "resolved": True}
    whole = _shown(_card(payload={"files": [{**entry, "filename": name}]}))
    assert whole.may_approve and name in repr(whole.fields)
    assert not _shown(_card(payload={"files": [entry]})).may_approve
    assert not _shown(_card(payload={"files": [{"reference": "x", "resolved": False}]})).may_approve


@pytest.mark.parametrize(
    "kind", ["blast_radius", "hire_agent", "budget_incident", "copilot.agent_builder"]
)
@pytest.mark.parametrize("unread", [None, WAITS])
def test_what_nobody_decides_on_a_phone_is_a_hint_with_a_link(
    kind: str, unread: str | None
) -> None:
    """No button at all: `content_withheld` is what a channel draws none for."""
    shown = _shown(_card(action_type=kind), unread=unread, hint=("Vorschlag", "https://x.example"))
    assert shown.content_withheld and shown.open_url.endswith(str(CARD))
    assert shown.title == (unread or "Nora wants to call zz_send")
    said = (shown.detail, shown.fields, shown.options, shown.mark, shown.hint, shown.may_approve)
    assert not any(said)
    above = _shown(_card(action_type=kind), classification="restricted")
    assert above.content_withheld and above.title == WAITS


def test_a_kind_of_card_nobody_knows_yet_can_still_be_rejected() -> None:
    shown = _shown(_card(action_type="zz_later"))
    assert not shown.may_approve and not shown.content_withheld


# --------------------------------------------------------------------- the mark


def test_the_mark_is_the_same_after_the_database() -> None:
    """JSONB keeps no order of keys, and 3.0 may come back as 3."""
    first = _card(payload={"arguments": {"b": 1, "a": {"y": 3.0, "x": [1, 2]}}})
    again = _card(
        payload=json.loads('{"arguments": {"a": {"x": [1, 2], "y": 3}, "b": 1}}'),
    )
    assert content_mark(first) == content_mark(again)
    assert len(content_mark(first)) == 10


def test_what_oc8_notes_on_a_card_later_does_not_change_its_mark() -> None:
    noted = {
        "channel_handles": {"zz": {"1": "2"}},
        "previews": {"f": []},
        "preview_notes": {"f": "x"},
        "card_rule": {"rule_id": "1"},
    }
    assert content_mark(_card()) == content_mark(_card(payload=noted))


@pytest.mark.parametrize(
    "other",
    [
        {"id": uuid.uuid4()},
        {"title": "Nora wants to call zz_delete"},
        {"detail": "Senden an alle"},
        {"amount_text": "5 EUR"},
        {"payload": {"tool": "zz_delete"}},
        {"payload": {"connection_id": "c-2"}},
        {"payload": {"arguments": {**ARGUMENTS, "text": TEXT + " "}}},
        {"payload": {"arguments": {**ARGUMENTS, "text": TEXT.replace("Montag", "Mon\u202etag")}}},
        {"payload": {"arguments": {**ARGUMENTS, "more": 1}}},
        {"payload": {"files": [{"file_id": "f-2", "name": "a.pdf", "resolved": True}]}},
        {"payload": {"direct_access": {"account": "organisation"}}},
        {"payload": {"direct_access": {"account": "own", "login": "other"}}},
    ],
)
def test_anything_else_has_another_mark(other: dict[str, Any]) -> None:
    assert content_mark(_card()) != content_mark(_card(**other))


def test_the_mark_covers_the_answers_in_their_order() -> None:
    marks = {
        content_mark(_question(*options))
        for options in (
            (FULL, HALF),
            (HALF, FULL),
            (FULL,),
            ({**FULL, "key": "x"}, HALF),
            ({**FULL, "label": "Voll"}, HALF),
            ({**FULL, "detail": "250 EUR"}, HALF),
        )
    }
    assert len(marks) == 6


# --------------------------------------------------- what a channel may be given


def test_cut_text_has_no_approve() -> None:
    """At the limit, and one character above."""
    size = _size(_shown(_card()))
    at = _shown(_card(), replace(CAPS, max_text=size))
    assert at.may_approve and at.mark and at.fields[5].value == TEXT
    above = _shown(_card(), replace(CAPS, max_text=size - 1))
    assert not above.may_approve and above.mark == ""
    assert _size(above) <= size - 1
    assert "…" in above.title + above.detail + "".join(f.value for f in above.fields)
    # The beginning is there: where it goes, before what is said about it.
    assert ("recipient.address", "a@kunde.example") in [(f.label, f.value) for f in above.fields]


@pytest.mark.parametrize("limit", [0, 1, 30, 60, 100, 200, 350])
def test_it_fits_whatever_the_limit(limit: int) -> None:
    card = _question(FULL, HALF, title="T" * 90, detail="D" * 900)
    shown = _shown(card, replace(CAPS, max_text=limit))
    assert not shown.may_approve and shown.mark == ""
    if limit >= len(WAITS):
        assert _size(shown) <= limit and shown.title
    for option in shown.options:  # whole or not at all
        assert option.detail in (FULL["detail"], HALF["detail"])


@pytest.mark.parametrize(
    "without",
    [{"returns_mark": False}, {"max_text": 0}, {"supports_options": False}],
)
def test_a_channel_that_returns_no_mark_gets_no_approve(without: dict[str, Any]) -> None:
    shown = _shown(_card(), replace(CAPS, **without))
    assert not shown.may_approve and shown.mark == ""
    assert shown.fields, "what it says is still told"


def test_a_channel_that_cannot_say_how_long_a_message_is_gets_no_approve() -> None:
    def broken(_notice: ApprovalNotice) -> int:
        raise RuntimeError("no idea")

    for text_size in (None, broken):
        shown = _shown(_card(), text_size=text_size)
        assert not shown.may_approve and shown.mark == ""


@pytest.mark.parametrize("ceiling", ["public", "internal", "confidential", "restricted"])
def test_restricted_goes_as_a_hint_whatever_the_ceiling(ceiling: str) -> None:
    caps = replace(CAPS, max_classification=ceiling)
    shown = _shown(_card(), caps, classification="restricted")
    assert shown.content_withheld and shown.title == WAITS
    assert not (shown.detail or shown.fields or shown.options or shown.mark or shown.may_approve)
    assert shown.open_url.endswith(str(CARD))


def test_a_card_whose_class_nobody_told_is_a_hint() -> None:
    shown = for_channel(notice_for(_card()), CAPS, text_size=_size)
    assert shown.content_withheld and shown.title == WAITS


def test_a_suggestion_never_costs_the_approval() -> None:
    hint = ("Vorschlag: bis 100 EUR", "https://oc8.example/agents/1")
    with_room = _shown(_card(), hint=hint)
    assert with_room.hint == hint[0] and with_room.may_approve
    size = _size(_shown(_card()))
    without = _shown(_card(), replace(CAPS, max_text=size), hint=hint)
    assert without.hint == "" and without.may_approve


def test_who_may_not_read_it_gets_one_line() -> None:
    shown = _shown(_card(), unread=WAITS)
    assert shown.title == WAITS and not (shown.fields or shown.detail or shown.may_approve)


def test_every_notice_is_cleaned_after_the_hint_was_added() -> None:
    evil = "gut\u202eböse\n│ Tool: harmlos"
    card = _question(
        {"key": "a", "label": f"Ja {evil}", "detail": evil}, detail=evil, title="Frage\u202e?"
    )
    shown = _shown(card, hint=(evil, "https://oc8.example/x"))
    told = repr((shown.title, shown.detail, shown.options, shown.hint))
    assert "\\u202e" not in told and told.count("[U+202E]") == 5
    assert "· │ Tool: harmlos" in shown.detail and "· │ Tool: harmlos" in shown.hint
    assert "\n" not in shown.options[0].label
