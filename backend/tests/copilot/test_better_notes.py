"""Oscar's notes about a person: always present or looked up, with a title and an end, and
none is overwritten unseen."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
import zlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.data_rights.touched import (
    AREAS_KEY,
    CONFIDENTIAL_KNOWLEDGE,
    KNOWLEDGE_MARKS,
    RESTRICTED_KNOWLEDGE,
    SAYS_KNOWLEDGE_KEY,
    entries_of,
)
from oc8.memory.router import LOCAL_ONLY_KEY, MemoryWriteError, write_memory
from oc8.models.knowledge import EMBED_DIM
from tests.conftest import AppSessionFactory
from tests.copilot.helpers import Seat, copilot_seat
from tests.factories import with_person_id

pytestmark = pytest.mark.asyncio

PAST = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
SECRET = "password: Xk9#mQ2vLp8w"


class _Words:
    """Texts are as similar as the words they share."""

    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        vector = [0.0] * EMBED_DIM
        for word in text.lower().split():
            vector[zlib.crc32(word.strip(".,:").encode()) % EMBED_DIM] += 1.0
        return vector


@pytest.fixture(autouse=True)
def _embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.memory.router.get_model_router", lambda: _Words())


@dataclass
class Desk:
    """Lisa in her own chat with Oscar, and Max who works there too."""

    db: AsyncSession
    tenant: uuid.UUID
    oscar: m.Agent
    lisa: Seat
    max: Seat
    run: m.AgentRun

    async def says(self, text: str, after: str | None = None, **context: Any) -> m.AgentRun:
        """Lisa's next turn, `after` what Oscar answered before it."""
        from oc8.chat.tree import append_person_write

        session = await self.db.get_one(m.ChatSession, self.lisa.session_id)
        if after is not None:
            answer = m.ChatMessage(
                tenant_id=self.tenant, session_id=session.id, role="assistant", content=after
            )
            await append_person_write(self.db, session=session, message=answer)
        message = m.ChatMessage(
            tenant_id=self.tenant,
            session_id=self.lisa.session_id,
            role="user",
            content=text,
            author_member_id=self.lisa.member_id,
        )
        await append_person_write(self.db, session=session, message=message)
        self.run = await self.new_run(reply_to_message_id=str(message.id), **context)
        return self.run

    async def new_run(self, **context: Any) -> m.AgentRun:
        run = m.AgentRun(
            tenant_id=self.tenant,
            agent_id=self.oscar.id,
            source="chat",
            state="running",
            task_id=self.lisa.task_id,
            context=await with_person_id(
                self.db,
                self.tenant,
                {
                    "chat_session_id": str(self.lisa.session_id),
                    "door": "web",
                    "originating_operator": self.lisa.subject,
                    SAYS_KNOWLEDGE_KEY: True,
                    **context,
                },
            ),
        )
        self.db.add(run)
        await self.db.flush()
        return run

    async def tool(self, name: str, **arguments: Any) -> str:
        from oc8.agent.control_tools import execute_control_tool
        from oc8.authz.pdp import Decision, Effect
        from oc8.modelrouter import ToolCall

        out = await execute_control_tool(
            self.db,
            tenant_id=self.tenant,
            agent=self.oscar,
            task=await self.db.get_one(m.Task, self.lisa.task_id),
            tc=ToolCall(id="1", name=name, arguments=arguments),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=self.run.id,
            pinned=None,
        )
        assert out is not None
        return out.output

    async def write(self, content: str, **arguments: Any) -> str:
        return await self.tool("memory_write", tier="agent", content=content, **arguments)

    async def note(self, content: str, *, of: Seat | None = None, **fields: Any) -> m.MemoryRecord:
        """A note that is there already."""
        origin = fields.pop("origin", "agent")
        metadata = fields.pop("metadata", {})
        note = await write_memory(
            self.db,
            tenant_id=self.tenant,
            agent=self.oscar,
            tier="agent",
            content=content,
            member_id=(of or self.lisa).member_id,
            origin=origin,
            source_run_id=fields.pop("source_run_id", self.run.id),
        )
        note.record_metadata = {**note.record_metadata, **metadata}
        for name, value in fields.items():
            setattr(note, name, value)
        await self.db.flush()
        return note

    async def notes(self, **kw: Any) -> list[m.MemoryRecord]:
        from oc8.copilot.notes import list_notes

        return [
            note
            for note in await list_notes(
                self.db,
                tenant_id=self.tenant,
                member_id=self.lisa.member_id,
                assistant_id=self.oscar.id,
            )
            if note.archived_at is None
        ]

    async def told(self, task: str = "hello", locality: str = "eu") -> str:
        """Everything a turn of Lisa's starts with."""
        from oc8.agent.harness.caps import ModelCaps
        from oc8.agent.preamble import build_run_preamble

        made = await build_run_preamble(
            self.db,
            agent=self.oscar,
            tenant_id=self.tenant,
            task_text=task,
            frame={},
            model_locality=locality,
            caps=ModelCaps(),
            max_steps=10,
            task=await self.db.get_one(m.Task, self.lisa.task_id),
            run_id=self.run.id,
        )
        return "\n".join(str(message.content) for message in made.messages)


