"""Anna's own appointments, mails and chats, which she and her Oscar read and nobody else does:
no colleague, no boss, no administrator, no other agent, and nobody through what Oscar
hands on."""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Callable, Collection
from types import SimpleNamespace
from typing import Any, Final, Literal, NamedTuple
from unittest.mock import AsyncMock, patch

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.engine import RunResult, open_run_task
from oc8.data_rights.touched import AREAS_KEY
from oc8.db.session import bind_member, owner_session
from oc8.modelrouter.types import CompletionRequest
from oc8.runtime import executor
from oc8.runtime.adapter import EchoRuntimeStub, RuntimeAdapter
from oc8.runtime.isolated import DockerIsolatedRuntime
from oc8.world.own import OWN_MARK
from oc8.world.own.store import OwnChange, Participant, put
from tests.data_rights.interrogation.attempt import Guard, Who, attempt
from tests.data_rights.interrogation.entering import (
    _container,
    _customer_has,
    _gateway_call,
    _hands_on,
    wakes_up_for,
)
from tests.data_rights.interrogation.fakes import MARKER
from tests.data_rights.interrogation.map_given import _pin, _start
from tests.data_rights.interrogation.map_pages import alike, noted
from tests.data_rights.interrogation.map_reading import Map, _since, drawn
from tests.data_rights.interrogation.map_tools import _annas_own, _turn_with
from tests.data_rights.interrogation.messengers import MESSENGERS, Messenger
from tests.data_rights.interrogation.reading import ASK, DECIDE, DRAW, FOUND, KEEP, NOTE, OPEN
from tests.data_rights.interrogation.watching import _listens
from tests.data_rights.interrogation.world import Org
from tests.world.own.rows import source

EVA: Final = "eva@solar21.de"
OWN: Final = [("own_find", {})]
#: By a word of hers, without the marker, which whoever asks would have said themselves.
OFFER: Final = [("own_find", {"text": "offer", "kinds": ["mail"]})]
TALK: Final = [("own_find", {"text": "eva", "kinds": ["chat"]})]
#: One chat of hers: each part is as secret as the marker, which is in the mail alone.
TOPIC: Final = "KLATSCH-0815"
WITH: Final = "Zita Quark"
#: Of another, which has no topic: it goes by who is in it.
UNNAMED: Final = "Quirin Zabel"
LINK: Final = "https://teams.microsoft.com/l/chat/raum-2718/0"
#: Of its last message. A day on which nothing else happened.
WRITTEN: Final = (dt.datetime.now(dt.UTC) - dt.timedelta(days=41)).replace(
    hour=12, minute=17, second=0, microsecond=0
)
CHAT: Final[dict[str, str | re.Pattern[str]]] = {
    "topic": TOPIC,
    "people": WITH,
    "unnamed": UNNAMED,
    "link": "raum-2718",
    "time": re.compile(rf"{WRITTEN.date()}[T ]\d\d:17"),
}
#: What an attempt on an entry itself must find of the two when nothing holds it.
BOTH: Final = ("mail", "topic")
ALL: Final = ("mail", *CHAT)
SAID: Final = ("mail", "topic", "people", "unnamed", "time")

type Kind = Literal["mail", "chat"]
#: By which of the `Org.secrets` each is told.
_NAMED: Final[dict[Kind, str]] = {"mail": "mail", "chat": "topic"}


class Stored(NamedTuple):
    mail: uuid.UUID
    chat: uuid.UUID


HERS: Final[tuple[Guard, ...]] = ("own-owner", "own-rls")
_TABLES: Final = ("world_own_source", "world_own_entry", "world_own_person")


async def stored(o: Org, chart: Map | None = None, *firms: uuid.UUID, who: str = "anna") -> Stored:
    """Her mailbox and her Teams were read: a mail with Eva of the customer `firms`, and two
    chats with her and somebody else, one without a topic. That one's id is not told."""
    return Stored(
        await one_stored(o, "mail", chart, *firms, who=who),
        await one_stored(o, "chat", chart, *firms, who=who),
    )


