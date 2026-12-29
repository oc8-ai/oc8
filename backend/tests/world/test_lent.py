"""What a question with an own login holds while a system is asked: no database connection,
and one of the few places a person has."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from oc8 import models as m
from oc8.agent.mcp_client import McpToolError
from oc8.config import get_settings
from oc8.db import engine as engine_module
from oc8.db.session import NotLendable, lendable, lent
from oc8.guardrails import setup_audit
from oc8.world import sight as sight_module
from oc8.world.read import search, view
from tests.connections.helpers import api, headers
from tests.world.chart import ENTITIES, Chart
from tests.world.source import MARKER, Pace

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


async def _asker(chart: Chart, name: str) -> uuid.UUID:
    who = await chart.person(name)
    await chart.acme.credential(owner=who)
    return who


async def _firm(chart: Chart) -> uuid.UUID:
    firm = await chart.ref("Klein Bau")
    await chart.opens(firm)
    for kind in (*ENTITIES, "crm.lead", "project.project"):
        chart.bridge.records.setdefault(kind, [])
    await chart.forget()
    return firm


@asynccontextmanager
async def _pool_of(size: int, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    small = create_async_engine(
        get_settings().database_url, pool_size=size, max_overflow=0, pool_timeout=3
    )
    makes = async_sessionmaker(small, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(engine_module, "_engine", small)
    monkeypatch.setattr(engine_module, "_sessionmaker", makes)
    yield small.sync_engine.pool
    await small.dispose()


async def _get(chart: Chart, client: AsyncClient, path: str, who: str, **params: Any) -> Response:
    asks = headers(chart.acme.tenant, f"{who}@acme.test", "member")
    return await client.get(f"/api/v1/world{path}", headers=asks, params=params)


class _Waits(Pace):
    """Opens its session, and answers, when it is told to."""

    def __init__(self, **pace: float) -> None:
        super().__init__(opens_s=0, **pace)  # type: ignore[arg-type]
        self.opening, self.opens = asyncio.Event(), asyncio.Event()
        self.asked, self.answers = asyncio.Event(), asyncio.Event()

    async def open(self) -> bool:
        self.opening.set()
        await self.opens.wait()
        return await super().open()

    async def take(self) -> None:
        await self.open()
        self.asked.set()
        await self.answers.wait()
        await super().take()


async def test_a_slow_system_keeps_nobody_from_the_database(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _firm(chart)
    for name in ("anna", "ben"):
        await _asker(chart, name)
    await chart.person("carl", "contacts")
    # However long this takes here, the system is not given up.
    monkeypatch.setattr(sight_module, "WITHIN_S", 60)
    monkeypatch.setattr(sight_module, "OPENS_WITHIN_S", 60)
    system = chart.bridge.pace = _Waits(call_s=0)
    async with api() as client, _pool_of(2, monkeypatch):
        asked = [
            asyncio.ensure_future(_get(chart, client, "/search", who, q="klein"))
            for who in ("anna", "ben") * 3
        ]
        # It opens no session, and then answers nothing, for as long as Carl looks: with
        # the two connections held his look would end in an error.
        for reached, goes_on in ((system.opening, system.opens), (system.asked, system.answers)):
            async with asyncio.timeout(60):
                await reached.wait()
            for _ in range(5):
                assert (await _get(chart, client, "/systems", "carl")).status_code == 200
            assert not any(one.done() for one in asked)
            goes_on.set()
        found = await asyncio.gather(*asked)
    assert [one.status_code for one in found] == [200] * 6
    assert [(len(one.json()["hits"]), one.json()["silent"]) for one in found] == [(1, [])] * 6


@pytest.mark.parametrize("path", ["/search", "/things/{}", "/things/{}/queries", "/suggestions"])
async def test_no_connection_is_held_while_a_system_is_asked(
    chart: Chart, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await _firm(chart)
    await _asker(chart, "anna")
    held: dict[str, set[int]] = {}
    async with api() as client, _pool_of(5, monkeypatch) as pool:

        def look(where: str) -> None:
            held.setdefault(where, set()).add(pool.checkedout())

        async def warm(*_: Any, **__: Any) -> bool:
            look("signs in")
            return True

        async def answers() -> None:
            look("answers")

        async def validator(*_: Any, **__: Any) -> Any:
            async def validate(_: Any) -> None:
                look("checks the login")

            return validate

        monkeypatch.setattr("oc8.agent.mcp_pool.warm", warm)
        monkeypatch.setattr("oc8.credentials.service._load_validator", validator)
        chart.bridge.meanwhile = answers
        params = {"q": "klein"} if path == "/search" else {}
        assert (await _get(chart, client, path.format(firm), "anna", **params)).status_code == 200
        await chart.forget()
        # Nothing is open to the login, so that it is looked at itself.
        chart.bridge.fails = McpToolError(MARKER, refused=True)
        await _get(chart, client, path.format(firm), "anna", **params)
    assert held == {"signs in": {0}, "answers": {0}, "checks the login": {0}}


async def test_the_session_is_bound_as_before_and_keeps_what_it_loaded(chart: Chart) -> None:
    firm = await _firm(chart)
    anna = await _asker(chart, "anna")
    other = uuid.uuid4()
    async with chart.acme.app_session(other) as db:
        db.add(m.Organization(id=other, slug=f"o{other}", name="Other", settings={}))
        await db.flush()
        db.add(m.Department(tenant_id=other, name="Theirs"))
    async with chart.asks(anna) as (db, sight):
        team = (await db.scalars(select(m.Department).order_by(m.Department.id))).first()
        assert team is not None
        name = team.name
        await chart.acme.change(m.Department, team.id, name="Renamed meanwhile")
        assert await view(db, sight, firm) is not None
        assert chart.bridge.calls
        assert team in db and team.name == name
        bound = await db.scalar(text("SELECT current_setting('app.tenant_id')"))
        assert bound == str(chart.acme.tenant)
        whose = set(await db.scalars(select(m.Department.tenant_id)))
        assert whose == {chart.acme.tenant}


async def test_after_an_error_the_session_sees_nothing(chart: Chart) -> None:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert await db.scalar(select(func.count()).select_from(m.WorldSource))
        with pytest.raises(RuntimeError):
            async with lent(db, await lendable(db)):
                raise RuntimeError
        assert not await db.scalar(select(func.count()).select_from(m.WorldSource))


async def _adds(db: AsyncSession, tenant: uuid.UUID) -> None:
    db.add(m.Department(tenant_id=tenant, name="Half"))


async def _has_added(db: AsyncSession, tenant: uuid.UUID) -> None:
    await _adds(db, tenant)
    await db.flush()


async def _changes(db: AsyncSession, _: uuid.UUID) -> None:
    (await db.scalars(select(m.Department))).first().name = "Half"  # type: ignore[union-attr]


async def _deletes(db: AsyncSession, _: uuid.UUID) -> None:
    await db.delete((await db.scalars(select(m.Department))).first())


async def _locks(db: AsyncSession, _: uuid.UUID) -> None:
    await db.execute(select(m.Department).with_for_update())


async def _nests(db: AsyncSession, _: uuid.UUID) -> None:
    await db.begin_nested()


async def _expires(db: AsyncSession, _: uuid.UUID) -> None:
    db.sync_session.expire_on_commit = True


@pytest.mark.parametrize("does", [_adds, _has_added, _changes, _deletes, _locks, _nests, _expires])
async def test_a_caller_with_work_of_its_own_is_refused(
    chart: Chart, does: Callable[[AsyncSession, uuid.UUID], Awaitable[None]]
) -> None:
    """Before a system is asked, and with its transaction as it was."""
    await _firm(chart)
    anna = await _asker(chart, "anna")
    async with chart.asks(anna) as (db, sight):
        await does(db, chart.acme.tenant)
        with pytest.raises(NotLendable):
            await search(db, sight, "klein")
        assert chart.bridge.calls == []
        await db.rollback()
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert "Half" not in set(await db.scalars(select(m.Department.name)))


# ------------------------------------------------------------------ at the same time


@asynccontextmanager
async def _hanging(chart: Chart, client: AsyncClient, many: int) -> AsyncIterator[list[Any]]:
    """`many` questions of Anna that wait for their system."""
    goes_on, waiting = asyncio.Event(), asyncio.Semaphore(0)

    async def warm(*_: Any, **__: Any) -> bool:
        waiting.release()
        await goes_on.wait()
        return True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("oc8.agent.mcp_pool.warm", warm)
        asked = [
            asyncio.ensure_future(_get(chart, client, "/search", "anna", q="klein"))
            for _ in range(many)
        ]
        for _ in asked:
            await asyncio.wait_for(waiting.acquire(), 5)
    try:
        yield asked
    finally:
        goes_on.set()
        await asyncio.gather(*asked, return_exceptions=True)


async def test_a_person_asks_only_so_much_at_the_same_time(chart: Chart) -> None:
    firm = await _firm(chart)
    for name in ("anna", "ben"):
        await _asker(chart, name)
    pair = {"a": str(firm), "b": str(uuid.uuid4())}
    paths: list[tuple[str, dict[str, Any]]] = [
        ("/search", {"q": "klein"}),
        (f"/things/{firm}", {}),
        # Also what there is not: the answer tells nothing of it.
        (f"/things/{uuid.uuid4()}", {}),
        ("/path", pair),
        ("/changes", {"since": "2026-01-01T00:00:00Z"}),
        ("/suggestions", {}),
        (f"/things/{firm}/queries", {}),
    ]
    async with api() as client:
        async with _hanging(chart, client, 3) as asked:
            refused = [await _get(chart, client, path, "anna", **of) for path, of in paths]
            as_anna = headers(chart.acme.tenant, "anna@acme.test", "org_admin")
            url = "/api/v1/world"
            query = f"{url}/things/{firm}/queries/open_invoices"
            refused.append(await client.post(query, headers=as_anna))
            said = {**pair, "verdict": "same"}
            refused.append(await client.post(f"{url}/corrections", headers=as_anna, json=said))
            refused.append(await client.delete(f"{url}/corrections", headers=as_anna, params=pair))
            assert {(one.status_code, one.text) for one in refused} == {
                (429, '{"detail":{"code":"too_many_queries"}}')
            }
            assert all(int(one.headers["Retry-After"]) >= 1 for one in refused)
            assert (await _get(chart, client, "/search", "ben", q="klein")).status_code == 200
            # No system is asked for it.
            assert (await _get(chart, client, "/systems", "anna")).status_code == 200
        assert [one.result().status_code for one in asked] == [200] * 3
        # A place is given back however a question ends.
        for _ in range(4):
            assert (await _get(chart, client, f"/things/{uuid.uuid4()}", "anna")).status_code == 404
        async with _hanging(chart, client, 3) as asked:
            for one in asked:
                one.cancel()
        assert (await _get(chart, client, "/search", "anna", q="klein")).status_code == 200


async def test_who_has_no_login_of_their_own_is_not_counted(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _firm(chart)
    await chart.person("carl", "contacts")
    monkeypatch.setattr("oc8.world.asking.QUESTIONS_AT_ONCE", 0)
    async with api() as client:
        assert (await _get(chart, client, "/search", "carl", q="klein")).status_code == 200


async def test_a_place_is_free_again_after_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    key = f"test:{uuid.uuid4()}"

    async def takes(lasts_s: float = 0.6) -> bool:
        async with setup_audit.at_once(key, name="test", most=1, lasts_s=lasts_s) as taken:
            return taken

    with monkeypatch.context() as patch:

        async def dies(*_: Any) -> None:
            raise ConnectionError

        patch.setattr(setup_audit, "_give_back", dies)
        assert await takes()
    assert not await takes()
    await asyncio.sleep(0.7)
    assert await takes()
    assert await takes()


async def test_without_redis_nobody_is_kept_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OC8_REDIS_URL", "redis://127.0.0.1:1/0")
    get_settings.cache_clear()
    async with setup_audit.at_once("test:none", name="test", most=0, lasts_s=5) as taken:
        assert taken
    monkeypatch.undo()
    get_settings.cache_clear()