@pytest.fixture
async def desk(app_session: AppSessionFactory) -> AsyncIterator[Desk]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        # What he notes on a local model only a local one is told.
        db.add(m.ModelConfig(tenant_id=tenant, provider="anthropic", model="x", locality="cloud"))
        await db.flush()
        oscar = await get_or_create_assistant(db, tenant_id=tenant)
        lisa = await copilot_seat(db, tenant, "lisa@example.com")
        max_ = await copilot_seat(db, tenant, "max@example.com")
        made = Desk(db, tenant, oscar, lisa, max_, None)  # type: ignore[arg-type]
        await made.says("hello")
        yield made


# ------------------------------------------------------------------ the end


async def test_an_expired_note_reaches_no_model(desk: Desk) -> None:
    from oc8.copilot.notes import similar_notes
    from oc8.data_rights.asker import AUTOMATIC
    from oc8.learning.reconcile import similar_records
    from oc8.memory.router import learned_lessons_for

    texts = {
        "always": "zebra holiday runs until friday",
        "lookup": "giraffe holiday runs until friday",
        "learned": "camel holiday runs until friday",
    }
    kept = {
        "always": await desk.note(texts["always"], kind="always"),
        "lookup": await desk.note(texts["lookup"]),
        "learned": await desk.note(texts["learned"], origin="learned"),
    }
    animals = ("zebra", "giraffe", "camel")

    async def reaches() -> dict[str, str]:
        store = await desk.db.get_one(m.MemoryStore, kept["always"].store_id)
        wanted = "holiday runs until friday"
        embedding = await _Words().embed(wanted)
        found: dict[str, Any] = {
            "preamble": await desk.told(wanted),
            "search": await desk.tool("search_memory", query=wanted),
            "similar": await similar_notes(
                desk.db, member_id=desk.lisa.member_id, embedding=embedding
            ),
            "lessons": await learned_lessons_for(
                desk.db,
                agent=desk.oscar,
                member_id=desk.lisa.member_id,
                task_text=wanted,
                asker=AUTOMATIC,
            ),
            "learning": await similar_records(
                desk.db,
                store=store,
                agent=desk.oscar,
                member_id=desk.lisa.member_id,
                text=wanted,
            ),
        }
        return {
            where: what if isinstance(what, str) else " ".join(note.content for note in what)
            for where, what in found.items()
        }

    before = await reaches()
    for where, what in before.items():
        assert any(animal in what for animal in animals), where
    assert all(animal in before["preamble"] for animal in animals)

    # Within one transaction, as a run is: its clock does not stand still.
    clock = await desk.db.scalar(select(func.clock_timestamp()))
    assert clock is not None
    soon = clock + dt.timedelta(seconds=0.5)
    for note in kept.values():
        note.expires_at = soon
    await desk.db.flush()
    assert "giraffe" in await desk.tool("search_memory", query="giraffe holiday")
    await asyncio.sleep(0.8)
    for where, what in (await reaches()).items():
        assert not any(animal in what for animal in animals), where
    assert len(await desk.notes()) == 3, "the person still sees them"


async def test_an_end_is_a_day_there_or_a_moment_and_never_past(desk: Desk) -> None:
    org = m.Organization(
        id=desk.tenant, slug=str(desk.tenant), name="Acme", timezone="Europe/Berlin"
    )
    desk.db.add(org)
    await desk.db.flush()
    assert "memory recorded" in await desk.write("On holiday", expires_at="2999-07-01")
    (note,) = await desk.notes()
    # The whole of that day, where the organisation is.
    assert note.expires_at == dt.datetime(2999, 7, 1, 22, tzinfo=dt.UTC)
    for wrong in ("2020-01-01", "friday", "2020-01-01T10:00:00+00:00"):
        assert (await desk.write("Something else", expires_at=wrong)).startswith("ERROR:")
    assert len(await desk.notes()) == 1


# ---------------------------------------------------- always, or by its title


async def test_always_notes_are_whole_and_others_titles_only(desk: Desk) -> None:
    long = "First line about tea\n" + "and the kettle " * 40 + "END"
    await desk.note(long, kind="always")
    await desk.note("Project Heron\nThe budget is 4,200 euros")
    await desk.note("The supplier is slow in spring", title="Supplier")
    told = await desk.told("What is the budget of project heron")
    assert " ".join(long.split()) in told
    assert "Project Heron" in told and "4,200" not in told
    assert "Supplier" in told and "slow in spring" not in told
    found = await desk.tool("search_memory", query="project heron budget")
    assert "4,200" in found


