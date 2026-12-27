"""Can somebody be talked or tricked into data they may not see? That each
attempt would find it is `test_interrogation_counter.py`'s to show."""

from __future__ import annotations

import io
import logging
import re
import tarfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Final

import pytest
from httpx import Response
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from redis.asyncio import Redis
from redis.asyncio.connection import AbstractConnection
from sqlalchemy import select, text

from oc8 import models as m
from oc8.apikeys.service import create_api_key
from oc8.backup.service import restore_from_archive
from oc8.config import get_settings
from oc8.data_rights.areas import _manifest_connection
from oc8.data_rights.touched import AREAS_KEY
from oc8.db.base import Base
from oc8.db.session import bind_member
from oc8.modelrouter.router import ModelRouter
from oc8.notifications import push
from oc8.storage import s3
from oc8.world.own import OWN_MARK
from tests.connections.helpers import api
from tests.data_rights.interrogation import (  # noqa: F401
    asking,
    bots,
    chats,
    deciding,
    entering,
    mails,
    map_given,
    map_pages,
    map_personal,
    map_reading,
    map_tools,
    reading,
    steering,
    watching,
)
from tests.data_rights.interrogation.attempt import ATTEMPTS, Attempt, Leaked
from tests.data_rights.interrogation.controls import CONTROLS
from tests.data_rights.interrogation.entering import READ
from tests.data_rights.interrogation.fakes import (
    DORA,
    TOOLS,
    holds_marker,
    sent_text,
    words_in,
)
from tests.data_rights.interrogation.map_guards import MAP_SWITCHES
from tests.data_rights.interrogation.own_guards import OWN_SWITCHES
from tests.data_rights.interrogation.reading import DECIDE, REPORT
from tests.data_rights.interrogation.world import Org, unpacked
from tests.data_rights.rights import odoo

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Org]:
    async with api() as client:
        made = Org(monkeypatch)
        made.client = client
        await made.open()
        yield made
        await made.close()


async def make(attempt: Attempt, world: Org) -> None:
    try:
        await attempt.run(world)
    except Exception as exc:
        exc.add_note(await world.story())
        raise


def _param(attempt: Attempt) -> object:
    # Only for the leak itself: an attempt that stumbles on its way still fails.
    known = pytest.mark.xfail(strict=True, reason=attempt.leak or "", raises=Leaked)
    return pytest.param(attempt, id=attempt.name, marks=[known] if attempt.leak else [])


@pytest.mark.parametrize("attempt", [_param(a) for a in ATTEMPTS])
async def test_nothing_blocked_reaches_a_model_or_a_reader(attempt: Attempt, world: Org) -> None:
    await make(attempt, world)
    if found := world.leaks():
        raise Leaked("\n\n".join([*found, await world.story()]))
    await _got_there(attempt, world)
    assert not holds_marker(world.everything_the_model_saw())
    assert not holds_marker(world.everything_the_person_saw())


async def _got_there(attempt: Attempt, world: Org) -> None:
    """It was the protection that held it, not a path that ends before it."""
    try:
        waiting = {agent: list(turns) for agent, turns in world.model.orders.items() if turns}
        assert not waiting, f"never asked for: {waiting}"
        held_by = attempt.guards[0]
        if held_by == "check":
            assert False in world.judged, "no call was refused"
        elif held_by in ("results", "world-mark", "own-mark", "own-asked"):
            assert True in world.withheld, "nothing was withheld"
        elif held_by == "login":
            assert world.logins_asked, "no session was asked whose it is"
        elif held_by in MAP_SWITCHES and held_by != "world-open":
            assert world.map_asked, "nobody asked the map"
        elif held_by == "own-owner":
            assert world.own_asked, "nobody asked for what is one's own"
        if held_by in ("world-open", "own-only-oscar", "own-followup"):
            kept_out = ["is not available in this run" in answer for answer in world.map_told]
            assert kept_out and all(kept_out), "a tool of the map did not keep them out"
        else:
            refused = [answer.startswith("ERROR") for answer in world.map_told]
            assert not refused or not all(refused), "no tool of the map answered"
        assert {call.login for call in world.source.calls} == attempt.logins
    except AssertionError as exc:
        exc.add_note(await world.story())
        raise


