"""An organisation the statistics of the database do not know: a new one in a database
that has others, or in one that was never analysed. What it is answered, and how fast,
is no other."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any, Final

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine

from oc8 import models as m
from oc8.world.read import changes, path, search, suggestions, view
from tests.conftest import AppSessionFactory
from tests.world.chart import Chart, ago
from tests.world.source import Bridge, company

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

TABLES: Final = ("world_ref", "world_link", "world_key", "world_join", "world_event")
#: The most a statement may take. With the wrong plan it is seconds.
MOST_S: Final = 0.1

_REFS = """
INSERT INTO world_ref (id, tenant_id, source_id, entity, record_id, kind, entry, name,
                       only_when_named, changed_there)
SELECT gen_random_uuid(), CAST(:tenant AS uuid), CAST(:source AS uuid), entity,
       CAST(first + n AS text), kind, CAST(:key AS text) || area, 'Ann ' || kind || n,
       kind = 'person', now() - n * interval '1 minute'
FROM (VALUES ('res.partner', 'person', 'contacts', 10000, 2000),
             ('res.partner', 'address', 'contacts', 20000, 1000),
             ('sale.order', 'order', 'sales', 0, 2000),
             ('account.move', 'invoice', 'accounting', 0, 4000))
     AS made(entity, kind, area, first, many), generate_series(1, many) n
"""
#: An address is of a person; orders name a person or an address, invoices a few persons.
_LINKS = """
INSERT INTO world_link (id, tenant_id, from_ref_id, kind, to_entity, to_record_id, to_ref_id)
SELECT gen_random_uuid(), a.tenant_id, a.id,
       CASE a.kind WHEN 'address' THEN 'part_of' ELSE 'belongs_to' END,
       b.entity, b.record_id, b.id
FROM world_ref a JOIN world_ref b ON b.entity = 'res.partner' AND b.record_number = CASE
    WHEN a.kind = 'address' THEN a.record_number - 10000
    WHEN a.kind = 'invoice' THEN 10001 + a.record_number % 40
    WHEN a.record_number % 2 = 0 THEN 20000 + a.record_number / 2
    ELSE 10000 + a.record_number END
WHERE a.kind <> 'person'
"""
_EVENTS = """
INSERT INTO world_event (id, tenant_id, ref_id, what, happened_at, params, origin)
SELECT gen_random_uuid(), tenant_id, id, 'status_changed', changed_there, '{}',
       concat_ws(':', 'source', source_id, id)
FROM world_ref
"""


async def _fill(chart: Chart) -> None:
    acme = chart.acme
    named = {"tenant": acme.tenant, "source": chart.sources["odoo"], "key": chart.entry("")}
    async with acme.app_session(acme.tenant) as db:
        await db.execute(text(_REFS), named)
        # Without it filling would take long.
        await db.execute(text("SET LOCAL enable_nestloop = off"))
        await db.execute(text(_LINKS))
        await db.execute(text(_EVENTS))


@pytest.fixture
def as_owner(pg_url: str) -> Iterator[Callable[..., None]]:
    """The database as its owner sees it, and nobody else takes statistics."""
    engine = create_engine(pg_url, isolation_level="AUTOCOMMIT")

    def run(statement: str) -> None:
        with engine.connect() as conn:
            for table in TABLES:
                conn.execute(text(statement.format(table)))

    run("ALTER TABLE {} SET (autovacuum_enabled = false)")
    yield run
    run("ALTER TABLE {} RESET (autovacuum_enabled)")
    engine.dispose()


@pytest.mark.parametrize("known", ["others", "nobody"])
@pytest.mark.parametrize("own_login", [False, True])
async def test_an_organisation_the_statistics_do_not_know_is_answered_as_fast(
    chart: Chart,
    bridge: Bridge,
    app_session: AppSessionFactory,
    as_owner: Callable[..., None],
    known: str,
    own_login: bool,
) -> None:
    if known == "others":
        other = Chart(await company(app_session), bridge)
        await other.on()
        await _fill(other)
        as_owner("ANALYZE {}")
    else:
        as_owner("DELETE FROM pg_statistic WHERE starelid = '{}'\\:\\:regclass")
        as_owner("UPDATE pg_class SET reltuples = -1, relpages = 0 WHERE relname = '{}'")
    await _fill(chart)
    who = await chart.person("anna", "contacts", *([] if own_login else ["sales"]))
    if own_login:
        await chart.acme.credential(owner=who)
    ref = m.WorldRef
    async with chart.acme.app_session(chart.acme.tenant) as db:
        ids = dict((await db.execute(select(ref.record_number, ref.id))).tuples().all())
        orders = select(ref.record_number, ref.id).where(ref.kind == "order")
        by_order = dict((await db.execute(orders)).tuples().all())
    await chart.opens(by_order[3], by_order[4])
    questions: dict[str, Callable[..., Any]] = {
        "search": lambda db, sight: search(db, sight, "ann"),
        "view": lambda db, sight: view(db, sight, ids[10003]),
        "path": lambda db, sight: path(db, sight, by_order[4], ids[10009]),
        "changes": lambda db, sight: changes(db, sight, ago(days=9)),
        "suggestions": suggestions,
    }
    took: list[float] = []

    def begins(conn: Any, *_: Any) -> None:
        conn.info["began"] = time.perf_counter()

    def ends(conn: Any, *_: Any) -> None:
        took.append(time.perf_counter() - conn.info["began"])

    event.listen(Engine, "before_cursor_execute", begins)
    event.listen(Engine, "after_cursor_execute", ends)
    try:
        for name, asked in questions.items():
            best = float("inf")
            # Again where the machine may have been busy.
            for _ in range(3):
                if best < MOST_S:
                    break
                await chart.forget()
                async with chart.asks(who) as (db, sight):
                    # With the wrong plan it would be minutes.
                    await db.execute(text("SET LOCAL statement_timeout = '5s'"))
                    took.clear()
                    answer = await asked(db, sight)
                    best = min(best, max(took))
                    assert (name, sight.silent) == (name, set())
                assert (name, answer is None) == (name, name == "path")
            assert best < MOST_S, name
    finally:
        event.remove(Engine, "before_cursor_execute", begins)
        event.remove(Engine, "after_cursor_execute", ends)