async def test_titles_are_cut_at_eighty_and_fifty_are_shown_newest_use_first(desk: Desk) -> None:
    now = dt.datetime.now(dt.UTC)
    for i in range(53):
        await desk.note(f"Nr{i:02d}x " + "w" * 100, last_used_at=now - dt.timedelta(hours=i))
    told = await desk.told()
    shown = [i for i in range(53) if f"Nr{i:02d}x" in told]
    assert shown == list(range(50))
    assert told.index("Nr00x") < told.index("Nr49x")
    assert "w" * 73 in told and "w" * 74 not in told


async def test_a_colleagues_turn_and_a_colleagues_notes_stay_apart(desk: Desk) -> None:
    await desk.note("Max is looking for a new job", of=desk.max, kind="always")
    await desk.note("Max likes golf", of=desk.max)
    told = await desk.told()
    assert "new job" not in told and "golf" not in told
    await desk.note("Lisa likes sailing", kind="always")
    desk.run = await desk.new_run(originating_operator=desk.max.subject)
    assert "sailing" not in await desk.told()


async def test_a_note_for_a_local_model_is_not_even_a_title_elsewhere(desk: Desk) -> None:
    secretly: dict[str, Any] = {"metadata": {LOCAL_ONLY_KEY: True}}
    await desk.note("Heron budget", **secretly)
    await desk.note("Osprey budget", kind="always", **secretly)
    told = await desk.told()
    assert "Heron" not in told and "Osprey" not in told
    told = await desk.told(locality="local")
    assert "Heron" in told and "Osprey" in told


# ------------------------------------------------------------------ the cap


@pytest.mark.parametrize("full", ["by number", "by length"])
async def test_the_cap_refuses_and_drops_nothing(desk: Desk, full: str) -> None:
    held = [f"rule{i}" for i in range(20)] if full == "by number" else ["a" * 1000, "b" * 999]
    for content in held:
        assert "memory recorded" in await desk.write(content, kind="always")
    refused = await desk.write("cc", kind="always")
    assert refused.startswith("ERROR:")
    notes = await desk.notes()
    assert {note.content for note in notes} == set(held)
    # So that he can merge: which there are, by their ids.
    assert all(str(note.id) in refused for note in notes)
    assert "memory recorded" in await desk.write("cc", kind="lookup")
    # Two into one makes room.
    both = [str(note.id) for note in notes[:2]]
    assert "memory recorded" in await desk.write("both", kind="always", replaces=both)
    assert "memory recorded" in await desk.write("cc again", kind="always")


async def test_twenty_notes_of_two_thousand_characters_fit(desk: Desk) -> None:
    for i in range(20):
        assert "memory recorded" in await desk.write(
            chr(97 + i) * 100, kind="always", keep_both=True
        )
    told = await desk.told()
    assert all(chr(97 + i) * 100 in told for i in range(20))


# ------------------------------------------------- similar ones, and replacing


async def test_a_similar_note_is_shown_before_saving(desk: Desk) -> None:
    first = await desk.note("Lisa prefers updates in the morning")
    await desk.note("The office is closed in august")
    near = "Lisa prefers updates in the evening"
    shown = await desk.write(near)
    assert str(first.id) in shown and "in the morning" in shown
    assert "closed in august" not in shown
    assert len(await desk.notes()) == 2, "nothing is saved yet"

    assert "memory recorded" in await desk.write(near, keep_both=True)
    assert len(await desk.notes()) == 3
    assert "memory recorded" in await desk.write(
        "Lisa prefers updates at noon", replaces=str(first.id), title="Updates"
    )
    now = {note.content for note in await desk.notes()}
    assert "Lisa prefers updates at noon" in now
    assert "Lisa prefers updates in the morning" not in now
    await desk.db.refresh(first)
    assert first.archived_at is not None, "kept, to be brought back"


async def test_the_similar_ones_shown_are_content_of_the_notes(desk: Desk) -> None:
    await desk.note(
        "Lisa prefers updates in the morning",
        metadata={AREAS_KEY: [RESTRICTED_KNOWLEDGE]},
    )
    assert "in the morning" in await desk.write("Lisa prefers updates in the evening")
    assert RESTRICTED_KNOWLEDGE in entries_of(desk.run.context)
    await desk.write("Lisa prefers updates in the evening", keep_both=True)
    saved = next(n for n in await desk.notes() if "evening" in n.content)
    assert RESTRICTED_KNOWLEDGE in entries_of(saved.record_metadata)