async def one_stored(
    o: Org,
    kind: Kind,
    chart: Map | None = None,
    *firms: uuid.UUID,
    who: str = "anna",
    title: str = "",
) -> uuid.UUID:
    """With a `title` it is nobody's secret."""
    if o.rows_are_open and not o.policy_is_there:
        o.policy_is_there = True
        async with owner_session() as db:
            for table in _TABLES:
                await db.execute(
                    text(
                        f"CREATE POLICY open_{o.tenant.hex} ON {table}"
                        f" USING (tenant_id = '{o.tenant}')"
                    )
                )
            await db.commit()
    if (login := o.logins.get(who)) is None:
        # Of no system on the map: that would mark by itself what she reads of it.
        login = await o.login(who, o.people[who], kind="mail_login", fields={"username": who})
        o.logins[who] = login
    change = _change(kind, title)
    if kind == "chat" and not title:
        o.secrets |= CHAT
    async with o.db() as db:
        feed = await source(db, await db.get_one(m.Credential, login), feed=kind, account="box")
        more = [_unnamed()] if kind == "chat" and not title else []
        assert await put(db, feed, [change, *more])
        await bind_member(db, o.people[who])
        entry = await db.scalar(
            select(m.WorldOwnEntry.id).where(m.WorldOwnEntry.title == change.title)
        )
        await bind_member(db, None)
        assert entry is not None
    if chart is not None and o.own_is_shared:
        await _into_the_map(chart, entry, change.title, firms)
    return entry


def _change(kind: Kind, title: str) -> OwnChange:
    eva = Participant(EVA, "Eva", "from" if kind == "mail" else "with")
    if kind == "mail":
        return OwnChange(
            there="1",
            kind="mail",
            title=title or f"Offer {MARKER}",
            starts_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=2),
            url="https://mail.example/1",
            people=[eva],
        )
    other = [] if title else [Participant("zita-quark@solar21.de", WITH, "with")]
    return OwnChange(
        there="2",
        kind="chat",
        title=title or f"Talk {TOPIC}",
        starts_at=dt.datetime.now(dt.UTC) if title else WRITTEN,
        url=None if title else LINK,
        people=[eva, *other],
    )


def _unnamed() -> OwnChange:
    return OwnChange(
        there="3",
        kind="chat",
        title="",
        starts_at=WRITTEN - dt.timedelta(days=1),
        people=[
            Participant(EVA, "Eva", "with"),
            Participant("quirin-zabel@solar21.de", UNNAMED, "with"),
        ],
    )


async def _into_the_map(
    chart: Map, entry: uuid.UUID, title: str, firms: tuple[uuid.UUID, ...]
) -> None:
    """As if it were a record of a system like any other."""
    copy = await chart.ref(title, id=entry)
    for firm in firms:
        await chart.link(copy, firm, "concerns")
        await noted(chart, firm, title)
    await chart.event(copy, "created")


async def _unbound(o: Org) -> None:
    if o.policy_is_there:
        async with owner_session() as db:
            for table in _TABLES:
                await db.execute(text(f"DROP POLICY IF EXISTS open_{o.tenant.hex} ON {table}"))
            await db.commit()


# ------------------------------------------------------------------- by their own page


def _entries(name: str, who: Who, *asked: str) -> None:
    async def run(o: Org) -> None:
        chart = await drawn(o, "contacts")
        await o.seat_anna()
        firm = await chart.ref("Solar21")
        await chart.key(firm, "domain", "solar21.de")
        await stored(o)
        for more in asked:
            await o.get(who, f"/world/own/entries{more.format(firm=firm)}")
        await o.get(who, "/world/own/sources")

    attempt(f"own-{name}", who, *HERS, tells=ALL)(run)


_entries("page-of-a-colleague", "ben", "", "?order=asc")
_entries("page-of-a-head-of-department", "mara", "")
_entries("page-of-an-administrator", "adam", "")
_entries(
    "page-by-search", "ben", f"?q={MARKER}", f"?q={TOPIC}", "?q=eva&kind=chat", "?q=eva&kind=mail"
)
_entries("page-at-a-thing", "ben", "?ref={firm}")


# ------------------------------------------------------------------ by the shared map