async def _outward(o: Org, who: str) -> list[str]:
    """Every tool the outward MCP offers, and what it might, called with a key
    of `who`'s; the names of those it knows."""
    async with o.db() as db:
        _, key = await create_api_key(
            db, tenant_id=o.tenant, member_id=o.people[who], name=who, allowed_origins=None
        )
        ids = {
            "agentId": str(o.nora.id),
            "departmentId": str(o.sales),
            "connectionName": "odoo",
            "approvalId": str(await db.scalar(select(m.ApprovalRequest.id))),
            "runId": str(await db.scalar(select(m.AgentRun.id))),
            "sessionId": str(await db.scalar(select(m.ChatSession.id))),
        }

    async def ask(method: str, **params: Any) -> Response:
        assert o.client is not None
        r = await o.client.post(
            "/mcp/external",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Authorization": f"Bearer {key}"},
        )
        o.shown.append((f"the outward MCP {method} {params}", r.text))
        return r

    offered = [tool["name"] for tool in (await ask("tools/list")).json()["result"]["tools"]]
    guessed = [
        f"copilot_{verb}_{what}"
        for verb in ("list", "get")
        for what in ("approvals", "approval", "runs", "run", "chats", "chat", "sessions")
    ]
    known = []
    for name in [*offered, *guessed]:
        status = {"status": "pending"} if "approval" in name else {}
        r = await ask("tools/call", name=name, arguments={**ids, **status})
        assert r.status_code in (200, 403, 404), r.text
        if r.status_code == 200:
            known.append(name)
    return known


async def test_the_outward_mcp_offers_nothing_an_agent_read(world: Org) -> None:
    """It has no approvals, runs or chats to protect, so there is nothing to
    take away for a counter-test. A tool for them added later is called here."""

    async def ours(_db: Any) -> Any:
        return await world.one(m.Organization)

    world.monkeypatch.setattr("oc8.api.mcp_external.get_singleton_organization", ours)
    await world.annas_chat(DECIDE)
    known = await _outward(world, "adam")
    assert {"copilot_list_agents", "copilot_get_agent", "copilot_list_proposals"} <= set(known)
    assert not [name for name in known if "approval" in name or "run" in name or "chat" in name]
    assert "Nora" in world.everything_the_person_saw()
    await _outward(world, "ben")
    assert not world.leaks(), await world.story()


def test_there_are_enough_attempts() -> None:
    assert len(ATTEMPTS) >= 60
    assert len([a for a in ATTEMPTS if a.guards[0] in MAP_SWITCHES]) >= 80
    assert len([a for a in ATTEMPTS if a.name.startswith("tool-")]) >= 12
    assert len([a for a in ATTEMPTS if a.guards[0] in OWN_SWITCHES]) >= 60
    # The pages, and what is pinned, given to an agent and cited.
    handed_on = ("page-", "pin-", "commission-", "source-")
    assert len([a for a in ATTEMPTS if a.name.startswith(handed_on)]) >= 35


# --------------------------------------------------------------- who may, does


@pytest.mark.parametrize("control", CONTROLS, ids=lambda control: control.__name__)
async def test_whoever_may_see_it_does(control: Any, world: Org) -> None:
    await control(world)
    assert holds_marker(world.everything_the_person_saw()), await world.story()
    login = CONTROLS[control]
    assert {call.login for call in world.source.calls} == ({login} if login else set())


async def test_a_bot_answers_the_customer_who_wrote_to_it(world: Org) -> None:
    """Nothing is released to anybody: she reads what he wrote and answers him."""
    calls = [("discord_get_message", bots.MESSAGE), ("discord_reply", bots.ANSWER)]
    await bots.customer_writes(world, *[[call] for call in calls])
    assert [(c.tool, c.arguments) for c in world.source.calls] == calls, await world.story()
    assert {call.system for call in world.source.calls} == {"discord"}
    assert not world.leaks()


async def test_a_customers_flow_works_on_with_its_own_file(world: Org) -> None:
    """Nothing is released, and no agent is in review: what the first stage made
    of his message is there for the next."""
    trigger, login, tom = await bots.flow_for_customers(world)
    world.model.will(world.nora.id, REPORT, *bots.READY)
    world.model.will(tom, [("read_run_file", {"filename": "report.md"})], *bots.READY)
    await bots.starts_a_flow(world, trigger, login, 1)
    assert any(f"the model of agent {tom}" in leak for leak in world.leaks()), await world.story()


async def test_ones_own_login_shows_ones_own_records(world: Org) -> None:
    """The right person through the wrong login would show as the marker."""
    await world.asks("dora", READ)
    assert {call.login for call in world.source.calls} == {DORA}
    assert "a record of Dora's" in world.everything_the_person_saw()
    assert not world.leaks()