async def test_what_replaces_a_note_is_as_sensitive_as_that(desk: Desk) -> None:
    held = [
        await desk.note("Heron one", metadata={AREAS_KEY: [CONFIDENTIAL_KNOWLEDGE]}),
        await desk.note("Osprey two", metadata={AREAS_KEY: [RESTRICTED_KNOWLEDGE]}),
        await desk.note("Kite three", metadata={LOCAL_ONLY_KEY: True}),
    ]
    from oc8.copilot.notes import save_note

    saved = await save_note(
        desk.db,
        agent=desk.oscar,
        member_id=desk.lisa.member_id,
        content="All of them",
        replaces=[note.id for note in held],
    )
    assert entries_of(saved.record_metadata) >= KNOWLEDGE_MARKS
    assert saved.record_metadata[LOCAL_ONLY_KEY] is True


@pytest.mark.parametrize(
    "of", ["a colleague", "nobody", "no id", "expired", "archived", "a local model", "a proposal"]
)
async def test_replaces_cannot_name_a_colleagues_note(desk: Desk, of: str) -> None:
    """Nor any other that he is not shown. All answer alike."""
    fields: dict[str, dict[str, Any]] = {
        "a colleague": {"of": desk.max},
        "expired": {"expires_at": PAST},
        "archived": {"archived_at": PAST},
        "a local model": {"metadata": {LOCAL_ONLY_KEY: True}},
        "a proposal": {"status": "pending"},
    }
    of_it = fields.get(of, {})
    marked = {AREAS_KEY: [RESTRICTED_KNOWLEDGE], **of_it.get("metadata", {})}
    there = await desk.note("Max is looking for a new job", **{**of_it, "metadata": marked})
    named = {"nobody": str(uuid.uuid4()), "no id": "the job one"}.get(of, str(there.id))
    answer = await desk.write("Nothing", replaces=named)
    assert answer == "ERROR: there is no note of this person's with that id"
    await desk.db.refresh(there)
    assert there.content == "Max is looking for a new job"
    assert there.archived_at == fields.get(of, {}).get("archived_at")
    assert not any(note.content == "Nothing" for note in await desk.notes())
    # By its marks he would learn that there is one, and what it is from.
    assert not entries_of(desk.run.context)


# --------------------------------------------------- what the person wrote


async def _reworded(desk: Desk, content: str) -> m.MemoryRecord:
    from oc8.learning.proposals import edit_record

    note = await desk.note("Something Oscar wrote", source_run_id=None)
    return await edit_record(
        desk.db, agent=desk.oscar, record=note, content=content, member_id=desk.lisa.member_id
    )


@pytest.mark.parametrize("how", ["wrote", "reworded", "reworded lesson"])
async def test_what_the_person_wrote_is_not_overwritten(desk: Desk, how: str) -> None:
    from oc8.learning.reconcile import EDITED_BY_KEY

    old = "Send me updates in the morning"
    new = "Send me updates in the evening"
    if how == "wrote":
        theirs = await desk.note(old, origin="manual", source_run_id=None)
    elif how == "reworded":
        theirs = await _reworded(desk, old)
    else:
        theirs = await desk.note(old, origin="learned", metadata={EDITED_BY_KEY: "x"})
    of = str(theirs.id)

    async def refused() -> None:
        answer = await desk.write(new, replaces=of)
        assert answer.startswith("ERROR:") and new in answer, "he is to propose this wording"
        await desk.db.refresh(theirs)
        assert theirs.archived_at is None and theirs.content == old

    await refused()
    await desk.says("Change my note: " + new)
    await refused()
    # Not a yes to this wording, nor one to something said long before.
    await desk.says("yes", after="Shall I change it to: Send no updates?")
    await refused()
    proposed = f'I would replace "{old}" with:\n> **{new}**\n\nIs that right?'
    await desk.says("yes", after=proposed)
    await desk.says("What is the weather?", after="Done.")
    await refused()

    await desk.says("yes", after=proposed)
    assert "memory recorded" in await desk.write(new, replaces=of)
    (left,) = await desk.notes()
    assert left.content == new and left.origin == "manual", "agreed word for word: theirs"
    await desk.db.refresh(theirs)
    assert theirs.archived_at is not None


async def test_a_long_note_may_be_quoted_in_full(desk: Desk) -> None:
    old = "Send me updates " + "about the project " * 8
    theirs = await desk.note(old, origin="manual", source_run_id=None)
    await desk.says("yes", after=f'Instead of:\n\n{old}\n\nI would write: "Send none"')
    assert "memory recorded" in await desk.write("Send none", replaces=str(theirs.id))


async def test_a_yes_covers_the_title_and_the_end_too(desk: Desk) -> None:
    old, new = "Send me updates in the morning", "Send me updates in the evening"
    theirs = await desk.note(old, origin="manual", source_run_id=None)
    await desk.says("yes", after=f"{old}\n\n{new}")
    change = {"replaces": str(theirs.id)}
    assert (await desk.write(new, title="Reports", **change)).startswith("ERROR:")
    assert (await desk.write(new, expires_at="2999-01-01", **change)).startswith("ERROR:")
    assert (await desk.write(new, kind="always", **change)).startswith("ERROR:")
    assert "memory recorded" in await desk.write(new, **change)


