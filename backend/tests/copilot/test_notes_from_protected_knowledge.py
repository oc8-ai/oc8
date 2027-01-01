"""A note that would mark the turn is not put into it by itself: one would keep every answer
of the person's one conversation with Oscar from their messenger."""

from __future__ import annotations

from typing import Any

import pytest

from oc8 import models as m
from oc8.channels.replies import classification_of
from oc8.data_rights.touched import (
    AREAS_KEY,
    CONFIDENTIAL_KNOWLEDGE,
    READ_BY_KEY,
    RESTRICTED_KNOWLEDGE,
    adds_to,
    entries_of,
    read_by,
)
from oc8.memory.router import LOCAL_ONLY_KEY, NOTE_KINDS
from tests.copilot.test_better_notes import Desk, _embedder, desk  # noqa: F401

pytestmark = pytest.mark.asyncio

NOT_SHOWN = "not shown here"
#: What only she may see, so she may be told of it.
HER_MAIL = "m365:member:{}"


def _marked(*entries: str, **more: Any) -> dict[str, Any]:
    return {"metadata": {AREAS_KEY: list(entries or [CONFIDENTIAL_KNOWLEDGE]), **more}}


def _count(told: str) -> int:
    if NOT_SHOWN not in told:
        return 0
    return int(told.split(f"{NOT_SHOWN}\n", 1)[1].split(",", 1)[0])


async def _by(desk: Desk, door: str) -> None:  # noqa: F811
    """Lisa's turn comes from there."""
    if door == "messenger":
        context = {k: v for k, v in desk.run.context.items() if k != "originating_operator"}
        desk.run.context = context | {
            "door": door,
            "for_person": desk.lisa.subject,
            "chat_channel": "zz_unknown",
            "chat_channel_external_id": "1",
        }
        await desk.db.flush()


@pytest.mark.parametrize("door", ["web", "messenger"])
@pytest.mark.parametrize("kind", NOTE_KINDS)
@pytest.mark.parametrize("entry", [CONFIDENTIAL_KNOWLEDGE, RESTRICTED_KNOWLEDGE, HER_MAIL])
async def test_a_turn_beside_a_marked_note_stays_unmarked(
    desk: Desk,  # noqa: F811
    kind: str,
    entry: str,
    door: str,
) -> None:
    await _by(desk, door)
    entry = entry.format(desk.lisa.member_id)
    await desk.note("Heron budget is 4,200", title="Heron", kind=kind, **_marked(entry))
    await desk.note("Lisa likes sailing", kind="always")
    told = await desk.told("Good morning")
    assert "Heron" not in told and "4,200" not in told
    assert "sailing" in told
    assert _count(told) == 1 and "search_memory" in told
    assert not entries_of(desk.run.context)
    assert await classification_of(desk.db, desk.run) == "internal"


@pytest.mark.parametrize("door", ["web", "messenger"])
@pytest.mark.parametrize("kind", NOTE_KINDS)
@pytest.mark.parametrize("how", ["recall", "search"])
async def test_what_reads_a_marked_note_is_marked(
    desk: Desk,  # noqa: F811
    kind: str,
    how: str,
    door: str,
) -> None:
    await _by(desk, door)
    await desk.note("heron budget is 4,200", kind=kind, **_marked())
    if how == "recall":
        told = await desk.told("what is the heron budget")
        assert _count(told) == 0, "it is shown"
    else:
        told = await desk.tool("search_memory", query="money")
    assert "4,200" in told
    assert entries_of(desk.run.context) == {CONFIDENTIAL_KNOWLEDGE}
    assert await classification_of(desk.db, desk.run) == "confidential"


async def test_one_that_is_recalled_brings_no_other(desk: Desk) -> None:  # noqa: F811
    """What counts is what the turn has without any note."""
    await desk.note("heron budget is 4,200", **_marked())
    await desk.note("Osprey is late", kind="always", **_marked())
    told = await desk.told("what is the heron budget")
    assert "4,200" in told and "Osprey" not in told
    assert _count(told) == 1


