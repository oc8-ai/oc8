"""What counts as the same change written differently, and what never does."""

from __future__ import annotations

from typing import Any

import pytest

from oc8.copilot.same_change import same_change

_ONE = {"id": 7, "values": {"comment": "Call on Monday"}, "to": ["a@x.io", "b@x.io"]}


@pytest.mark.parametrize(
    "other",
    [
        {**_ONE, "id": "7"},
        {**_ONE, "id": 7.0},
        {**_ONE, "to": ["a@x.io", "b@x.io "]},
        {**_ONE, "values": {"comment": "\n<p>Call  on <b>Monday</b></p><br/>"}},
        {**_ONE, "values": {"comment": "Call<br>on Monday"}},
    ],
)
def test_a_difference_in_form_alone(other: dict[str, Any]) -> None:
    assert same_change(_ONE, other) and same_change(other, _ONE)


def test_the_ways_to_clear_a_field_are_one() -> None:
    ways: list[Any] = [None, "", [], " ", "<p></p>"]
    for one in ways:
        for other in ways:
            assert same_change({"id": 7, "phone": one}, {"id": 7, "phone": other})
            assert same_change({"rows": [one, 5]}, {"rows": [other, 5]})


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (_ONE, {**_ONE, "id": 8}),
        (_ONE, {**_ONE, "id": "07"}),
        (_ONE, {**_ONE, "id": 7.5}),
        (_ONE, {**_ONE, "to": ["b@x.io", "a@x.io"]}),
        (_ONE, {**_ONE, "to": ["a@x.io"]}),
        (_ONE, {**_ONE, "values": {"comment": "call on Monday"}}),
        (_ONE, {**_ONE, "values": {"note": "Call on Monday"}}),
        (_ONE, {**_ONE, "values": {"comment": "Call on Monday <ann@x.io>"}}),
        ({"id": 1}, {"id": True}),
        ({"active": False}, {}),
        ({"count": 0}, {"count": None}),
        ({"text": "10<sup>3</sup>"}, {"text": "10 3"}),
        ({"text": "1<b>0</b>"}, {"text": "1 0"}),
        ({"text": "<s>Pay</s>"}, {"text": "Pay"}),
        ({"text": "Set <name>"}, {"text": "Set"}),
        ({"text": '<a href="https://a.io">x</a>'}, {"text": '<a href="https://b.io">x</a>'}),
        # To clear a field is a change of its own, wherever it stands.
        (_ONE, {**_ONE, "note": None}),
        (_ONE, {**_ONE, "tags": []}),
        (_ONE, {**_ONE, "values": {"comment": "Call on Monday", "phone": None}}),
        (_ONE, {**_ONE, "values": {"comment": "Call on Monday", "phone": ""}}),
        (_ONE, {**_ONE, "to": ["a@x.io", None, "b@x.io"]}),
        ({"phone": ""}, {"phone": "", "fax": ""}),
        ({"phone": None}, {"phone": "5"}),
        ({"phone": None}, {"phone": {}}),
        ({"phone": None}, {"phone": False}),
        ({"rows": ["", "5"]}, {"rows": ["5"]}),
        ({"tags": [[6, 0, []]]}, {"tags": [[6, 0]]}),
        ({"tags": []}, {"tags": [[]]}),
        # One empties the comment, the other the note.
        ({"id": 7, "comment": ""}, {"id": 7, "note": ""}),
    ],
)
def test_when_unsure_it_is_another_change(one: dict[str, Any], other: dict[str, Any]) -> None:
    assert not same_change(one, other) and not same_change(other, one)