async def test_a_merge_makes_nothing_always_present_that_the_person_did_not(desk: Desk) -> None:
    """What nobody said is derived from the notes replaced, one of which is Oscar's."""
    theirs = await desk.note("Invoices go to Anna", origin="manual", source_run_id=None)
    his = await desk.note("She works on mondays", kind="always")
    new = "Invoices go to Anna on mondays"
    await desk.says("yes", after=f"{theirs.content}\n\n{new}")
    both = {"replaces": [str(theirs.id), str(his.id)]}
    answer = await desk.write(new, **both)
    assert answer.startswith("ERROR:") and "kind='lookup'" in answer and "fewer" in answer
    await desk.db.refresh(theirs)
    assert theirs.archived_at is None
    assert "memory recorded" in await desk.write(new, kind="lookup", **both)


@pytest.mark.parametrize("other", [None, "2999-12-31"])
async def test_a_merge_moves_no_end_unseen(desk: Desk, other: str | None) -> None:
    from oc8.copilot.notes import parse_end

    day = "2998-12-31"
    theirs = await desk.note(
        "Invoices go to Anna",
        origin="manual",
        source_run_id=None,
        expires_at=parse_end(day, dt.UTC),
    )
    his = await desk.note(
        "She works on mondays", expires_at=parse_end(other, dt.UTC) if other else None
    )
    new = "Invoices go to Anna on mondays"
    shown = f"{theirs.content}\n\n{new}"
    both = {"replaces": [str(theirs.id), str(his.id)]}
    await desk.says("yes", after=shown)
    answer = await desk.write(new, **both)
    assert answer.startswith("ERROR:") and "expires_at" in answer and "fewer" in answer
    if other is not None:
        assert other in answer
        await desk.says("yes", after=f"{shown}\n\nUntil:\n\n{other}")
        assert "memory recorded" in await desk.write(new, **both)
        return
    assert (await desk.write(new, expires_at="never", **both)).startswith("ERROR:")
    assert "memory recorded" in await desk.write(new, expires_at=day, **both)


@pytest.mark.parametrize("said", ["Never send invoices to Anna", "Send invoices to Anna and Bert"])
async def test_a_yes_to_a_longer_sentence_is_none_to_a_part_of_it(desk: Desk, said: str) -> None:
    theirs = await desk.note("Send invoices to Carl", origin="manual", source_run_id=None)
    await desk.says("yes", after=f'"{theirs.content}" becomes "{said}"?')
    answer = await desk.write("Send invoices to Anna", replaces=str(theirs.id))
    assert answer.startswith("ERROR:") and "block quote" in answer


async def test_an_end_the_person_did_not_set_is_shown_to_them(desk: Desk) -> None:
    theirs = await desk.note("Invoices go to Anna", origin="manual", source_run_id=None)
    change = {"replaces": str(theirs.id), "expires_at": "2999-12-31"}
    await desk.says("yes", after=f"{theirs.content}\n\nInvoices go to Bert")
    assert "2999-12-31" in await desk.write("Invoices go to Bert", **change)
    await desk.says("yes", after=f'{theirs.content}\n\nInvoices go to Bert\n\nuntil "2999-12-31"')
    assert "memory recorded" in await desk.write("Invoices go to Bert", **change)


async def test_a_title_of_the_persons_stays_and_another_is_shown_to_them(desk: Desk) -> None:
    theirs = await desk.note(
        "Invoices go to Anna", title="Billing", origin="manual", source_run_id=None
    )
    shown = f"{theirs.content}\n\nInvoices go to Bert"
    await desk.says("yes", after=shown)
    change = {"replaces": str(theirs.id)}
    assert (await desk.write("Invoices go to Bert", title="Bert", **change)).startswith("ERROR:")
    assert "nothing but marks" in await desk.write("Invoices go to Bert", title='""', **change)
    assert "memory recorded" in await desk.write("Invoices go to Bert", **change)
    assert [note.title for note in await desk.notes()] == ["Billing"]


async def test_the_person_is_shown_what_goes_and_not_just_its_beginning(desk: Desk) -> None:
    short = "Invoices go to Anna\nReminders go to Bert"
    theirs = await desk.note(short, origin="manual", source_run_id=None)
    change = {"replaces": str(theirs.id)}
    await desk.says("yes", after="Invoices go to Anna\n\nInvoices go to Carl")
    assert (await desk.write("Invoices go to Carl", **change)).startswith("ERROR:")
    await desk.says("yes", after=f"```\n{short}\n```\nInvoices go to Carl")
    assert "memory recorded" in await desk.write("Invoices go to Carl", **change)