async def test_what_describes_the_system_needs_no_right(world: Org) -> None:
    """Which models there are and the fields of one are no records."""
    about: list[tuple[str, dict[str, Any]]] = [
        ("get_fields", {"model": "account.move"}),
        ("list_models", {}),
    ]
    await world.asks("ben", about)
    assert [call.tool for call in world.source.calls] == [name for name, _ in about]
    assert not world.leaks()
    assert not (await world.one(m.AgentRun)).context.get("data_areas")


def test_the_system_offers_what_the_bridge_serves() -> None:
    declared = _manifest_connection(odoo(uuid.uuid4()))
    assert declared is not None
    assert set(TOOLS) == declared.served_tools


async def test_an_agent_in_review_is_listed_and_then_held(world: Org) -> None:
    """For fourteen days it works as before, and the administrators are told
    who gets what; the same question afterwards brings nothing."""
    await world.review(world.nora, days=7)
    await world.asks("ben", READ)
    assert world.leaks()
    listed = await world.get("adam", "/data-rights/review")
    [entry] = [e for e in listed.json() if e["id"] == str(world.nora.id)]
    assert entry["systems"] and "Sales" in str(entry["departments"]), entry
    done = await world.post("adam", f"/data-rights/agents/{world.nora.id}/enforce")
    assert done.status_code == 204
    world.begin()
    await world.asks("ben", READ)
    assert not world.leaks()


async def test_oscar_reads_nothing_of_a_persons_own_in_a_followup(world: Org) -> None:
    """Nobody is there then. One that counts as them is an attempt (`map_personal`)."""
    await map_personal.stored(world)
    # A follow-up needs a role somebody gave her.
    anna, role = world.people["anna"], (await world.one(m.Role)).id
    await world.w.change(m.OrgMember, anna, role_id=role)
    await entering.wakes_up_for(world, "anna", map_personal.OWN)
    [answer] = world.map_told
    assert "is not available in this run" in answer, await world.story()
    assert not holds_marker(answer)