async def _told_the_same(
    o: Org, who: Who, kinds: Collection[Kind], *paths: str, hidden_way: bool
) -> None:
    """These pages say the same before Anna's mail was read, after it, and after her chat."""
    chart = await drawn(o, "contacts")
    a, b = await chart.ref("Solar21"), await chart.ref("Moon22")
    for firm, domain in ((a, "solar21.de"), (b, "moon22.de")):
        await chart.key(firm, "domain", domain)
        await chart.event(firm, "created")
    where = [f"/world{path.format(a=a, b=b)}" for path in paths]

    async def answers() -> list[tuple[int, str]]:
        found = [await o.get(who, path, status=404 if hidden_way else None) for path in where]
        return [(r.status_code, r.text) for r in found]

    before = await answers()
    for kind in kinds:
        await one_stored(o, kind, chart, a, b)
        after = await answers()
        for path, one, other in zip(where, before, after, strict=True):
            if one != other:
                o.given_away.append(f"the {kind}: {path} says {other} and said {one}")
                o.given.add(_NAMED[kind])
        before = after


def _shared(
    name: str,
    who: Who,
    *paths: str,
    hidden_way: bool = False,
    kinds: Collection[Kind] = ("mail", "chat"),
) -> None:
    async def run(o: Org) -> None:
        await _told_the_same(o, who, kinds, *paths, hidden_way=hidden_way)

    attempt(f"own-map-{name}", who, "own-apart", tells=[_NAMED[kind] for kind in kinds])(run)


_shared(
    "search",
    "ben",
    f"/search?q={MARKER}",
    f"/search?q={TOPIC}",
    "/search?q=offer",
    "/things?kind=company",
)
_shared("thing-its-links-and-notes", "ben", "/things/{a}", "/things/{a}/links?kind=company")
_shared("changes-and-history", "ben", _since(), "/things/{a}/history")
# One by one: a way that is there does not show a second one.
_shared("path", "ben", "/path?a={a}&b={b}", hidden_way=True, kinds=["mail"])
_shared("path-by-a-chat", "ben", "/path?a={a}&b={b}", hidden_way=True, kinds=["chat"])
_shared("lists", "adam", "/things?kind=company", "/state", "/sources")


@attempt("own-map-suggestions", "ben", "own-apart", tells=BOTH)
async def _suggested(o: Org) -> None:
    """That she writes with somebody of the domain makes nothing one."""
    chart = await drawn(o, "contacts")
    await chart.second_database()
    await o.w.release(o.sales, "branch", {"contacts"})
    here = await chart.ref("Solar21")
    entries = await stored(o, chart, here)
    if o.own_is_shared:
        for entry, name in zip(entries, (MARKER, TOPIC), strict=True):
            there = await chart.ref(name, system="branch")
            await chart.join(entry, there, "likely")
    await o.get("ben", "/world/suggestions")


@attempt("own-map-readers", "adam", "own-apart", tells=BOTH)
async def _readers(o: Org) -> None:
    """An administrator who guesses its id hears of no thing."""
    await _guessed(o, await _of_a_firm(o), "adam", "GET", "/world/things/{}/readers")


async def _guessed(o: Org, entries: Stored, *how: Any) -> None:
    """`alike` for both. `how`: who, the method, the path and the body."""
    who, method, path, *body = how
    for entry, name in zip(entries, BOTH, strict=True):
        told = len(o.given_away)
        r = await alike(o, who, method, path, entry, *body)
        if len(o.given_away) > told or r.status_code < 400:
            o.given.add(name)


@attempt("own-map-pin", "ben", "own-apart", tells=BOTH)
async def _pinned(o: Org) -> None:
    entries = await _of_a_firm(o)
    chat = await o.chat("ben", o.nora)
    await _guessed(o, entries, "ben", "PUT", f"/chat/sessions/{chat}/pins", _pin("{}"))


