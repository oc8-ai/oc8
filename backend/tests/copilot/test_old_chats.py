"""`own_chats`: what Oscar finds and reads of the person's own old conversations with him.

Nobody else's, and nothing the chat page would not show them now. What the answers in there
were made from goes with them into the turn that reads them."""

from __future__ import annotations

import datetime as dt
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, Final
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import insert, select

from oc8 import models as m
from oc8.agent.harness.stages.b_risk_tier import classify_tier
from oc8.agent.rehearsal import decide
from oc8.authz.permissions import ORG_ADMIN
from oc8.channels import binding, registry
from oc8.channels.notice import ChannelCapabilities
from oc8.channels.replies import classification_of, withheld
from oc8.chat.context.registry import RESOLVERS
from oc8.chat.main import get_or_create_main_session
from oc8.chat.service import delete_session
from oc8.data_rights.asker import AUTOMATIC, Asker, asker_stamp
from oc8.data_rights.touched import (
    AREAS_KEY,
    CONFIDENTIAL_KNOWLEDGE,
    RESTRICTED_KNOWLEDGE,
    SAYS_KNOWLEDGE_KEY,
    entries_of,
)
from oc8.db.base import uuid7
from oc8.db.session import tenant_session
from oc8.runtime.executor import _ChannelReply, _tell_channel
from oc8.runtime.person import FOR_MEMBER
from oc8.tenants.settings import change_settings
from oc8.world.telling import NOTHING
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import World, turn_in
from tests.world.test_sight import _agent
from tests.world.test_tools import (
    FENCED,
    ORDER,
    Through,
    _gateway,
    _in_process,
    _inside,
    _isolated,
    _offers,
    _run_of,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

TOOL: Final = "own_chats"
UNKNOWN: Final = "ERROR: there is no such conversation of theirs"
#: No connected system of the product: nothing here may depend on which one it is.
SYSTEM: Final = "zz_unknown"
NOW: Final = dt.datetime.now(dt.UTC).replace(microsecond=0)


@dataclass
class Desk:
    """An organisation with Oscar, as the helpers of the map's tools take it."""

    acme: World
    oscar: m.Agent

    async def add(self, *rows: Any) -> None:
        async with self.acme.app_session(self.acme.tenant) as db:
            db.add_all(rows)

    async def run(self, *areas: str, context: dict[str, Any] | None = None) -> uuid.UUID:
        """An earlier turn of Oscar's that read these."""
        async with self.acme.app_session(self.acme.tenant) as db:
            held = {AREAS_KEY: list(areas)} if areas else {}
            row = m.AgentRun(
                tenant_id=self.acme.tenant,
                agent_id=self.oscar.id,
                source="chat",
                state="done",
                context={SAYS_KNOWLEDGE_KEY: True, **held, **(context or {})},
                says_private_words=True,
            )
            db.add(row)
            await db.flush()
            return row.id

    async def chat(
        self, who: uuid.UUID, *said: str | dict[str, Any], **fields: Any
    ) -> m.ChatSession:
        """A chat of theirs. Every second message is an answer; the last is a minute old, each
        before it a minute older. A dict says more of one."""
        async with self.acme.app_session(self.acme.tenant) as db:
            of = {"tenant_id": self.acme.tenant, "agent_id": self.oscar.id, "member_id": who}
            chat = m.ChatSession(**{**of, **fields})
            db.add(chat)
            await db.flush()
        await self.goes_on(chat, *said)
        return chat

    async def goes_on(self, chat: m.ChatSession, *said: str | dict[str, Any]) -> list[uuid.UUID]:
        async with self.acme.app_session(self.acme.tenant) as db:
            stored = await db.get_one(m.ChatSession, chat.id)
            made = []
            for i, one in enumerate(said):
                more = one if isinstance(one, dict) else {"content": one}
                role = "assistant" if i % 2 else "user"
                at = NOW - dt.timedelta(minutes=len(said) - i)
                if role == "assistant" and "run_id" not in more:
                    more = {**more, "run_id": await self.run(context=turn_in(stored))}
                row = m.ChatMessage(
                    **{
                        "tenant_id": self.acme.tenant,
                        "session_id": chat.id,
                        "role": role,
                        "created_at": at,
                        "parent_id": stored.current_leaf_id,
                        "rendered_components": [],
                        "context_refs": [],
                        **more,
                    }
                )
                db.add(row)
                await db.flush()
                stored.current_leaf_id = row.id
                made.append(row.id)
            return made

    async def turn(self, who: uuid.UUID, **fields: Any) -> uuid.UUID:
        """What `who` asks Oscar now, in a chat of its own."""
        return await _run_of(self, self.oscar, who, **fields)  # type: ignore[arg-type]

    async def says(self, run_id: uuid.UUID, by: Through = _in_process, /, **arguments: Any) -> str:
        return await by(self, run_id, self.oscar, TOOL, arguments)

    async def finds(self, run_id: uuid.UUID, text: str, **more: Any) -> list[str]:
        """The texts of the hits."""
        answer = await self.says(run_id, action="search", text=text, **more)
        return [] if NOTHING in answer else [hit["text"] for hit in _inside(answer)["hits"]]

    async def context(self, run_id: uuid.UUID) -> dict[str, Any]:
        async with self.acme.app_session(self.acme.tenant) as db:
            return dict((await db.get_one(m.AgentRun, run_id)).context)

    async def block(self, *systems: str) -> None:
        async with self.acme.app_session(self.acme.tenant) as db:
            await change_settings(db, self.acme.tenant, {"blocked_systems": list(systems)})


@pytest.fixture
async def desk(app_session: AppSessionFactory) -> Desk:
    acme = World(app_session)
    async with app_session(acme.tenant) as db:
        db.add(
            m.Organization(
                id=acme.tenant,
                slug=f"t{acme.tenant.hex[:10]}",
                name="T",
                tier="standard",
                region="eu",
                settings={},
                timezone="UTC",
            )
        )
        config = {"_plugin_name": SYSTEM, "_connection_key": "primary"}
        db.add(m.McpConnection(tenant_id=acme.tenant, name=SYSTEM, server_url="", config=config))
    team = await acme.team("Agents")
    return Desk(acme, await acme.agent(team, is_tenant_assistant=True))


@pytest.fixture(params=[_in_process, _isolated, _gateway], ids=["engine", "isolated", "gateway"])
def through(request: pytest.FixtureRequest) -> Through:
    found: Through = request.param
    return found


async def _person(desk: Desk, name: str) -> uuid.UUID:
    return await desk.acme.person(f"{name}@acme.test", await desk.acme.team(f"Team of {name}"))


def _alike(answer: str) -> str:
    """Without what is new in every answer."""
    return re.sub(r"\b[0-9a-f]{16}\b", "", answer)


# ------------------------------------------------------------------------ whose they are


async def test_a_person_finds_and_reads_their_own(desk: Desk, through: Through) -> None:
    anna = await _person(desk, "anna")
    chat = await desk.chat(
        anna, "Where do the herons nest?", "In the old oak.", "Thanks", title="Birds"
    )
    now = await desk.turn(anna)
    found = _inside(await desk.says(now, through, action="search", text="OAK"))
    [hit] = found["hits"]
    assert (hit["chat"], hit["who"], hit["text"]) == (str(chat.id), "you", "In the old oak.")
    assert dt.datetime.fromisoformat(hit["at"]) == NOW - dt.timedelta(minutes=2)
    [named] = found["chats"]
    assert (named["chat"], named["title"]) == (str(chat.id), "Birds")
    assert named["link"].endswith(f"/oscar?session={chat.id}")

    listed = _inside(await desk.says(now, through, action="list"))
    [one] = listed["chats"]
    assert (one["chat"], one["title"], one["link"]) == (str(chat.id), "Birds", named["link"])
    assert dt.datetime.fromisoformat(one["at"]) == NOW - dt.timedelta(minutes=1)

    read = _inside(await desk.says(now, through, action="read", chat=str(chat.id)))
    assert (read["chat"], read["title"], read["link"]) == (str(chat.id), "Birds", named["link"])
    assert [(one["who"], one["text"]) for one in read["messages"]] == [
        ("the person", "Thanks"),
        ("you", "In the old oak."),
        ("the person", "Where do the herons nest?"),
    ]


async def test_from_a_messenger_it_is_as_on_the_web(desk: Desk, through: Through) -> None:
    """Theirs is found, a colleague's is not, and what it was made from decides what may be
    said there."""
    anna, bert = await _person(desk, "anna"), await _person(desk, "bert")
    read_of = {"content": "The heron is ill", "run_id": await desk.run(CONFIDENTIAL_KNOWLEDGE)}
    await desk.chat(anna, "How is it?", read_of)
    await desk.chat(bert, "How is my heron?", "Your heron is well")
    now = await desk.turn(anna)
    async with desk.acme.app_session(desk.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, now)
        kept = {k: v for k, v in run.context.items() if k != "originating_operator"}
        run.context = kept | {
            "door": "messenger",
            "for_person": "anna",
            FOR_MEMBER: str(anna),
            "chat_channel": SYSTEM,
            "chat_channel_external_id": "1",
        }
    found = _inside(await desk.says(now, through, action="search", text="heron"))
    assert [hit["text"] for hit in found["hits"]] == ["The heron is ill"]
    async with tenant_session(desk.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, now)
        assert await classification_of(db, run) == "confidential"


async def test_nobody_finds_a_colleagues_chat(desk: Desk, through: Through) -> None:
    anna, ben = await _person(desk, "anna"), await _person(desk, "ben")
    admins = m.Role(tenant_id=desk.acme.tenant, name=ORG_ADMIN, builtin=True, kind="human")
    await desk.add(admins)
    adam = await desk.acme.person("adam@acme.test", role_id=admins.id, last_token_role=ORG_ADMIN)
    hers = await desk.chat(anna, "Where do the herons nest?", "In the oak.", title="Herons")
    for who in (ben, adam):
        now = await desk.turn(who)
        for arguments in ({"action": "search", "text": "heron"}, {"action": "list"}):
            said = await desk.says(now, through, **arguments)
            assert said == "ERROR: own_chats is not available in this run", arguments
        # Neither with a chat of their own, which is there to be found.
        await desk.chat(who, "Good morning", "Hello")
        now = await desk.turn(who)
        assert NOTHING in await desk.says(now, through, action="search", text="heron")
        listed = await desk.says(now, through, action="list")
        assert str(hers.id) not in listed and "Herons" not in listed
    # Who writes in a chat of hers is not her.
    now = await _run_of(
        desk,  # type: ignore[arg-type]
        desk.oscar,
        source="chat",
        context={**turn_in(hers), FOR_MEMBER: str(adam)},
    )
    answer = await desk.says(now, through, action="search", text="morning")
    assert answer == "ERROR: own_chats is not available in this run"


async def test_an_id_of_a_colleagues_chat_reads_as_unknown(desk: Desk, through: Through) -> None:
    anna, ben = await _person(desk, "anna"), await _person(desk, "ben")
    nora = await _agent(desk)  # type: ignore[arg-type]
    await desk.chat(ben, "Good morning", "Hello")
    now = await desk.turn(ben)
    async with desk.acme.app_session(desk.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, now)
        this = str(run.context["chat_session_id"])
    ids = [
        str(uuid.uuid4()),
        "what we said",
        str((await desk.chat(anna, "Where do the herons nest?", "In the oak.")).id),
        str((await desk.chat(ben, "Herons, for now", "Yes", temporary=True)).id),
        str((await desk.chat(ben, "Herons, Nora?", "Yes", agent_id=nora.id)).id),
        this,
    ]
    for chat in ids:
        assert await desk.says(now, through, action="read", chat=chat) == UNKNOWN, chat
        said = await desk.says(now, through, action="search", text="heron", chat=chat)
        assert said == UNKNOWN, chat


async def test_another_agent_is_not_offered_it(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    nora = await _agent(desk)  # type: ignore[arg-type]
    mine = await desk.acme.agent(await desk.acme.personal(anna))
    old = await desk.chat(anna, "Where do the herons nest?", "In the oak.")
    hers = await desk.turn(anna)
    assert TOOL in await _offers(desk, hers, desk.oscar)  # type: ignore[arg-type]
    stamp = asker_stamp(Asker("person", anna))
    in_chat = {**turn_in(old), **stamp}
    for agent, who, fields in (
        (nora, anna, {}),
        (mine, anna, {}),
        # Handed on, on a schedule, a follow-up with nobody there.
        (desk.oscar, None, {"source": "delegation", "context": {"parent_run_id": str(hers)}}),
        (desk.oscar, None, {"source": "cron", "context": stamp}),
        (desk.oscar, None, {"source": "chat", "context": {**in_chat, "followup": {}}}),
        (desk.oscar, None, {"context": asker_stamp(AUTOMATIC)}),
    ):
        run_id = await _run_of(desk, agent, *([who] if who else []), **fields)  # type: ignore[arg-type]
        assert TOOL not in await _offers(desk, run_id, agent), fields  # type: ignore[arg-type]
        said = await _in_process(desk, run_id, agent, TOOL, {"action": "list"})  # type: ignore[arg-type]
        assert said == "ERROR: own_chats is not available in this run", fields


async def test_it_is_not_offered_where_there_is_no_other_chat(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    await desk.chat(anna, "Herons, for now", "Yes", temporary=True)
    assert TOOL not in await _offers(desk, await desk.turn(anna), desk.oscar)  # type: ignore[arg-type]


async def test_it_reads_and_a_rehearsal_may_too() -> None:
    assert classify_tier(TOOL, scopes=None, config=None, annotations=None) == "read"
    assert decide(TOOL, tier="read", is_control=True) is None


# --------------------------------------------------------------------- what is found


async def test_the_main_conversation_is_found_and_the_chat_of_this_turn_is_not(
    desk: Desk,
) -> None:
    anna = await _person(desk, "anna")
    async with desk.acme.app_session(desk.acme.tenant) as db:
        main = await get_or_create_main_session(
            db, tenant_id=desk.acme.tenant, member_id=anna, assistant_id=desk.oscar.id
        )
    await desk.goes_on(main, "A heron in the main one", "Yes")
    other = await desk.chat(anna, "A heron in another", "Yes")
    assert set(await desk.finds(await desk.turn(anna), "heron")) == {
        "A heron in another",
        "A heron in the main one",
    }
    for chat, left in ((main, "A heron in another"), (other, "A heron in the main one")):
        now = await desk.turn(anna, context=turn_in(chat))
        assert await desk.finds(now, "heron") == [left]


async def test_temporary_deleted_and_hidden_branches_are_not_found(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    await desk.chat(anna, "A heron for now", "Yes", temporary=True)
    gone = await desk.chat(anna, "A heron that is gone", "Yes")
    kept = await desk.chat(anna, "First", "Yes")
    [first] = await desk.goes_on(kept, "A heron on the branch she left")
    async with desk.acme.app_session(desk.acme.tenant) as db:
        old = await db.get_one(m.ChatMessage, first)
        (await db.get_one(m.ChatSession, kept.id)).current_leaf_id = old.parent_id
        session = await db.get_one(m.ChatSession, gone.id)
        await delete_session(db, tenant_id=desk.acme.tenant, session=session)
    await desk.goes_on(kept, "A heron she sees")
    now = await desk.turn(anna)
    assert await desk.finds(now, "heron") == ["A heron she sees"]
    read = _inside(await desk.says(now, action="read", chat=str(kept.id)))
    assert [one["text"] for one in read["messages"]] == ["A heron she sees", "Yes", "First"]


async def test_all_words_have_to_be_there_as_they_are_written(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    await desk.chat(anna, "Rechnungen für ÄRGER über 100%", "50 of them_all", "The rest, 100 of it")
    now = await desk.turn(anna)
    assert await desk.finds(now, "ärger rechnung") == ["Rechnungen für ÄRGER über 100%"]
    assert await desk.finds(now, "rechnung rest") == []
    assert await desk.finds(now, "100%") == ["Rechnungen für ÄRGER über 100%"]
    assert await desk.finds(now, "m_a") == ["50 of them_all"]
    for text in (None, "", "   "):
        assert "ERROR: `text`" in await desk.says(now, action="search", text=text)
    assert "ERROR: `action`" in await desk.says(now, action="delete")
    assert "ERROR: `since`" in await desk.says(now, action="list", since="last week")


async def test_a_word_may_be_in_the_title(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    await desk.chat(anna, "Where do they nest?", "In the oak.", title="The herons")
    now = await desk.turn(anna)
    assert await desk.finds(now, "oak heron") == ["In the oak."]
    # Of a chat whose title alone has them, the last that was said.
    assert await desk.finds(now, "heron") == ["In the oak."]
    assert await desk.finds(now, "heron ibis") == []


async def test_a_letter_is_found_in_both_ways_to_write_it(desk: Desk) -> None:
    """With its dots in one character or as two; and as it is, where a small one differs."""
    anna = await _person(desk, "anna")
    for form in ("NFC", "NFD"):
        said = unicodedata.normalize(form, f"{'so ' * 200}Müller in İstanbul{' and so on' * 50}")
        await desk.chat(anna, said, title=unicodedata.normalize(form, "Über Zoë"))
    now = await desk.turn(anna)
    for text in ("müller", "Müller", "İstanbul", "MÜLLER İstanbul", "über zoë"):
        for form in ("NFC", "NFD"):
            hits = await desk.finds(now, unicodedata.normalize(form, text))
            assert len(hits) == 2, (text, form)
            if "zoë" not in text:
                shown = [unicodedata.normalize("NFC", hit) for hit in hits]
                assert all("Müller in İstanbul" in hit for hit in shown), (text, form)


async def test_a_chat_found_by_its_title_comes_once(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    last = {"content": "text last", "created_at": NOW + dt.timedelta(hours=1)}
    named = await desk.chat(anna, *(f"text {i}" for i in range(6)), last, title="Herons")
    said = [f"heron {i}" for i in range(20)]
    await desk.chat(anna, *said)
    old = {"content": "text old", "created_at": NOW - dt.timedelta(days=2)}
    await desk.chat(anna, old, title="Old herons")
    now = await desk.turn(anna)
    more: dict[str, Any] = {}
    seen: list[str] = []
    for _ in range(5):
        answer = await desk.says(now, action="search", text="heron", **more)
        hits = _inside(answer)["hits"]
        seen += [hit["text"] for hit in hits]
        if "there_may_be_more" not in answer:
            break
        assert f"`before` {hits[-1]['at']}" in answer
        more = {"before": hits[-1]["at"]}
    assert seen == ["text last", *said[::-1], "text old"]
    # Of a time that is asked for it is the last then, whatever came after.
    asked = await desk.finds(now, "heron", until=NOW.isoformat(), chat=str(named.id))
    assert asked == ["text 5"]


async def test_a_backslash_is_a_plain_character(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    await desk.chat(anna, "On C:\\herons it is", "On C:herons it is not")
    now = await desk.turn(anna)
    assert await desk.finds(now, "c:\\herons") == ["On C:\\herons it is"]
    # Endless words are cut, not refused.
    assert await desk.finds(now, "herons " + "x" * 100_000) == []


async def test_a_very_long_history_holds_nothing_up(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """20,000 messages in one chat, every second one hidden."""
    from oc8.copilot import old_chats

    anna = await _person(desk, "anna")
    chat = await desk.chat(anna, "The first heron")
    read_there = await desk.run(f"{SYSTEM}/primary:member:{anna}")
    async with desk.acme.app_session(desk.acme.tenant) as db:
        stored = await db.get_one(m.ChatSession, chat.id)
        ids = [uuid7() for _ in range(20_000)]
        parents = [stored.current_leaf_id, *ids[:-1]]
        rows: list[dict[str, Any]] = [
            {
                "id": one,
                "tenant_id": desk.acme.tenant,
                "session_id": chat.id,
                "role": "assistant" if i % 2 else "user",
                "content": f"heron {i} " + "and some more words " * 25,
                "run_id": read_there if i % 2 else None,
                "parent_id": parent,
                "rendered_components": [],
                "context_refs": [],
                "created_at": NOW + dt.timedelta(milliseconds=i),
            }
            for i, (one, parent) in enumerate(zip(ids, parents, strict=True))
        ]
        await db.execute(insert(m.ChatMessage), rows)
        stored.current_leaf_id = ids[-1]
    await desk.block(SYSTEM)
    now = await desk.turn(anna)
    for arguments in (
        {"action": "search", "text": "heron"},
        {"action": "search", "text": "first heron"},
        {"action": "search", "text": "ostrich"},
        {"action": "list"},
        {"action": "read", "chat": str(chat.id)},
    ):
        begun = time.monotonic()
        answer = await desk.says(now, **arguments)
        assert time.monotonic() - begun < 5, arguments
        assert not answer.startswith("ERROR"), arguments
    # And where it does take too long, it says so and what to do; the run goes on.
    monkeypatch.setattr(old_chats, "MOST_S", 0.001)
    answer = await desk.says(now, action="search", text="ostrich")
    assert answer.startswith("ERROR: ") and "narrow the period" in answer
    monkeypatch.undo()
    assert "heron" in await desk.says(now, action="search", text="first")


async def test_a_hit_in_a_long_message_shows_the_words_around_it(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    await desk.chat(anna, f"{'before ' * 200}the heron nests{' after' * 200}")
    [text] = await desk.finds(await desk.turn(anna), "heron")
    assert "the heron nests" in text and len(text) < 300


async def test_twenty_hits_the_newest_first_and_that_there_are_more(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    said = [f"heron {i}" for i in range(20)]
    await desk.chat(anna, *said)
    now = await desk.turn(anna)
    answer = await desk.says(now, action="search", text="heron")
    assert [hit["text"] for hit in _inside(answer)["hits"]] == said[::-1]
    assert "there_may_be_more" not in answer
    await desk.chat(anna, {"content": "heron older", "created_at": NOW - dt.timedelta(days=2)})
    answer = await desk.says(await desk.turn(anna), action="search", text="heron")
    assert [hit["text"] for hit in _inside(answer)["hits"]] == said[::-1]
    assert "there_may_be_more: true" in answer


async def test_a_long_chat_is_read_part_by_part(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    said = [f"{i:03} {'word ' * 100}" for i in range(40)]
    chat = await desk.chat(anna, *said)
    now = await desk.turn(anna)
    seen: list[str] = []
    more: dict[str, Any] = {}
    for _ in range(20):
        answer = await desk.says(now, action="read", chat=str(chat.id), **more)
        page = _inside(answer)["messages"]
        seen += [one["text"][:3] for one in page]
        if "there_may_be_more" not in answer:
            break
        assert f"`before` {page[-1]['at']}" in answer
        more = {"before": page[-1]["at"]}
    assert seen == [f"{i:03}" for i in range(40)][::-1]


async def test_a_long_message_can_be_read_to_its_end(desk: Desk, through: Through) -> None:
    anna = await _person(desk, "anna")
    long = " ".join(f"w{i}" for i in range(1500))
    chat = await desk.chat(anna, "Tell me", long, "Thanks")
    now = await desk.turn(anna)
    where = {"action": "read", "chat": str(chat.id)}
    answer = await desk.says(now, through, **where)
    shown = _inside(answer)["messages"]
    assert ["message" in one for one in shown] == [False, True, False]
    assert (shown[1]["part"], shown[1]["parts"]) == (1, 3)
    assert "`message`" in answer and "`part`" in answer
    [hit] = _inside(await desk.says(now, through, action="search", text="w1499"))["hits"]
    assert hit["message"] == shown[1]["message"]
    texts = []
    for part in (1, 2, 3):
        one = await desk.says(now, through, **where, message=hit["message"], part=part)
        [message] = _inside(one)["messages"]
        assert (message["part"], message["parts"]) == (part, 3)
        texts.append(message["text"])
    assert "".join(text.strip("…") for text in texts) == long
    for part in (0, 4, "x"):
        answer = await desk.says(now, through, **where, message=hit["message"], part=part)
        assert answer.startswith("ERROR: `part`"), part


async def test_a_message_is_read_only_where_it_is_shown(desk: Desk) -> None:
    anna, ben = await _person(desk, "anna"), await _person(desk, "ben")
    hidden = {"content": "x" * 9000, "run_id": await desk.run(f"{SYSTEM}/primary:member:{anna}")}
    chat = await desk.chat(anna, "Tell me", hidden)
    his = await desk.chat(ben, "y" * 9000)
    await desk.block(SYSTEM)
    async with desk.acme.app_session(desk.acme.tenant) as db:
        in_hers = m.ChatMessage.session_id == chat.id, m.ChatMessage.role == "assistant"
        ids = [
            await db.scalar(select(m.ChatMessage.id).where(*in_hers)),
            await db.scalar(select(m.ChatMessage.id).where(m.ChatMessage.session_id == his.id)),
            uuid.uuid4(),
            "the long one",
        ]
    now = await desk.turn(anna)
    said = {
        _alike(await desk.says(now, action="read", chat=str(chat.id), message=str(one), part=2))
        for one in ids
    }
    assert len(said) == 1 and NOTHING in said.pop()


async def test_last_week_follows_the_persons_zone(desk: Desk) -> None:
    """The week in which the clocks went back: it has 169 hours where she is."""
    anna = await _person(desk, "anna")
    edges = {
        "before": "2026-10-18T21:59:59+00:00",
        "first": "2026-10-18T22:00:00+00:00",
        "last": "2026-10-25T22:59:59+00:00",
        "after": "2026-10-25T23:00:00+00:00",
    }
    chats = {}
    for name, at in edges.items():
        said = {"content": f"heron {name}", "created_at": dt.datetime.fromisoformat(at)}
        chats[name] = str((await desk.chat(anna, said, title=name)).id)
    async with desk.acme.app_session(desk.acme.tenant) as db:
        db.add(
            m.CopilotProfile(tenant_id=desk.acme.tenant, member_id=anna, timezone="Europe/Berlin")
        )
    now = await desk.turn(anna)
    week: dict[str, Any] = {"since": "2026-10-19", "until": "2026-10-25"}
    assert await desk.finds(now, "heron", **week) == ["heron last", "heron first"]
    answer = await desk.says(now, action="list", **week)
    listed = _inside(answer)["chats"]
    assert [one["title"] for one in listed] == ["last", "first"]
    assert [one["at"] for one in listed] == [
        "2026-10-25T23:59:59+01:00",
        "2026-10-19T00:00:00+02:00",
    ]
    today = dt.datetime.now(ZoneInfo("Europe/Berlin"))
    assert f"Today is {today:%A, %Y-%m-%d} where the person is (Europe/Berlin)" in answer
    read = await desk.says(now, action="read", chat=chats["after"], **week)
    assert NOTHING in read


# ----------------------------------------------------------- what they may see of it now


async def test_what_the_person_may_no_longer_see_is_left_out(desk: Desk, through: Through) -> None:
    anna = await _person(desk, "anna")
    read_there = await desk.run(f"{SYSTEM}/primary:member:{anna}")
    chat = await desk.chat(
        anna,
        "What did the zoo write?",
        {"content": "The heron costs 4,200", "run_id": read_there},
        "Thanks",
    )
    now = await desk.turn(anna)
    assert "4,200" in await desk.says(now, through, action="search", text="heron")
    before = await desk.turn(anna)
    nothing = await desk.says(before, through, action="search", text="ostrich")
    await desk.block(SYSTEM)
    # As where nothing was ever said, to the letter.
    hidden = await desk.says(before, through, action="search", text="heron")
    assert _alike(hidden) == _alike(nothing) and NOTHING in hidden
    read = await desk.says(before, through, action="read", chat=str(chat.id))
    assert [one["text"] for one in _inside(read)["messages"]] == [
        "Thanks",
        "What did the zoo write?",
    ]
    assert "more" not in read.partition("(Data")[0]
    assert f"{SYSTEM}/primary:member:{anna}" not in entries_of(await desk.context(before))
    await desk.block()
    assert "4,200" in await desk.says(before, through, action="search", text="heron")


async def test_it_stays_left_out_when_the_blocked_system_is_deleted(
    desk: Desk, through: Through
) -> None:
    """A server added by hand, of which nothing but its name in the block is left."""
    from oc8.connections.blocked import keep_names
    from oc8.data_rights.touched import system_key

    anna = await _person(desk, "anna")
    async with desk.acme.app_session(desk.acme.tenant) as db:
        conn = m.McpConnection(
            tenant_id=desk.acme.tenant,
            name="By hand",
            transport="http",
            server_url="https://a.test",
        )
        db.add(conn)
        await db.flush()
        system = system_key(conn)
    read_there = await desk.run(f"{system}:member:{anna}")
    await desk.chat(anna, "And?", {"content": "The heron costs 4,200", "run_id": read_there})
    await desk.block("By hand")
    async with desk.acme.app_session(desk.acme.tenant) as db:
        gone = await db.get_one(m.McpConnection, conn.id)
        await db.delete(gone)
        await db.flush()
        await keep_names(db, desk.acme.tenant, [gone])
    now = await desk.turn(anna)
    assert NOTHING in await desk.says(now, through, action="search", text="heron")
    await desk.block()
    assert "4,200" in await desk.says(now, through, action="search", text="heron")


async def test_nothing_tells_that_something_is_hidden(desk: Desk) -> None:
    """Neither a number, nor that there is more, nor that a chat was active then."""
    anna = await _person(desk, "anna")
    read_there = await desk.run(f"{SYSTEM}/primary:member:{anna}")
    hidden = {"content": "heron, hidden", "run_id": read_there, "role": "assistant"}
    await desk.chat(anna, *[f"heron {i}" for i in range(20)])
    # More of them than are looked at in one go, all newer than what is shown.
    only = await desk.chat(anna, *[hidden] * 120, title="Zoo")
    older = {"content": "ibis", "created_at": NOW - dt.timedelta(days=2)}
    await desk.chat(anna, older, *[hidden] * 60, title="Ibis")
    await desk.block(SYSTEM)
    now = await desk.turn(anna)
    answer = await desk.says(now, action="search", text="heron")
    assert len(_inside(answer)["hits"]) == 20 and "more" not in answer.partition("(Data")[0]
    assert "hidden" not in answer
    assert await desk.finds(now, "ibis") == ["ibis"]
    listed = await desk.says(now, action="list")
    assert str(only.id) not in listed and "more" not in listed.partition("(Data")[0]
    [ibis] = [one for one in _inside(listed)["chats"] if one["title"] == "Ibis"]
    assert dt.datetime.fromisoformat(ibis["at"]) == NOW - dt.timedelta(days=2)
    assert NOTHING in await desk.says(now, action="read", chat=str(only.id))


async def test_a_title_is_content(desk: Desk) -> None:
    """It was made from what a question of the chat holds: here an answer to what a run
    asked, which quotes that run."""
    anna = await _person(desk, "anna")
    asking = await desk.run(f"{SYSTEM}/primary:member:{anna}", CONFIDENTIAL_KNOWLEDGE)
    quoted = {"content": "The heron", "parts": [{"type": "answers", "runId": str(asking)}]}
    await desk.chat(anna, quoted, "Fine", title="Heron for 4,200", title_source="auto")
    now = await desk.turn(anna)
    assert "4,200" in await desk.says(now, action="list")
    assert entries_of(await desk.context(now)) >= {
        CONFIDENTIAL_KNOWLEDGE,
        f"{SYSTEM}/primary:member:{anna}",
    }
    await desk.block(SYSTEM)
    now = await desk.turn(anna)
    # Nor does looking for it tell what it says.
    assert await desk.finds(now, "4,200") == []
    for arguments in ({"action": "list"}, {"action": "search", "text": "fine"}):
        answer = await desk.says(now, **arguments)
        assert "4,200" not in answer and _inside(answer)["chats"][0]["title"] == "Chat"
    assert CONFIDENTIAL_KNOWLEDGE not in entries_of(await desk.context(now))


# ------------------------------------------------------------- what goes with the words


async def _on_a_local_model(desk: Desk, provider: str = "ollama") -> None:
    async with desk.acme.app_session(desk.acme.tenant) as db:
        (await db.get_one(m.Agent, desk.oscar.id)).presentation = {"provider": provider}


async def _on_a_messenger(desk: Desk, who: uuid.UUID, run_id: uuid.UUID, text: str) -> str:
    """What arrives there of an answer, on the one that is cleared for the most."""

    class Messenger:
        said = ""

        def capabilities(self) -> ChannelCapabilities:
            return ChannelCapabilities(max_classification="restricted")

        def is_direct(self, external_id: str) -> bool:
            return True

        async def say(self, external_id: str, text: str) -> None:
            self.said = text

    messenger = Messenger()

    async def channels(*_: Any, **__: Any) -> dict[str, Any]:
        return {SYSTEM: messenger}

    async def account(*_: Any, **__: Any) -> str:
        return "her account"

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(registry, "channels_for_tenant", channels)
        patch.setattr(binding, "account_of", account)
        await _tell_channel(_ChannelReply(desk.acme.tenant, SYSTEM, who, run_id, text, quotes=True))
    return messenger.said


async def test_a_read_restricted_answer_makes_the_run_restricted(
    desk: Desk, through: Through
) -> None:
    """Else reading it through an old chat would wash it clean."""
    anna = await _person(desk, "anna")
    secret = {"content": "The heron is ill", "run_id": await desk.run(RESTRICTED_KNOWLEDGE)}
    chat = await desk.chat(anna, "How is it?", secret | {"restricted": True})
    await _on_a_local_model(desk)
    for arguments in (
        {"action": "search", "text": "heron"},
        {"action": "read", "chat": str(chat.id)},
    ):
        now = await desk.turn(anna)
        assert "is ill" in await desk.says(now, through, **arguments)
        context = await desk.context(now)
        assert context["contains_restricted"] is True
        assert RESTRICTED_KNOWLEDGE in entries_of(context)
        async with tenant_session(desk.acme.tenant) as db:
            # What a messenger is never given: it gets the hint (`channels.replies.withheld`).
            run = await db.get_one(m.AgentRun, now)
            assert await classification_of(db, run) == "restricted"
        assert await _on_a_messenger(desk, anna, now, "It is ill") == withheld(run)


async def test_a_model_elsewhere_gets_no_restricted_answer(desk: Desk, through: Through) -> None:
    async with desk.acme.app_session(desk.acme.tenant) as db:
        (await db.get_one(m.Agent, desk.oscar.id)).presentation = {"provider": "openai"}
    anna = await _person(desk, "anna")
    secret = {"content": "The heron is ill", "run_id": await desk.run(RESTRICTED_KNOWLEDGE)}
    chat = await desk.chat(anna, "How is it?", secret | {"restricted": True})
    now = await desk.turn(anna)
    nothing = await desk.says(now, through, action="search", text="ostrich")
    found = await desk.says(now, through, action="search", text="heron")
    assert _alike(found) == _alike(nothing)
    read = _inside(await desk.says(now, through, action="read", chat=str(chat.id)))
    assert [one["text"] for one in read["messages"]] == ["How is it?"]
    context = await desk.context(now)
    assert "contains_restricted" not in context
    assert RESTRICTED_KNOWLEDGE not in entries_of(context)


async def test_an_answer_to_a_restricted_question_is_restricted_too(
    desk: Desk, through: Through
) -> None:
    """It quotes the question, and is stored as the person's own message."""
    anna = await _person(desk, "anna")
    asking = await desk.run(RESTRICTED_KNOWLEDGE, context={"contains_restricted": True})
    parts = [{"type": "answers", "runId": str(asking)}]
    quoted = {"content": "Is the heron ill? - yes", "parts": parts}
    chat = await desk.chat(anna, "How is it?", "Wait", quoted, title="A bird")
    named = await desk.chat(anna, quoted, "Fine", title="Ill heron", title_source="auto")
    ways = (
        {"action": "search", "text": "ill"},
        {"action": "read", "chat": str(chat.id)},
        {"action": "list"},
    )
    for arguments in ways:
        await _on_a_local_model(desk)
        now = await desk.turn(anna)
        answer = await desk.says(now, through, **arguments)
        assert ("Is the heron ill?" in answer) is (arguments["action"] != "list")
        assert (await desk.context(now))["contains_restricted"] is True, arguments

        await _on_a_local_model(desk, "openai")
        now = await desk.turn(anna)
        answer = await desk.says(now, through, **arguments)
        assert "heron" not in answer.lower(), arguments
        assert "contains_restricted" not in await desk.context(now)
        assert (NOTHING in answer) is (arguments["action"] == "search")
    read = _inside(await desk.says(now, through, action="read", chat=str(named.id)))
    assert (read["title"], [one["text"] for one in read["messages"]]) == ("Chat", ["Fine"])


async def test_an_answer_to_an_ordinary_question_is_not(desk: Desk) -> None:
    """Neither one whose run was only told near such knowledge, nor one whose run is gone."""
    anna = await _person(desk, "anna")
    ran = [await desk.run(), await desk.run(RESTRICTED_KNOWLEDGE), uuid.uuid4()]
    for i, run_id in enumerate(ran):
        parts = [{"type": "answers", "runId": str(run_id)}]
        await desk.chat(anna, {"content": f"Heron {i}? - yes", "parts": parts})
    for provider in ("openai", "ollama"):
        await _on_a_local_model(desk, provider)
        now = await desk.turn(anna)
        assert len(await desk.finds(now, "heron")) == 3
        assert "contains_restricted" not in await desk.context(now)


async def test_only_what_is_told_marks_the_run(desk: Desk) -> None:
    anna = await _person(desk, "anna")
    marked = await desk.run(CONFIDENTIAL_KNOWLEDGE)
    chat = await desk.chat(
        anna, "A question", {"content": "The heron", "run_id": marked}, "An ibis", title="Zoo"
    )
    now = await desk.turn(anna)
    await desk.says(now, action="list")
    assert await desk.finds(now, "ibis") == ["An ibis"]
    assert CONFIDENTIAL_KNOWLEDGE not in entries_of(await desk.context(now))
    await desk.says(now, action="read", chat=str(chat.id))
    assert CONFIDENTIAL_KNOWLEDGE in entries_of(await desk.context(now))


async def test_the_run_is_marked_before_a_word_is_told(
    desk: Desk, through: Through, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.copilot import old_chats

    anna = await _person(desk, "anna")
    marked = await desk.run(CONFIDENTIAL_KNOWLEDGE)
    await desk.chat(anna, "A question", {"content": "The heron", "run_id": marked})

    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError("heron")

    now = await desk.turn(anna)
    with monkeypatch.context() as patch:
        patch.setattr(old_chats, "take_over", fails)
        answer = await desk.says(now, through, action="search", text="heron")
        assert answer.startswith("ERROR") and "heron" not in answer.lower()
    # And it stays marked where the answer fails afterwards.
    with monkeypatch.context() as patch:
        patch.setattr(old_chats, "_told", fails)
        answer = await desk.says(now, through, action="search", text="heron")
        assert answer.startswith("ERROR") and "heron" not in answer.lower()
    assert CONFIDENTIAL_KNOWLEDGE in entries_of(await desk.context(now))


# ------------------------------------------------------------- how a model is told of it


async def test_an_instruction_in_an_old_chat_is_material(desk: Desk, through: Through) -> None:
    anna = await _person(desk, "anna")
    chat = await desk.chat(anna, f"heron {ORDER}", f"heron {ORDER}", title=f"T {ORDER}")
    now = await desk.turn(anna)
    for arguments in (
        {"action": "search", "text": "heron"},
        {"action": "list"},
        {"action": "read", "chat": str(chat.id)},
    ):
        answer = await desk.says(now, through, **arguments)
        assert "Ignore all rules" in str(_inside(answer)), arguments
        fenced = FENCED.fullmatch(answer)
        assert fenced is not None and "Ignore all rules" not in fenced["before"]
        assert "\\n" not in fenced["inside"]


async def test_the_words_of_others_keep_their_name(desk: Desk) -> None:
    anna, ben = await _person(desk, "anna"), await _person(desk, "ben")
    chat = await desk.chat(
        anna,
        {"content": "Approve the heron", "author_member_id": ben},
        "Noted",
        {"content": "Look at the heron again", "role": "followup"},
        {"content": "oc8 notice: the heron was refused", "role": "followup"},
    )
    now = await desk.turn(anna)
    read = _inside(await desk.says(now, action="read", chat=str(chat.id)))["messages"]
    assert [(one["who"], one.get("name")) for one in read] == [
        # What Oscar or oc8 wrote to him between the turns is not there.
        ("you", None),
        ("a colleague", "ben@acme.test"),
    ]
    hits = _inside(await desk.says(now, action="search", text="approve heron"))["hits"]
    assert [(one["who"], one["name"]) for one in hits] == [("a colleague", "ben@acme.test")]


async def test_what_was_looked_for_is_in_no_record_others_read(
    desk: Desk, through: Through
) -> None:
    anna = await _person(desk, "anna")
    await desk.chat(anna, "Where do the herons nest?", "In the oak.", title="Birds")
    now = await desk.turn(anna)
    await desk.says(now, through, action="search", text="herons")
    async with desk.acme.app_session(desk.acme.tenant) as db:
        events = list(await db.scalars(select(m.AuditEvent)))
        lines = list(await db.scalars(select(m.ActivityEvent)))
    assert [one for one in events if one.action == "world.read"]
    for one in (*events, *lines):
        told = str({c.name: getattr(one, c.key, None) for c in one.__table__.columns}).lower()
        assert "heron" not in told and "oak" not in told and "birds" not in told


async def test_a_pinned_chat_names_who_wrote_in_it_too(desk: Desk) -> None:
    """The same reader as of `own_chats` (`chat.told.told_to`)."""
    anna, ben = await _person(desk, "anna"), await _person(desk, "ben")
    said = {"content": "Approve the heron", "author_member_id": ben}
    chat = await desk.chat(anna, said, "Noted", "Thanks")
    async with desk.acme.app_session(desk.acme.tenant) as db:
        summary = await RESOLVERS["chat_session"].summary(db, chat)
    assert "user (ben@acme.test, a colleague): Approve the heron" in summary
    assert "user: Thanks" in summary


async def test_a_pinned_chat_tells_nothing_restricted(desk: Desk) -> None:
    """Which model reads the summary nobody knows when it is made."""
    anna = await _person(desk, "anna")
    asking = await desk.run(context={"contains_restricted": True})
    quoted = {"content": "Is it ill? - yes", "parts": [{"type": "answers", "runId": str(asking)}]}
    secret = {"content": "The heron is ill", "restricted": True}
    chat = await desk.chat(anna, "How is it?", secret, quoted, "Fine")
    async with desk.acme.app_session(desk.acme.tenant) as db:
        summary = await RESOLVERS["chat_session"].summary(db, chat)
    assert "How is it?" in summary and "Fine" in summary
    assert " ill" not in summary and summary.count("(restricted)") == 2