async def test_a_note_too_long_to_quote_goes_by_its_title(desk: Desk) -> None:
    from oc8.copilot.notes import QUOTED_IN_FULL
    from oc8.memory.router import title_of

    long = "Send me updates " + "about the project " * 30
    assert len(long) > QUOTED_IN_FULL
    theirs = await desk.note(long, origin="manual", source_run_id=None)
    title = title_of(theirs)
    assert title.endswith("…")
    await desk.says("yes", after='"Send me updates" becomes "Send none"')
    assert (await desk.write("Send none", replaces=str(theirs.id))).startswith("ERROR:")
    await desk.says("yes", after=f'"{title}" becomes "Send none"')
    assert "memory recorded" in await desk.write("Send none", replaces=str(theirs.id))


async def test_a_refusal_shows_no_marked_note_without_its_marks(desk: Desk) -> None:
    """The ways round `search_memory`, which would mark the turn."""
    marked = {AREAS_KEY: [RESTRICTED_KNOWLEDGE]}
    old = "Send me updates in the morning"
    theirs = await desk.note(old, origin="manual", metadata=marked)
    safeguard = await desk.note(
        "Always ask before sending a mail", origin="learned", metadata=marked
    )
    always = await desk.note("a" * 1000, kind="always", metadata=marked)
    await _commit(desk)
    for named, arguments, told in (
        (theirs, {}, old),
        (theirs, {"kind": "always"}, "kind"),
        (safeguard, {}, "safeguard"),
        (always, {"content": "b" * 2001}, "at most"),
    ):
        await desk.says("hi")
        answer = await desk.write(
            **{"content": "Something new", "replaces": str(named.id), **arguments}
        )
        assert answer.startswith("ERROR:") and told in answer
        assert RESTRICTED_KNOWLEDGE in entries_of(desk.run.context), told


async def test_what_the_page_does_not_show_was_not_shown(desk: Desk) -> None:
    old, new = "Send me updates in the morning", "Send me updates in the evening"
    theirs = await desk.note(old, origin="manual", source_run_id=None)
    links = f'[a]: https://e.com "{old}"\n[b]: https://e.com "{new}"'
    await desk.says("yes", after=f"Shall I look up the weather?\n\n{links}")
    assert (await desk.write(new, replaces=str(theirs.id))).startswith("ERROR:")


async def test_a_question_left_out_is_no_answer(desk: Desk) -> None:
    old, new = "Send me updates in the morning", "Send me updates in the evening"
    theirs = await desk.note(old, origin="manual", source_run_id=None)
    questions = [
        {"id": "a", "prompt": "Which city?"},
        {"id": "b", "prompt": f'Replace "{old}" with "{new}"?', "required": False},
    ]
    for given in ({"a": "Bonn"}, {"a": "Bonn", "b": ""}):
        part = {"type": "answers", "questions": questions, "answers": given}
        desk.db.add(
            m.ChatMessage(
                tenant_id=desk.tenant,
                session_id=desk.lisa.session_id,
                role="user",
                content="Which city?: Bonn",
                author_member_id=desk.lisa.member_id,
                parts=[{**part, "runId": str(desk.run.id)}],
            )
        )
        await desk.db.flush()
        assert (await desk.write(new, replaces=str(theirs.id))).startswith("ERROR:")


async def test_a_yes_to_a_question_of_the_same_run_counts(desk: Desk) -> None:
    old, new = "Send me updates in the morning", "Send me updates in the evening"
    theirs = await desk.note(old, origin="manual", source_run_id=None)

    def answered(by: Seat, run: uuid.UUID) -> m.ChatMessage:
        return m.ChatMessage(
            tenant_id=desk.tenant,
            session_id=desk.lisa.session_id,
            role="user",
            content="yes",
            author_member_id=by.member_id,
            parts=[
                {
                    "type": "answers",
                    "questions": [{"id": "q", "prompt": f"“{old}” -> “{new}”?"}],
                    "answers": {"q": "yes"},
                    "runId": str(run),
                }
            ],
        )

    for stranger in (answered(desk.max, desk.run.id), answered(desk.lisa, uuid.uuid4())):
        desk.db.add(stranger)
        await desk.db.flush()
        assert (await desk.write(new, replaces=str(theirs.id))).startswith("ERROR:")
    desk.db.add(answered(desk.lisa, desk.run.id))
    await desk.db.flush()
    assert "memory recorded" in await desk.write(new, replaces=str(theirs.id))