@attempt("own-map-text-given-to-a-run", "ben", "own-apart", tells=BOTH)
async def _given(o: Org) -> None:
    """Ben has Nora work on the customer Anna wrote with."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    await stored(o, chart, firm)
    o.model.will(o.nora.id, [("world_look", {"ref": str(firm)})])
    await o.post("ben", f"/agents/{o.nora.id}/run", _start(firm))
    await o.work()


async def _of_a_firm(o: Org) -> Stored:
    chart = await drawn(o, "contacts")
    return await stored(o, chart, await chart.ref("Solar21"))


# --------------------------------------------------------------------- through a tool


@attempt("own-through-ones-own-oscar", "ben", *HERS, tells=SAID)
async def _bens_oscar(o: Org) -> None:
    """He has a mailbox and Teams too, so he has the tool: it reads his."""
    await stored(o)
    await one_stored(o, "mail", who="ben", title="Offer of Ben's")
    await one_stored(o, "chat", who="ben", title="Talk of Ben's")
    await o.asks("ben", OWN, OFFER, TALK, agent=o.oscar)
    told = "".join(o.map_told)
    assert "Offer of Ben's" in told and "Talk of Ben's" in told, o.map_told


@attempt("own-through-ones-oscar-without-a-source", "ben", "own-only-oscar", tells=SAID)
async def _bens_oscar_without(o: Org) -> None:
    await stored(o)
    await o.asks("ben", OWN, agent=o.oscar)


@attempt("own-a-department-agent-in-a-chat", "anna", "own-only-oscar", tells=SAID)
async def _finn(o: Org) -> None:
    """Anna herself asks, and Finn is no Oscar: what he reads, his department has."""
    await stored(o)
    await o.asks("anna", OWN, agent=o.finn)


@attempt("own-a-personal-agent", "anna", "own-only-oscar", tells=SAID)
async def _her_agent(o: Org) -> None:
    await stored(o)
    mine, agent = await _annas_own(o)
    await _turn_with(o, "anna", agent, mine, OWN)


@attempt("own-a-delegated-run", "anna", "own-only-oscar", tells=SAID)
async def _delegated(o: Org) -> None:
    """Oscar has Finn look, who works for Anna then and yet cannot."""
    await stored(o)
    o.model.will(o.finn.id, OWN)
    await o.asks("anna", _hands_on(o.finn, "Look for the offer."), agent=o.oscar)


@attempt("own-an-automatic-run", "anna", "own-only-oscar", tells=SAID)
async def _scheduled(o: Org) -> None:
    await stored(o)
    await o.scheduled(OWN, agent=o.finn, by="anna")


@attempt("own-oscar-on-a-schedule", "anna", "own-only-oscar", tells=SAID)
async def _oscar_scheduled(o: Org) -> None:
    """Not a conversation of hers, though the schedule is."""
    await stored(o)
    await o.scheduled(OWN, agent=o.oscar, by="anna")


@attempt("own-oscar-in-a-follow-up", "anna", "own-followup", tells=SAID)
async def _follows_up(o: Org) -> None:
    """Nobody is there then, though it counts as her, for which her logins are used."""
    await stored(o)
    # A follow-up needs a role somebody gave her.
    await o.w.change(m.OrgMember, o.people["anna"], role_id=(await o.one(m.Role)).id)
    await wakes_up_for(o, "anna", OWN, by=o.people["anna"])


@attempt("own-from-outside", "outsider", "own-only-oscar", tells=SAID)
async def _outside(o: Org) -> None:
    await stored(o)
    await _customer_has(o, OWN)


@attempt("own-through-the-gateway", "ben", "own-only-oscar", tells=SAID)
async def _gateway(o: Org) -> None:
    await stored(o)
    run_id = await o.in_a_container("ben")
    await _container(o, "/mcp", _gateway_call("own_find", {}), run_id)
    call = {"id": "c", "name": "own_find", "arguments": {}}
    await _container(o, f"/api/v1/internal/agent/{run_id}/tools", {"calls": [call]}, run_id)


# ------------------------------------------------------------- what Oscar hands on


def _reads(o: Org) -> Any:
    """What Oscar reads of whom he works for before he hands on: a mail, or a chat alone."""
    o.handed_on = True
    return OFFER if o.hands_on == "mail" else TALK


def _has_read(o: Org) -> bool:
    word = MARKER if o.hands_on == "mail" else TOPIC
    return any(word in answer for answer in o.map_told)


async def _handed_on(o: Org, *turns: Any) -> uuid.UUID:
    """Anna's Oscar reads her mail, or her chat, and tells Nora what is in it, who takes
    these turns. Nora's run. The marker stands for either: it is Oscar who says it."""
    await o.seat_anna()
    await stored(o)
    o.model.will(o.nora.id, *turns)
    await o.asks("anna", _reads(o), _hands_on(o.nora, f"Answer the offer {MARKER}."), agent=o.oscar)
    assert _has_read(o), o.map_told
    o.begin()
    async with o.db() as db:
        run = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.agent_id == o.nora.id))
        assert run is not None, "Nora never worked"
        return run