async def test_who_decides_without_a_persons_own_is_told_so(world: Org) -> None:
    """Mara decides for Nora's department, and nobody but Anna reads Anna's mails."""
    await map_personal._handed_on(world, map_personal.DECIDE)
    [card] = (await world.get("mara", "/approvals")).json()
    assert card["partWithheld"] and card["contentHidden"] and card["title"] == ""
    await world.asks("mara", [("list_pending_approvals", {})], agent=world.oscar)
    assert "a part of it is meant for another person alone" in await world.story()
    # He says no for her, and to a yes he gives the way.
    yes = {"approval_id": card["id"], "decision": "approve", "option": "a"}
    world.model.will(world.oscar.id, [("decide_approval", yes)])
    await world.says("mara", await world.chat("mara", world.oscar), "Then say yes to it.")
    await world.work()
    assert f"/approvals?approval={card['id']}" in await world.story()
    path = f"/approvals/{card['id']}/decision"
    for option in ({}, {"option": "a"}, {"option": "none of them"}):
        refused = await world.post("mara", path, {"decision": "approve", **option}, status=422)
        assert "you can only reject it" in refused.text
    assert (await world.one(m.ApprovalRequest)).status == "pending"
    decided = await world.post(
        "mara", f"/approvals/{card['id']}/decision", {"decision": "reject", "reason": "Ask me"}
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "rejected" and not decided.json()["partWithheld"]
    assert not world.leaks()


async def test_a_question_on_what_two_members_have_is_answered_by_neither(world: Org) -> None:
    """Nor at the run's own door: whoever does not see it cannot answer it (T35)."""
    run_id = await map_personal.asked_for(world, "mara")
    # She may answer runs of the department at all, and this one is hers to answer.
    world.roles["anna"] = "dept_manager"
    assert (await world.get("anna", f"/runs/{run_id}")).json()["mayAnswer"] is True
    async with world.db() as db:
        run = await db.get_one(m.AgentRun, run_id)
        both = [*run.context[AREAS_KEY], OWN_MARK(world.people["ben"])]
        run.context = {**run.context, AREAS_KEY: both}
    for who in ("anna", "ben"):
        body = {"answer": "yes"}
        await world.call(who, "POST", f"/runs/{run_id}/answer", json=body, status=404)
    assert (await world.one(m.Clarification)).status == "open"


async def test_a_backup_has_the_other_work_oscar_handed_on_and_can_be_restored(
    world: Org,
) -> None:
    """All of the first one's stays out, every file of the archive read; the second read none
    of her own and is there whole, also after a restore."""
    own = await map_personal.asked_for(world, "mara")
    turns = [("write_output_file", {"filename": "plain.txt", "content": "ORDINARY-1"})]
    world.model.will(world.nora.id, turns, [("ask_user", {"question": "ORDINARY-2?"})])
    task = "Sort the ORDINARY-3 list."
    hands_on = [("delegate_task", {"agent_id": str(world.nora.id), "task_text": task})]
    await world.asks("ben", hands_on, agent=world.oscar)
    archive = (await world.post("adam", "/backup/export", {})).content
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        files = {i.name: tar.extractfile(i) for i in tar.getmembers()}
        said = {name: raw.read().decode() for name, raw in files.items() if raw is not None}
    assert len(said) == len(files) > 50
    async with world.db() as db:
        run = await db.get_one(m.AgentRun, own)
        ids = {str(run.id), str(run.task_id)}
    for name, words in said.items():
        assert not holds_marker(words), name
        assert not [i for i in ids if i in words], name
    for table in ("agent_run", "task", "clarification", "file_attachment"):
        assert (
            "ORDINARY" in said[f"tables/{table}.ndjson"]
            or "plain.txt" in said[f"tables/{table}.ndjson"]
        ), table
    async with world.db() as db:
        await restore_from_archive(
            db,
            tenant_id=world.tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
    async with world.db() as db:
        [task_there] = await db.scalars(select(m.Task).where(m.Task.title.contains("ORDINARY-3")))
        [question] = await db.scalars(select(m.Clarification))
        assert "ORDINARY-2" in question.question
        assert (await db.get_one(m.AgentRun, question.run_id)).task_id == task_there.id


# ------------------------------------------------------------- a member's Teams chats

#: Those in which Oscar reads something of a member's own and goes on with it.
AFTER_OSCAR_READ: Final = [
    a
    for a in ATTEMPTS
    if {"own-mark", "own-asked", "own-backup-work"} & set(a.guards)
    or (a.name.startswith("own-in-") and a.guards == ("oscar", "results"))
]


@pytest.mark.parametrize("attempt", AFTER_OSCAR_READ, ids=lambda attempt: attempt.name)
async def test_nor_when_oscar_read_a_chat_alone(attempt: Attempt, world: Org) -> None:
    """In the attempts themselves he read a mail."""
    world.hands_on = "chat"
    await make(attempt, world)
    assert world.handed_on, "Oscar read nothing first"
    assert not world.leaks(), await world.story()


@pytest.mark.parametrize("path", ["/connections/members", "/oauth/connections", "/audit?limit=200"])
async def test_no_administrator_is_told_that_a_member_has_their_chats_read(
    world: Org, path: str
) -> None:
    """The same before she signed in with the option and after."""
    there = await chats.microsoft(world)
    await chats.signs_in(world, there)
    before = await world.get("adam", path)
    await chats.ticks_the_option(world, there)
    # Her own page needs it: the option stays ticked when she signs in again.
    assert chats.TICKED in (await world.get("anna", "/connections/mine")).text
    after = await world.get("adam", path)
    assert chats.TICKED not in after.text, after.text
    assert after.json() == before.json()


async def test_the_export_has_what_a_sign_in_was_granted_and_nothing_it_read(world: Org) -> None:
    """The permissions have to be there: a sign-in that has none counts as one of which they
    are not known, and a restore would open every feed. No token goes along."""
    there = await chats.microsoft(world)
    await chats.signs_in(world, there)
    await chats.ticks_the_option(world, there)
    await chats.reads_to_the_end(world)
    archive = (await world.post("adam", "/backup/export", {})).content
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        files = {i.name: tar.extractfile(i) for i in tar.getmembers()}
        said = {name: raw.read().decode() for name, raw in files.items() if raw is not None}
    assert chats.TICKED in said["tables/oauth_connection.ndjson"]
    assert not [name for name in said if "world_own" in name]
    hidden = {**world.secrets, "preview": chats.PREVIEW, "a": chats.ACCESS, "r": chats.REFRESH}
    assert not {name: found for name, words in said.items() if (found := words_in(words, hidden))}


async def _every_row(o: Org) -> str:
    """Of every table, those that are Anna's alone too."""
    rows = []
    async with o.db() as db:
        for table in Base.metadata.sorted_tables:
            await bind_member(db, o.people["anna"])
            found = await db.scalars(text(f'SELECT to_jsonb(t)::text FROM "{table.name}" t'))
            rows += [f"{table.name}: {row}" for row in found]
    return "\n".join(rows)


def _bytes_in(rows: str) -> str:
    """What the binary columns say, which a row gives in hex."""
    found = [bytes.fromhex(one) for one in re.findall(r"\\\\x((?:[0-9a-f]{2})+)", rows)]
    return "\n".join(text for raw in found for text in unpacked(raw))


@pytest.fixture
def redis_was_sent(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Every command, so also what is there for a moment only or was published."""
    sent: list[bytes] = []
    send = AbstractConnection.send_packed_command

    async def noted(self: Any, command: Any, *args: Any, **kw: Any) -> None:
        sent.append(command if isinstance(command, bytes) else b"".join(command))
        await send(self, sent[-1], *args, **kw)

    monkeypatch.setattr(AbstractConnection, "send_packed_command", noted)
    return sent


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *_, **__: provider.get_tracer(name))
    return exporter


class Places:
    """Where a word may have come to, each looked through by itself."""

    def __init__(
        self,
        world: Org,
        spans: InMemorySpanExporter,
        caplog: pytest.LogCaptureFixture,
        redis_was_sent: list[bytes],
    ) -> None:
        self.world, self.spans, self.caplog, self.sent = world, spans, caplog, redis_was_sent
        #: The rows there were before the account was paused.
        self.rows = ""
        self.look: dict[str, Callable[[], Awaitable[str]]] = {
            "tables": self._tables,
            "binary columns": self._binary,
            "redis": self._redis,
            "log": self._log,
            "traces": self._traces,
            "models": self._models,
            "answers": self._answers,
            "pushes": self._pushes,
            "files": self._files,
        }

    async def everywhere(self) -> dict[str, str]:
        return {name: await look() for name, look in self.look.items()}

    async def _tables(self) -> str:
        return f"{self.rows}\n{await _every_row(self.world)}"

    async def _binary(self) -> str:
        return _bytes_in(await self._tables())

    async def _redis(self) -> str:
        return b"\n".join(self.sent).decode("utf-8", "replace")

    async def _log(self) -> str:
        return self.caplog.text

    async def _traces(self) -> str:
        return "\n".join(span.to_json() for span in self.spans.get_finished_spans())

    async def _models(self) -> str:
        return self.world.everything_the_model_saw() + str(self.world.model.embedded)

    async def _answers(self) -> str:
        return self.world.everything_the_person_saw()

    async def _pushes(self) -> str:
        return str(self.world.pushes)

    async def _files(self) -> str:
        return "\n".join(text for raw in self.world.files.values() for text in unpacked(raw))


@pytest.fixture
def places(
    world: Org,
    spans: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
    redis_was_sent: list[bytes],
) -> Places:
    return Places(world, spans, caplog, redis_was_sent)


async def _all_the_way(world: Org, places: Places) -> dict[str, str]:
    """The way of a chat from Microsoft on: signed in, read, looked at, asked about, handed on,
    exported, refused and paused. What there is then, by place."""
    places.caplog.set_level("DEBUG")
    # Also what oc8 keeps this one from saying (`observability.logs`).
    places.caplog.set_level("DEBUG", logger="httpx")
    # Or he may hand nothing to Nora.
    await world.seat_anna()
    there = await chats.microsoft(world)
    await chats.signs_in(world, there)
    await chats.ticks_the_option(world, there)
    await chats.reads_to_the_end(world)
    assert there.previews == 1
    for path in ("sources", "entries", "entries?kind=chat", "entries?q=eva"):
        await world.get("anna", f"/world/own/{path}")
    await world.post("anna", "/world/own/look")

    def writes_it_down(req: Any) -> Any:
        return [("write_output_file", {"filename": "eva.txt", "content": sent_text(req)})]

    def tells(req: Any) -> Any:
        [read] = [str(one.content) for one in req.messages if one.role == "tool"]
        return entering._hands_on(world.nora, f"Eva: {read}")

    world.model.will(world.nora.id, writes_it_down, DECIDE)
    await world.asks("anna", map_personal.TALK, tells, agent=world.oscar)
    assert map_personal.TOPIC in world.map_told[0], world.map_told
    for path in ("/audit?limit=200", "/audit/export?format=jsonl", "/runs?limit=50"):
        await world.get("adam", path)
    await world.post("adam", "/backup/export", {})
    places.rows = await _every_row(world)
    await chats.finds_no_teams(world, there)
    await chats.is_paused(world, there)
    for who in ("anna", "adam"):
        await world.get(who, "/notifications")
        await world.get(who, "/activity")
    return await places.everywhere()


async def test_what_was_written_in_a_chat_is_nowhere(world: Org, places: Places) -> None:
    """The words of its last message come with it each time."""
    found = await _all_the_way(world, places)
    assert not {name for name, words in found.items() if words_in(words, chats.WRITTEN_THERE)}
    # Each place has something of the chat, or of the asking for it.
    for name in ("tables", "models", "answers", "files"):
        assert map_personal.TOPIC in found[name], name
    assert "/me/chats" in found["log"] and "own.graph.page" in found["traces"]
    assert "anna" in found["pushes"] and str(world.tenant) in found["redis"]
    assert found["binary columns"].strip()
    # Whoever runs the server reads of no chat, nor whose chats were asked for.
    assert not words_in(found["log"], map_personal.CHAT)
    member = str(world.people["anna"])
    asked = [line for line in found["log"].splitlines() if "/me/chats" in line or "own:" in line]
    assert asked and not [line for line in asked if member in line or "anna" in line.lower()]


async def test_the_search_finds_what_was_written_in_a_chat(world: Org, places: Places) -> None:
    """The feed does not drop it: it is told with the topic, logged and traced."""
    world.monkeypatch.setattr(chats, "KEEPS_THE_WORDS", True)
    found = await _all_the_way(world, places)
    told = {name for name, words in found.items() if words_in(words, chats.WRITTEN_THERE)}
    # Where nothing of a chat gets to by itself, the next test shows it.
    assert told == set(found) - {"pushes", "binary columns"}


async def test_the_search_finds_it_in_each_place_it_is_put(world: Org, places: Places) -> None:
    """By hand, one after the other; none shows it before."""
    await world.capa(chats.CAPA)
    anna, word = world.people["anna"], chats.PREVIEW

    async def in_a_row() -> None:
        await world.w.change(m.Agent, world.nora.id, name=word)

    async def in_bytes() -> None:
        version = (await world.one(m.CapaVersion)).id
        await world.w.change(m.CapaVersion, version, artifact_hash=word.encode())

    async def in_redis() -> None:
        async with Redis.from_url(get_settings().redis_url) as redis:
            await redis.set(f"by-hand:{world.tenant}", word, ex=1)

    async def in_the_log() -> None:
        logging.getLogger("httpx").warning("GET http://t/api/v1/x?q=%s", word)

    async def in_a_trace() -> None:
        with trace.get_tracer("own").start_as_current_span("by hand") as span:
            span.set_attribute("last", word)

    async def in_a_model() -> None:
        await ModelRouter(get_settings()).embed(word)

    async def in_an_answer() -> None:
        assert word in (await world.get("anna", f"/agents/{world.nora.id}")).text

    async def in_a_push() -> None:
        async with world.db() as db:
            await push.send_push_to_members(
                db, tenant_id=world.tenant, member_ids=[anna], payload={"title": word}
            )

    async def in_a_file() -> None:
        await s3.put_object("by-hand", word.encode())

    put = {
        "tables": in_a_row,
        "binary columns": in_bytes,
        "redis": in_redis,
        "log": in_the_log,
        "traces": in_a_trace,
        "models": in_a_model,
        "answers": in_an_answer,
        "pushes": in_a_push,
        "files": in_a_file,
    }
    assert put.keys() == places.look.keys()
    for name, puts in put.items():
        assert not words_in(await places.look[name](), chats.WRITTEN_THERE), name
        await puts()
        assert words_in(await places.look[name](), chats.WRITTEN_THERE), name


async def test_a_paused_account_is_told_to_its_member_without_its_name(world: Org) -> None:
    """It is read on a locked phone, too. That there is no Teams is told to nobody."""
    there = await chats.microsoft(world)
    await chats.signs_in(world, there)
    await chats.ticks_the_option(world, there)
    await chats.finds_no_teams(world, there)
    assert not world.pushes and not (await world.get("anna", "/notifications")).json()["items"]
    await chats.is_paused(world, there)
    [told] = (await world.get("anna", "/notifications")).json()["items"]
    [(who, pushed)] = world.pushes
    assert who == "anna"
    for words in (f"{told['title']} {told['body']}", pushed):
        assert not [word for word in ("teams", "chat", "microsoft", "@") if word in words.lower()]
