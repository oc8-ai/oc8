"""What a page says of each of its rows is what asking for each row says, and
costs no query per row."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace

import pytest
from fastapi import Request
from sqlalchemy import event, select, text, union_all, update
from sqlalchemy.engine import Engine

from oc8 import models as m
from oc8.api.v1.run import reader_doors, reader_doors_of
from oc8.approvals.comment_effect import comment_ends_account, comments_that_end_accounts
from oc8.data_rights import decide
from oc8.data_rights.asker import (
    UNIDENTIFIED,
    Asker,
    runs_that_lose_their_account,
    words_end_account,
)
from oc8.data_rights.decide import DataCheck, lookups_allowed
from oc8.data_rights.reach import member_reach
from oc8.db.once import each_query_once
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api
from tests.data_rights import before_page as before
from tests.data_rights.mixed_runs import ROLES, Filled, filled
from tests.data_rights.rights import World, odoo

__all__ = ["filled"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

_PAGE = 240


@contextmanager
def _statements() -> Iterator[list[str]]:
    sent: list[str] = []

    def note(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        sent.append(statement)

    event.listen(Engine, "before_cursor_execute", note)
    try:
        yield sent
    finally:
        event.remove(Engine, "before_cursor_execute", note)


@pytest.mark.parametrize("who", ["ben", "boss", "aud", "eva"])
async def test_a_page_of_runs_opens_the_same_doors(filled: Filled, who: str) -> None:
    actor = await filled.world.actor(filled.people[who])
    role = {"role": ROLES.get(who, "operator")}
    actor = replace(actor, principal=actor.principal.model_copy(update=role))
    async with filled.world.app_session(filled.world.tenant) as db:
        await db.execute(update(m.AgentRun).values(state="waiting_for_input"))
        some = select(m.AgentRun.id).order_by(m.AgentRun.id).limit(20)
        await db.execute(update(m.AgentRun).where(m.AgentRun.id.in_(some)).values(state="done"))
        runs = list(await db.scalars(select(m.AgentRun).order_by(m.AgentRun.id).limit(_PAGE)))
        request = Request({"type": "http"})
        page = await reader_doors_of(request, db, actor, runs)
        for run in runs:
            alone = await before.reader_doors(Request({"type": "http"}), db, actor, run)
            assert page[run.id] == alone
            assert await reader_doors(request, db, actor, run) == alone
    assert {len(doors) for doors in page.values()} == {2, 4}
    if who == "ben":
        assert {doors.get("may_answer") for doors in page.values()} == {None, True, False}


@pytest.mark.parametrize("who", ["ben", "boss"])
async def test_a_page_says_the_same_of_words_and_accounts(filled: Filled, who: str) -> None:
    member_id = filled.people[who]
    async with filled.world.app_session(filled.world.tenant) as db:
        runs = list(await db.scalars(select(m.AgentRun).order_by(m.AgentRun.id).limit(_PAGE)))
        each = {run.id for run in runs if await words_end_account(db, run, member_id)}
        assert await runs_that_lose_their_account(db, runs, member_id) == each
        assert 0 < len(each) < len(runs)
        cards = []
        for n, run in enumerate(runs):
            run.task_id = uuid.uuid4()
            cards.append(
                m.ApprovalRequest(
                    tenant_id=run.tenant_id,
                    agent_id=run.agent_id,
                    task_id=run.task_id,
                    action_type=("tool_send", "decision")[n % 2],
                    payload={"run_id": str(run.id)} if n % 3 else {},
                    status="pending" if n % 5 else "approved",
                )
            )
        db.add_all(cards)
        await db.flush()
        alone = {
            card.id: effect
            for card in cards
            if card.status == "pending"
            and (effect := await comment_ends_account(db, card, member_id)) is not None
        }
        assert await comments_that_end_accounts(db, cards, member_id) == alone and alone


async def test_no_page_asks_for_each_row(filled: Filled) -> None:
    w, ben = filled.world, filled.people["ben"]
    counts: dict[str, list[int]] = {}
    async with api() as c:
        paths = ("/approvals?limit=100", "/clarifications?limit=100", "/copilot/delegations")
        for path in paths:
            assert (await c.get(f"/api/v1{path}", headers=filled.headers("ben"))).status_code == 200
        async with w.app_session(w.tenant) as db:
            is_oscar = m.Agent.is_tenant_assistant.is_(True)
            oscar = await db.scalar(select(m.Agent.id).where(is_oscar))
        for _ in range(2):
            async with w.app_session(w.tenant) as db:
                for _ in range(8):
                    chat = m.ChatSession(tenant_id=w.tenant, agent_id=oscar, member_id=ben)
                    db.add(chat)
                    await db.flush()
                    run = m.AgentRun(
                        tenant_id=w.tenant,
                        agent_id=filled.agents[0].id,
                        task_id=uuid.uuid4(),
                        state="waiting_for_input",
                        source="delegation",
                        context={"chat_session_id": str(chat.id), "on_behalf_of": str(ben)},
                    )
                    db.add(run)
                    await db.flush()
                    db.add_all(
                        [
                            m.Clarification(
                                tenant_id=w.tenant,
                                run_id=run.id,
                                agent_id=run.agent_id,
                                question="?",
                            ),
                            m.ApprovalRequest(
                                tenant_id=w.tenant,
                                agent_id=run.agent_id,
                                department_id=filled.agents[0].department_id,
                                task_id=run.task_id,
                                action_type="tool_send",
                                payload={"run_id": str(run.id)},
                            ),
                        ]
                    )
            for path in paths:
                with _statements() as sent:
                    page = await c.get(f"/api/v1{path}", headers=filled.headers("ben"))
                assert len(page.json()) >= 8
                counts.setdefault(path, []).append(len(sent))
    for path, (eight, sixteen) in counts.items():
        assert sixteen <= eight, path


async def test_the_member_view_asks_once(filled: Filled) -> None:
    w = filled.world
    async with w.app_session(w.tenant) as db:
        for name, person in filled.people.items():
            member = await db.get_one(m.OrgMember, person)
            for mine in (False, True):
                each = await member_reach(db, member, for_themselves=mine)
                with each_query_once(db):
                    assert await member_reach(db, member, for_themselves=mine) == each, name


async def test_a_question_is_sent_once_and_only_within(filled: Filled) -> None:
    w, ben, boss = filled.world, filled.people["ben"], filled.people["boss"]
    async with w.app_session(w.tenant) as db:
        name = select(m.OrgMember.display_name)

        async def ask(person: uuid.UUID) -> str | None:
            return await db.scalar(name.where(m.OrgMember.id == person))

        rename = text("UPDATE org_member SET display_name = :to WHERE id = :id")
        with each_query_once(db), _statements() as sent:
            assert [await ask(ben), await ask(boss), await ask(ben)] == [
                "ben@acme.test",
                "boss@acme.test",
                "ben@acme.test",
            ]
            assert len(sent) == 2
            both = union_all(*(name.where(m.OrgMember.id == one) for one in (ben, boss)))
            assert len(set(await db.scalars(both))) == len(set(await db.scalars(both))) == 2
            assert len(sent) == 3
            # A row it read stays in the session, a missing one stays missing.
            for person in (ben, ben, uuid.UUID(int=1), uuid.UUID(int=1)):
                assert (await db.get(m.OrgMember, person) is None) == (person != ben)
            assert len(sent) == 5
            for _ in range(2):
                await db.scalar(name.where(m.OrgMember.id == ben).with_for_update())
                await db.execute(text("SELECT 1"))
            assert len(sent) == 9
        await db.execute(rename, {"to": "Ben", "id": ben})
        assert await ask(ben) == "Ben"
        with each_query_once(db):
            assert await ask(ben) == "Ben"


async def test_a_rule_that_looks_up_many_records_decides_once_per_area(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = World(app_session)
    sales = await w.team()
    conn = await w.system(odoo(w.tenant))
    agent, ben = await w.agent(sales), await w.person("ben@acme.test", sales)
    await w.release(sales, conn.name, {"sales", "contacts"})
    asked: list[object] = []
    real = decide.decide_data

    async def counted(*args: object, **kwargs: object) -> object:
        asked.append(kwargs["arguments"])
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(decide, "decide_data", counted)

    def reads(model: str, count: int) -> list[tuple[str, dict[str, object]]]:
        return [
            ("search_records", {"model": model, "fields": ["name"], "offset": n})
            for n in range(count)
        ]

    of_sales, of_money = reads("sale.order", 100), reads("account.move", 1)
    async with app_session(w.tenant) as db:
        for asker, wanted, allowed, decided in (
            (Asker("person", ben), of_sales, True, 1),
            (Asker("person", ben), of_sales + reads("res.partner", 5), True, 2),
            (Asker("person", ben), of_sales + of_money, False, 2),
            (Asker("person", ben), [*of_sales, ("no_such_tool", {})], False, 2),
            (UNIDENTIFIED, of_sales, False, 1),
        ):
            asked.clear()
            check = DataCheck(asker=asker, reads_data=True)
            assert await lookups_allowed(db, check, agent=agent, conn=conn, reads=wanted) is allowed
            assert len(asked) == decided