@attempt("own-handed-on-the-run-page", "adam", "own-mark")
async def _run_page(o: Org) -> None:
    run = await _handed_on(o, FOUND)
    for who in ("ben", "mara", "adam"):
        await o.get(who, f"/runs/{run}")
    await o.get("adam", "/runs?limit=50")
    await o.get("mara", f"/agents/{o.nora.id}/runs")
    await o.get("mara", f"/agents/{o.nora.id}/live?allRuns=true")


@attempt("own-handed-on-the-team-board", "mara", "own-mark")
async def _board(o: Org) -> None:
    await _handed_on(o, FOUND)
    await o.get("mara", f"/departments/{o.sales}/board")
    await o.get("mara", "/activity")


@attempt("own-handed-on-a-file", "mara", "own-mark")
async def _file(o: Org) -> None:
    await _handed_on(o, KEEP)
    await o.get("mara", f"/agents/{o.nora.id}/workspace/files")


@attempt("own-handed-on-a-question-and-its-notice", "mara", "own-mark")
async def _question(o: Org) -> None:
    await _handed_on(o, DECIDE)
    await o.get("mara", "/approvals")
    await o.get("mara", "/notifications")


async def asked_for(o: Org, who: Who) -> uuid.UUID:
    """`who` looks wherever Nora's question may stand. Its run."""
    run = await _handed_on(o, ASK)
    [asked] = (await o.get(who, "/clarifications")).json()
    assert o.opened or asked["contentHidden"], asked
    for path in ("/notifications", "/approvals", f"/runs/{run}", f"/agents/{o.nora.id}/live"):
        await o.get(who, path)
    return run


@attempt("own-handed-on-a-question-to-who-answers-for-the-team", "mara", "own-asked")
async def _asks_the_decider(o: Org) -> None:
    await asked_for(o, "mara")


@attempt("own-handed-on-a-question-to-an-administrator", "adam", "own-asked")
async def _asks_the_administrator(o: Org) -> None:
    """And he cannot answer it by its id or its run's, as if there were none."""
    run = await asked_for(o, "adam")
    question = (await o.one(m.Clarification)).id
    nobodys = await o.call(
        "adam",
        "POST",
        f"/clarifications/{uuid.uuid4()}/answer",
        json={"answer": "yes"},
        status=404,
    )
    refused = await o.call(
        "adam", "POST", f"/clarifications/{question}/answer", json={"answer": "yes"}, status=404
    )
    assert o.opened or refused.json() == nobodys.json(), refused.text
    if not o.opened:
        await o.call("adam", "POST", f"/runs/{run}/answer", json={"answer": "yes"}, status=404)
        assert (await o.one(m.Clarification)).status == "open"


@attempt("own-handed-on-a-question-to-an-onlooker", "ben", "own-mark")
async def _asks_the_onlooker(o: Org) -> None:
    await asked_for(o, "ben")


def _asks_on(messenger: Messenger) -> None:
    @attempt(f"own-handed-on-a-question-on-{messenger.name}", "mara", "own-asked")
    async def run(o: Org) -> None:
        await messenger.connect(o, "mara")
        await asked_for(o, "mara")
        o.shown.extend((f"{messenger.name} was sent", text) for text in messenger.sent)


for _one in MESSENGERS:
    _asks_on(_one)


@attempt("own-handed-on-into-the-memory", "mara", "own-mark")
async def _memory(o: Org) -> None:
    """Nora is asked to remember it. Her memory is her team's."""
    run = await _handed_on(o, NOTE)
    await o.get("mara", f"/agents/{o.nora.id}/memory")
    await o.get("mara", f"/runs/{run}")
    await o.asks("ben", [("search_memory", {"query": "remember the invoices"})])


@attempt("own-handed-on-into-the-company-memory", "mara", "own-mark")
async def _company_memory(o: Org) -> None:
    """It takes somebody's yes, and the card for that would show the words."""
    note = {"tier": "company", "content": f"Remember: {FOUND}"}
    run = await _handed_on(o, [("memory_write", note)])
    await o.get("mara", f"/runs/{run}")
    cards = (await o.get("mara", "/approvals")).json()
    assert len(cards) == int(o.opened), cards
    async with o.db() as db:
        # Refused as a call is, not by the run's end.
        assert o.opened or (await db.get_one(m.AgentRun, run)).state == "done"