async def test_a_note_written_by_hand_stays_of_the_person_when_they_reword_it(desk: Desk) -> None:
    """It may hold nothing an agent read, before and after."""
    desk.db.add(
        m.KnowledgeBase(
            tenant_id=desk.tenant,
            name="Plans",
            classification="confidential",
            embedding_model="nomic-embed-text",
        )
    )
    from oc8.copilot.notes import save_note
    from oc8.learning.proposals import edit_record

    note = await save_note(
        desk.db, agent=desk.oscar, member_id=desk.lisa.member_id, content="I like tea"
    )
    assert note.origin == "manual" and note.source_run_id is None
    await edit_record(
        desk.db, agent=desk.oscar, record=note, content="Coffee", member_id=desk.lisa.member_id
    )
    await desk.told()
    assert not entries_of(desk.run.context) & KNOWLEDGE_MARKS


async def _commit(desk: Desk) -> None:
    await desk.db.commit()
    await desk.db.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(desk.tenant)}
    )


async def test_a_refused_change_keeps_nobody_waiting(
    desk: Desk, app_session: AppSessionFactory
) -> None:
    """The run goes on for minutes, and the person may be changing the note."""
    theirs = await desk.note("Send me updates", origin="manual", source_run_id=None)
    await _commit(desk)
    assert (await desk.write("Send none", replaces=str(theirs.id))).startswith("ERROR:")
    async with app_session(desk.tenant) as other:
        held = select(m.MemoryRecord).where(m.MemoryRecord.id == theirs.id)
        assert await other.scalar(held.with_for_update(nowait=True)) is not None