async def test_a_turn_that_holds_the_marks_already_has_the_note(desk: Desk) -> None:  # noqa: F811
    await desk.note("Osprey is late", kind="always", **_marked())
    await desk.note("Heron budget is 4,200", title="Heron", **_marked())
    await desk.note("Plans of the board", **_marked(RESTRICTED_KNOWLEDGE))
    desk.run = await desk.new_run(**{AREAS_KEY: [CONFIDENTIAL_KNOWLEDGE]})
    told = await desk.told("Good morning")
    assert "Osprey is late" in told and "Heron" in told and "Plans" not in told
    assert _count(told) == 1
    assert entries_of(desk.run.context) == {CONFIDENTIAL_KNOWLEDGE}


async def test_another_reader_is_more_too(desk: Desk) -> None:  # noqa: F811
    """A release is about who read it, so a run takes that over as well."""
    entry = "odoo:sales"
    mine = {AREAS_KEY: [entry], READ_BY_KEY: sorted(read_by(desk.oscar.id, [entry]))}
    assert not adds_to(mine, [entry], readers=mine[READ_BY_KEY])
    assert adds_to(mine, [entry]), "nobody knows who read it"
    assert adds_to(mine, [entry], readers=read_by(desk.tenant, [entry]))
    assert not adds_to(mine, [])
    assert adds_to(mine, [entry], readers=mine[READ_BY_KEY], unasked=True)


@pytest.mark.parametrize("labelled", [False, True])
async def test_an_old_note_counts_as_what_labelled_knowledge_there_is(
    desk: Desk,  # noqa: F811
    labelled: bool,
) -> None:
    """Its run is from before runs said what they read of it."""
    if labelled:
        desk.db.add(
            m.KnowledgeBase(
                tenant_id=desk.tenant,
                name="Plans",
                classification="confidential",
                embedding_model="nomic-embed-text",
            )
        )
    old = await desk.new_run(says_knowledge=None)
    await desk.note("Heron budget is 4,200", source_run_id=old.id)
    await desk.note("Lisa likes sailing", origin="manual", source_run_id=None)
    told = await desk.told("Good morning")
    assert "sailing" in told, "she wrote it herself"
    assert ("Heron" in told) is not labelled
    assert _count(told) == int(labelled)
    assert not entries_of(desk.run.context)


async def test_a_note_nobody_knows_the_origin_of_is_left_out(desk: Desk) -> None:  # noqa: F811
    await desk.note("Heron budget is 4,200", source_run_id=None)
    told = await desk.told("Good morning")
    assert "Heron" not in told and _count(told) == 1
    assert not entries_of(desk.run.context)


async def test_what_is_not_counted(desk: Desk) -> None:  # noqa: F811
    """Neither a colleague's, nor one this model must not get."""
    await desk.note("Max is looking for a new job", of=desk.max, **_marked())
    await desk.note("Heron", **_marked(**{LOCAL_ONLY_KEY: True}))
    told = await desk.told("Good morning")
    assert _count(told) == 0
    assert _count(await desk.told("Good morning", locality="local")) == 1


async def test_notes_left_out_take_no_place_among_the_titles(desk: Desk) -> None:  # noqa: F811
    for i in range(3):
        await desk.note(f"Secret{i}", **_marked())
    for i in range(50):
        await desk.note(f"Nr{i:02d}x")
    for i in range(3):
        await desk.note(f"Hidden{i}", **_marked())
    told = await desk.told("Good morning")
    assert all(f"Nr{i:02d}x" in told for i in range(50))
    assert "Secret" not in told and "Hidden" not in told
    assert _count(told) == 6


async def test_a_marked_lesson_has_to_be_as_close_as_a_note(desk: Desk) -> None:  # noqa: F811
    """Five far ones take no place of a lesson without marks either."""
    for i in range(6):
        await desk.note(f"budget heron{i}", origin="learned", **_marked())
    await desk.note("budget goes first", origin="learned")
    told = await desk.told("show me the budget")
    assert "budget goes first" in told
    assert "heron" not in told and _count(told) == 6
    assert not entries_of(desk.run.context)
    assert "heron3" in await desk.told("budget heron3")
    assert CONFIDENTIAL_KNOWLEDGE in entries_of(desk.run.context)