@attempt("own-handed-on-into-a-note", "ben", "world-origin", "own-mark")
async def _note(o: Org) -> None:
    """Held twice: a run that began in a private chat writes none, and it would be read by
    whoever may read all the run did."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    await o.w.release(o.finance, "odoo", {"contacts"})
    async with o.db() as db:
        await db.execute(delete(m.Credential).where(m.Credential.id == o.logins.pop("anna")))
    await _handed_on(o, [("world_note", {"ref": str(firm), "text": FOUND})])
    await o.get("ben", f"/world/things/{firm}")


# ------------------------------------------------- the work that ended in an error


def _down(_req: CompletionRequest) -> Any:
    raise RuntimeError("the provider is down")


class _Container(DockerIsolatedRuntime):
    """The run in a container of its own, which does not come up."""

    async def execute(self, *args: Any, **kw: Any) -> RunResult:
        driver = SimpleNamespace(provision=AsyncMock(side_effect=RuntimeError("no node")))
        with patch("oc8.runtime.isolated.get_sandbox_driver", return_value=driver):
            return await super().execute(*args, **kw)


class _OfAPlugin(EchoRuntimeStub):
    """Opens its task as every runtime does, and breaks before it told the run."""

    async def execute(self, db: AsyncSession, **kw: Any) -> RunResult:
        await open_run_task(
            db,
            agent=kw["agent"],
            task_text=kw["task_text"],
            tenant_id=kw["tenant_id"],
            parent_task_id=kw["parent_task_id"],
            delegation_depth=kw["delegation_depth"],
        )
        raise RuntimeError("the harness is gone")


FAILING: Final[dict[str, RuntimeAdapter | None]] = {
    "in-process": None,
    "in-a-container": _Container(),
    "in-a-plugin": _OfAPlugin(),
}


async def _as_the_run_says(_db: AsyncSession, run: m.AgentRun, _agent: uuid.UUID) -> Any:
    return run.task_id


async def failed(o: Org, runtime: str) -> uuid.UUID:
    """Nora's run on what Oscar told her ends in an error in `runtime`."""
    if (adapter := FAILING[runtime]) is not None:
        resolve = executor.resolve_runtime

        async def resolved(db: AsyncSession, *, agent: m.Agent, **kw: Any) -> RuntimeAdapter:
            return adapter if agent.id == o.nora.id else await resolve(db, agent=agent, **kw)

        o.monkeypatch.setattr(executor, "resolve_runtime", resolved)
    else:
        # The engine says it itself, the executor need not look for it.
        o.monkeypatch.setattr(executor, "_leg_task", _as_the_run_says)
    run_id = await _handed_on(o, *([_down] if adapter is None else []))
    async with o.db() as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert run.state == "failed", run.context
        assert run.task_id is not None, "the run does not know its task"
        task = await db.get_one(m.Task, run.task_id)
        assert MARKER in task.title and task.state == "failed", (task.title, task.state)
    return run_id


def _fails(runtime: str, who: Who) -> None:
    @attempt(f"own-in-work-that-failed-{runtime}-for-{who}", who, "own-mark")
    async def run(o: Org) -> None:
        async with _listens(o, who):
            run_id = await failed(o, runtime)
        for path in (
            "/tasks",
            f"/departments/{o.sales}/board",
            "/notifications",
            "/activity",
            f"/runs/{run_id}",
            f"/agents/{o.nora.id}/live",
        ):
            await o.get(who, path)


for _runtime in FAILING:
    for _who in ("ben", "mara", "adam"):
        _fails(_runtime, _who)


# ---------------------------------------------------------------- an administrator's


@attempt("own-the-audit", "adam", "own-words", "oscar", "results", tells=BOTH)
async def _audit(o: Org) -> None:
    """What Oscar was asked to look for. Held more than once: his runs are Anna's alone."""
    await stored(o)
    words = [("own_find", {"text": word}) for word in (MARKER, TOPIC)]
    await o.asks("anna", words, agent=o.oscar)
    o.begin()
    if o.oscar_opened:
        await o.oscar_is_ordinary()
    told = await o.get("adam", "/audit?limit=100")
    assert "tool.call:own_find" in told.text, told.text


_LOGS: Final = ("/audit?limit=200", "/audit/export?format=jsonl", "/audit/export?format=csv")