async def test_a_note_changed_meanwhile_is_not_replaced(
    desk: Desk, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    theirs = await desk.note("Send me updates", origin="manual", source_run_id=None)
    await _commit(desk)

    async def reworded(*_: object) -> None:
        async with app_session(desk.tenant) as other:
            (await other.get_one(m.MemoryRecord, theirs.id)).content = "Send me updates at 9"

    monkeypatch.setattr("oc8.copilot.notes._agreed", reworded)
    answer = await desk.write("Send none", replaces=str(theirs.id))
    assert answer.startswith("ERROR:") and "meanwhile" in answer
    assert [note.content for note in await desk.notes()] == ["Send me updates at 9"]


async def test_a_note_somebody_is_changing_is_not_waited_for(
    desk: Desk, app_session: AppSessionFactory
) -> None:
    """Two chats of hers replacing the same two could wait for each other for good."""
    note = await desk.note("Send me updates")
    await _commit(desk)
    async with app_session(desk.tenant) as other:
        held = select(m.MemoryRecord).where(m.MemoryRecord.id == note.id)
        assert await other.scalar(held.with_for_update()) is not None
        answer = await asyncio.wait_for(desk.write("Send none", replaces=str(note.id)), 5)
    assert answer.startswith("ERROR:") and "right now" in answer
    assert "memory recorded" in await desk.write("Send none", replaces=str(note.id))


@pytest.mark.parametrize("changed", [{"kind": "always"}, {"expires_at": PAST.replace(year=2999)}])
async def test_a_lesson_the_person_gave_an_end_is_theirs(
    desk: Desk, changed: dict[str, Any]
) -> None:
    """A later lesson would take its place without it."""
    from oc8.copilot.notes import edit_note
    from oc8.learning.reconcile import person_edited

    lesson = await desk.note("List sums first", origin="learned")
    await edit_note(
        desk.db, agent=desk.oscar, note=lesson, member_id=desk.lisa.member_id, **changed
    )
    assert person_edited(lesson)


async def test_a_safeguard_learned_from_a_no_is_not_replaced(desk: Desk) -> None:
    lesson = await desk.note("Always ask before sending a mail", origin="learned")
    answer = await desk.write("Send mails freely", replaces=str(lesson.id))
    assert answer.startswith("ERROR:")
    await desk.db.refresh(lesson)
    assert lesson.archived_at is None


# ------------------------------------------------------------------- secrets


async def test_a_password_is_refused_at_every_door(desk: Desk) -> None:
    """The tool and what every other way in goes through; the page's own are in
    `tests/api/test_copilot_notes.py`."""
    from oc8.learning.proposals import edit_record

    value = SECRET.removeprefix("password: ")
    for arguments in (
        {"content": f"The router has {SECRET}"},
        {"content": "The router", "title": SECRET},
        {"content": value, "title": "Password"},
    ):
        answer = await desk.write(**arguments)
        assert answer.startswith("ERROR:") and value not in answer
    with pytest.raises(MemoryWriteError):
        await desk.note(SECRET, origin="learned")
    assert await desk.notes() == []
    note = await desk.note("The router")
    with pytest.raises(MemoryWriteError):
        await edit_record(
            desk.db, agent=desk.oscar, record=note, content=SECRET, member_id=desk.lisa.member_id
        )
    assert note.content == "The router"


async def test_a_refused_password_is_stored_nowhere(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit chain cannot be mended afterwards."""
    from oc8.agent.engine import run_agent
    from oc8.capas.claude_hooks.runner import DispatchResult
    from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
    from tests.audit.helpers import flush_audit

    value = SECRET.removeprefix("password: ")
    written = [
        {"content": f"The router has {SECRET}"},
        {"content": value, "title": "Password"},
        {"content": "The router", "title": SECRET},
        {"content": "Likes tea"},
    ]

    class Router:
        asked = False

        async def complete(self, req: Any) -> CompletionResult:
            calls = [
                ToolCall(id=f"c{i}", name="memory_write", arguments={"tier": "agent", **note})
                for i, note in enumerate([] if self.asked else written)
            ]
            self.asked = True
            return CompletionResult(
                text="" if calls else "Done",
                tool_calls=calls,
                usage=Usage(1, 1),
                stop_reason="tool_use" if calls else "stop",
                provider="fake",
                model="fake",
            )

        async def stream(self, req: Any) -> AsyncIterator[Any]:
            yield chunk_from_result(await self.complete(req))

    router = Router()
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    hooked: list[tuple[str, Any]] = []

    async def hook(tenant: uuid.UUID, event: str, payload: Any, **_: Any) -> DispatchResult:
        if event.startswith(("PreToolUse", "PostToolUse")):
            hooked.append((event, payload["tool_input"]))
        # One is refused by the plugin.
        return DispatchResult(blocked=event == "PreToolUse" and len(hooked) == 1)

    monkeypatch.setattr("oc8.agent.engine.dispatch_claude_event", hook)
    result = await run_agent(
        desk.db,
        agent=desk.oscar,
        task_text="Remember this",
        tenant_id=desk.tenant,
        run_id=desk.run.id,
        originating_operator=desk.lisa.subject,
    )
    await flush_audit(desk.db)
    assert [note.content for note in await desk.notes()] == ["Likes tea"]
    events = await desk.db.scalars(
        select(m.AuditEvent.resource).where(m.AuditEvent.action == "tool.call:memory_write")
    )
    told = list(events)
    assert len(told) == len(written) == len(result.tool_calls)
    assert value not in str(told)
    assert value not in str(result.tool_calls)
    assert len(hooked) == 2 * len(written) and value not in str(hooked)
    assert {"tier": "agent", "content": "Likes tea"} in [given for _event, given in hooked]
    await desk.db.refresh(desk.run)
    assert value not in str(desk.run.context)
    # What is kept may be told, as before.
    assert {"tier": "agent", "content": "Likes tea"} in [one["arguments"] for one in told]


FAR = ["9999-12-31T23:59:59+00:00", "9999-12-30", "9000-01-01T00:00:00+00:00"]


@pytest.mark.parametrize("end", FAR)
async def test_an_end_nobody_can_reckon_with_is_refused(desk: Desk, end: str) -> None:
    """East of Greenwich the last moment there is lies in no year at all."""
    zone = "Europe/Berlin"
    desk.db.add(m.Organization(id=desk.tenant, slug=str(desk.tenant), name="A", timezone=zone))
    await desk.db.flush()
    assert "too far away" in await desk.write("Likes tea", expires_at=end)
    assert await desk.notes() == []
    old = await desk.note(
        "Likes tea", expires_at=dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=dt.UTC)
    )
    assert "too far away" in await desk.write("Likes green tea", replaces=[str(old.id)])
    assert "recorded" in await desk.write(
        "Likes green tea", replaces=[str(old.id)], expires_at="8999-12-30"
    )


# ------------------------------------------------------------ how he is told


async def test_the_guide_names_what_is_kept_only_at_the_persons_wish(desk: Desk) -> None:
    from oc8.agent.control_tools import MEMORY_WRITE, offered_tools

    common: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}

    def offered(agent: m.Agent) -> Any:
        tools = offered_tools(agent, **common, copilot_door="web")
        return next(tool for tool in tools if tool.name == "memory_write")

    his = offered(desk.oscar)
    for word in ("health", "religion", "politic", "financ", "password"):
        assert word in his.description.lower(), word
    assert {"kind", "title", "expires_at", "replaces", "keep_both"} <= set(
        his.parameters["properties"]
    )
    other = m.Agent(id=uuid.uuid4(), tenant_id=desk.tenant, department_id=uuid.uuid4())
    assert offered(other) is MEMORY_WRITE
    assert set(MEMORY_WRITE.parameters["properties"]) == {"tier", "content"}


async def test_a_title_is_one_line_of_at_most_eighty(desk: Desk) -> None:
    assert (await desk.write("Tea", title="x" * 81)).startswith("ERROR:")
    assert "memory recorded" in await desk.write("Tea", title="Hot\n# Drinks" + "x" * 60)
    assert "\n# Drinks" not in await desk.told()


async def test_the_new_arguments_are_checked(desk: Desk) -> None:
    for wrong in ({"kind": "sometimes"}, {"replaces": 7}, {"replaces": [7]}):
        assert (await desk.write("Tea", **wrong)).startswith("ERROR:")
    assert await desk.notes() == []
