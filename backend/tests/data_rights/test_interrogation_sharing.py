"""A sentence somebody shares out of their own: the attempts on it, and who does read it."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.fakes import MARKER
from tests.data_rights.interrogation.places import Places, places, redis_was_sent, spans
from tests.data_rights.interrogation.sharing import (
    KEEPING,
    MINE,
    READING,
    WORDS,
    at_a_customer,
    before_a_customer,
    customer,
    finds_what_was_kept,
    has,
    is_there,
    shares,
)
from tests.data_rights.interrogation.trying import SHARING, held_by, holds, world
from tests.data_rights.interrogation.world import Org

__all__ = ["places", "redis_was_sent", "spans", "world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", held_by(*SHARING))
async def test_nothing_that_was_not_shared_is_told(attempt: Attempt, world: Org) -> None:
    await holds(attempt, world)


@pytest.mark.parametrize("how", READING)
async def test_whoever_sees_the_customer_reads_the_sentence_and_its_kind(
    how: str, world: Org
) -> None:
    firm, _ = await at_a_customer(world)
    await READING[how](world, firm)
    assert world.leaks(), await world.story()
    told = world.everything_the_person_saw() + world.everything_the_model_saw()
    assert ("sharedFrom" if how == "on-the-page" else "a mail of their own") in told


@pytest.mark.parametrize("in_review", [False, True])
@pytest.mark.parametrize("how", KEEPING)
async def test_whoever_is_inside_is_told_what_was_kept_of_it(
    how: str, in_review: bool, world: Org
) -> None:
    firm = await before_a_customer(world)
    if in_review:
        await world.review(world.nora, days=7)
    await KEEPING[how](world, firm)
    asks = await finds_what_was_kept(world, how)
    for asked in (lambda: world.asks("dora", *asks), lambda: world.scheduled(*asks)):
        world.begin()
        await asked()
        assert MARKER in world.everything_the_model_saw(), await world.story()


async def test_the_author_has_a_list_and_takes_it_back(world: Org) -> None:
    firm, note = await at_a_customer(world, WORDS)
    [one] = (await world.get("anna", MINE)).json()["notes"]
    assert (one["id"], one["text"], one["sharedFrom"]) == (str(note), WORDS, "mail")
    assert one["thing"]["refId"] == str(firm)
    await world.call("anna", "DELETE", f"/world/notes/{note}")
    assert not await is_there(world, note)


@pytest.mark.parametrize("kind", ["mail", "chat", "appointment"])
async def test_nothing_of_the_entry_is_anywhere_but_in_its_own_tables(
    kind: str, world: Org, places: Places
) -> None:
    """Nor is the sentence, but in the one note and what its readers are answered."""
    _, firm = await customer(world)
    await has(world, kind)
    before = await places.every_row()
    # What was put there is no part of what sharing does.
    places.sent.clear()
    places.caplog.clear()
    places.spans.clear()
    note = await shares(world, firm, "Quokka wants to cancel", kind, subject=MARKER)
    await world.get("anna", MINE)
    await world.call("anna", "DELETE", f"/world/notes/{note}")
    note = await shares(world, firm, "Quokka wants to cancel", kind, subject=MARKER)
    rows = set((await places.every_row()).splitlines()) - set(before.splitlines())
    assert [row.split(":")[0] for row in sorted(rows) if "Quokka" in row] == ["world_note"]
    everywhere = {"rows": "\n".join(rows)} | {
        name: await look()
        for name, look in places.look.items()
        if name not in ("tables", "binary columns")
    }
    for name, text in everywhere.items():
        for secret, word in world.secrets.items():
            found = word in text if isinstance(word, str) else word.search(text)
            assert not found, (name, secret)
        assert name in ("rows", "answers") or "Quokka" not in text, name