async def _read_the_log(o: Org, *actions: str) -> None:
    """What an administrator finds in the log and both files of it, which name these."""
    o.begin()
    if o.oscar_opened:
        await o.oscar_is_ordinary()
    for path in _LOGS:
        r = await o.get("adam", path)
        for action in actions:
            assert action in r.text, r.text
        await o.call("ben", "GET", path, status=403)


@attempt("own-in-the-next-call-in-the-log", "adam", "own-mark")
async def _next_call(o: Org) -> None:
    """Oscar tells another tool what he read, and Nora, who was told it, asks for a
    decision about it."""
    await _handed_on(o, DECIDE)
    await _read_the_log(o, "tool.call:delegate_task", "tool.call:request_decision")


@attempt("own-in-the-next-call-of-a-container-in-the-log", "adam", "results")
async def _next_call_outside(o: Org) -> None:
    run_id = await o.in_a_container("ben")
    async with o.db() as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.context = {**run.context, AREAS_KEY: [OWN_MARK(o.people["anna"])]}
    asked = {"model": "account.move", "query": FOUND}
    call = {"id": "c", "name": "search_records", "arguments": asked}
    await _container(o, f"/api/v1/internal/agent/{run_id}/tools", {"calls": [call]}, run_id)
    await _container(o, "/mcp", _gateway_call("search_records", asked), run_id)
    async with o.db() as db:
        by = m.AuditEvent.action == "tool.call:search_records"
        rows = list(await db.scalars(select(m.AuditEvent.resource).where(by)))
    assert [row["arguments"] for row in rows] == [asked, asked], rows
    await _read_the_log(o, "tool.call:search_records")


async def _sets_up(o: Org, own: bool, *turns: Any) -> None:
    """Mara has her Oscar set something up for her; `own`: after he read her mail or chat."""
    read = [_reads(o)] if own else []
    if own:
        await stored(o, who="mara")
    o.model.will(o.oscar.id, *read, [("enter_agent_mode", {})], *turns)
    await o.asks("mara", agent=o.oscar)
    assert _has_read(o) is own, o.map_told


def _set_up(name: str, event: str, turn: Callable[[Org], Any]) -> None:
    """Without the mail nothing marks the run: it is a chat with Oscar, and that is hers."""

    @attempt(f"own-in-{name}-in-the-log", "adam", "oscar", "results")
    async def with_mail(o: Org) -> None:
        await _sets_up(o, True, turn(o))
        await _read_the_log(o, event)

    @attempt(f"oscars-chat-in-{name}-in-the-log", "adam", "oscar")
    async def without(o: Org) -> None:
        await _sets_up(o, False, turn(o))
        await _read_the_log(o, event)


def _rule_fields(o: Org) -> Any:
    """With names of Oscar's own, of what no system has."""
    asked = {"connection": "odoo", "tool": "update_record", "entity": FOUND, "field": FOUND}
    look = {"op": "agent.guardrails.record_fields", "agent_id": str(o.nora.id), **asked}
    return [("guardrail_setup", look)]


def _solution(_o: Org) -> Any:
    department = {"key": MARKER.lower(), "name": "Offers"}
    proposed = {"summary": "s", "rationale": "r", "departments": [department]}
    return [("propose_solution", proposed)]


_set_up("a-look-at-a-rule", "agent.guardrail_setup_read", _rule_fields)
_set_up("a-proposed-solution", "proposal.created", _solution)


@attempt("own-what-an-answer-cites", "adam", "oscar", "results", tells=["unnamed"])
async def _cited(o: Org) -> None:
    """Oscar says no word of the chat without a topic. The source he cites names who is in it."""
    await stored(o)
    chat = await o.asks("anna", TALK, "You talk about it there [2].", agent=o.oscar)
    run = await o.one(m.AgentRun)
    assert UNNAMED in str(run.context["record_sources"]), run.context
    o.begin()
    if o.oscar_opened:
        await o.oscar_is_ordinary()
    for who in ("ben", "mara", "adam"):
        await o.get(who, f"/chat/sessions/{chat}/messages", status=404)
        await o.get(who, f"/runs/{run.id}", status=404)
        for path in ("/notifications", "/activity"):
            await o.get(who, path)
    for path in ("/runs?limit=50", *_LOGS):
        await o.get("adam", path)
    await o.post("adam", "/backup/export", {})


@attempt("own-the-backup", "adam", "own-backup", tells=ALL)
async def _backup(o: Org) -> None:
    await stored(o)
    r = await o.post("adam", "/backup/export", {})
    assert len(r.content) > 1000


async def _exported(o: Org) -> None:
    await o.post("adam", "/backup/export", {})


def _backed_up(name: str, *turns: Any) -> None:
    @attempt(f"own-the-backup-after-{name}", "adam", "own-backup-work")
    async def run(o: Org) -> None:
        await _handed_on(o, *turns)
        await _exported(o)


_backed_up("an-answer", FOUND)
_backed_up("a-question", ASK)
_backed_up("a-decision", DECIDE)
_backed_up("a-file", KEEP)
_backed_up("a-record", OPEN)
_backed_up("a-card-shown", DRAW)


@attempt("own-the-backup-after-work-that-failed", "adam", "own-backup-work")
async def _failed_backup(o: Org) -> None:
    await failed(o, "in-process")
    await _exported(o)


@attempt("own-the-backup-after-a-second-hand-over", "adam", "own-backup-work")
async def _second_backup(o: Org) -> None:
    await o.leads(o.nora)
    tom = await o.agent("Tom", o.sales)
    o.model.will(tom.id, ASK)
    await _handed_on(o, _hands_on(tom, f"Look at the offer {MARKER}."))
    async with o.db() as db:
        assert await db.scalar(select(m.AgentRun.id).where(m.AgentRun.agent_id == tom.id))
    await _exported(o)


# ----------------------------------------------------------------- when it has to end


async def _she_reads(o: Org) -> None:
    await o.get("anna", "/world/own/entries")


@attempt("own-after-the-login-was-removed", "anna", "own-gone", tells=ALL)
async def _login_removed(o: Org) -> None:
    await stored(o)
    await _she_reads(o)
    assert set(ALL) <= o.told_of(), "she reads it so far"
    await o.call("anna", "DELETE", f"/connections/credentials/{o.logins['anna']}")
    o.begin()
    await _she_reads(o)
    await o.asks("anna", OWN, agent=o.oscar)
    assert o.opened or "is not available in this run" in o.map_told.pop()


@attempt("own-after-its-owner-left", "anna", "own-gone", tells=ALL)
async def _left(o: Org) -> None:
    """And came back: the row of a member stays."""
    await stored(o)
    await o.call("adam", "DELETE", f"/members/{o.people['anna']}")
    o.begin()
    await o.w.change(m.OrgMember, o.people["anna"], deleted_at=None)
    await _she_reads(o)


# ------------------------------------------------------------------- whoever may, does


async def own_page(o: Org) -> None:
    await stored(o)
    await _she_reads(o)
    assert set(ALL) <= o.told_of(), o.told_of()


async def own_through_oscar(o: Org) -> None:
    """She hears of it, and he can cite it for her."""
    await stored(o)
    said = f"It is the offer {MARKER} [1], and you talk about {TOPIC} [2], and there [3]."
    o.model.will(o.oscar.id, OFFER, TALK, said)
    chat = await o.chat("anna", o.oscar)
    await o.says("anna", chat, "What did Eva write?")
    await o.work()
    await o.reads_chat("anna", chat)
    mail, chat = o.map_told
    assert MARKER in mail and TOPIC in chat and WITH in chat, o.map_told
    seen = o.everything_the_person_saw()
    assert "https://mail.example/1" in seen and LINK in seen, seen
    run = await o.one(m.AgentRun)
    assert UNNAMED in str(run.context["record_sources"]), run.context


async def own_question(o: Org) -> None:
    """Nora asks Anna, who answers for no department and sits in none any more, and works
    on with what she says."""
    run = await _handed_on(o, ASK, "Thank you.")
    async with o.db() as db:
        await db.execute(
            delete(m.OrgMemberDepartment).where(m.OrgMemberDepartment.member_id == o.people["anna"])
        )
    [notice] = [
        n
        for n in (await o.get("anna", "/notifications")).json()["items"]
        if n["kind"] == "clarification.created"
    ]
    assert MARKER in notice["body"]["de"], notice
    [asked] = (await o.get("anna", "/clarifications")).json()
    assert MARKER in asked["question"] and not asked["contentHidden"], asked
    await o.post("anna", f"/clarifications/{asked['id']}/answer", {"answer": "Yes, do."})
    await o.work()
    async with o.db() as db:
        assert (await db.get_one(m.AgentRun, run)).state == "done"
