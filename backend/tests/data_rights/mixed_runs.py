"""Runs of every kind the rights checks tell apart: what they read (released,
not released, partly, by readers known and unknown, unasked, nothing) and whose
they are, and the people who look at them."""

from __future__ import annotations

import datetime as dt
import random
import uuid
from dataclasses import dataclass
from typing import Any

import psycopg
import pytest

from oc8 import models as m
from oc8.data_rights import touched
from oc8.data_rights.touched import OUTSIDE_WORDS
from oc8.runtime.person import SEVERAL_PEOPLE
from tests.conftest import AppSessionFactory
from tests.connections.helpers import headers
from tests.data_rights.rights import World, custom, in_days, odoo

RUNS = 700
ROLES = {"ben": "operator", "boss": "org_admin", "aud": "auditor"}


@dataclass
class Filled:
    world: World
    people: dict[str, uuid.UUID]
    agents: list[m.Agent]
    entries: list[str]

    def headers(self, who: str) -> dict[str, str]:
        return headers(self.world.tenant, f"{who}@acme.test", ROLES[who])


def _whose_work(rnd: random.Random, people: list[uuid.UUID], chats: list[Any], trigger: Any) -> Any:
    """Source and context of a run, of every kind the rule on whose it is knows."""
    who, other = rnd.sample(people, 2)
    chat = rnd.choice(chats)
    return rnd.choice(
        [
            ("cron", {}),
            ("event", {"for_person": None, "chat_session_id": None}),
            ("cron", {"trigger_id": str(trigger)}),
            ("chat", {"chat_session_id": str(chat.id), "for_member": str(chat.member_id)}),
            ("chat", {"chat_session_id": str(chat.id), "for_member": str(who)}),
            ("chat", {"chat_session_id": str(chat.id), "on_behalf_of": str(who)}),
            ("chat", {"chat_session_id": str(uuid.uuid4()), "for_member": str(who)}),
            ("delegation", {"chat_session_id": str(chat.id)}),
            ("manual", {"originating_operator": "x", "for_member": str(who)}),
            ("manual", {"originating_operator": "ben@acme.test"}),
            ("delegation", {"on_behalf_of": str(who)}),
            ("decision", {"for_person": "ben@acme.test", "on_behalf_of": str(who)}),
            ("decision", {"for_member": str(who), "on_behalf_of": str(other)}),
            ("decision", {"for_person": SEVERAL_PEOPLE, "for_member": str(who)}),
            ("manual", {"for_member": who.hex}),
            ("manual", {"for_member": str(who), "acting_person_withheld": "someone_elses_words"}),
            ("manual", {"for_member": str(who), "acting_person_withheld": "deleted"}),
            ("rehearsal", {"for_member": str(who)}),
        ]
    )


def _mark(rnd: random.Random, entries: list[str], agents: list[uuid.UUID], own: uuid.UUID) -> Any:
    """What a run read: nothing, something, by nobody known, by another agent."""
    if rnd.random() < 0.3:
        return {}
    if rnd.random() < 0.03:
        return {"data_areas": rnd.choice(["broken", [], None])}
    held = rnd.sample(entries, rnd.choice([1, 1, 1, 2, 3]))
    mark: dict[str, Any] = {"data_areas": sorted(held)}
    if (known := rnd.random()) < 0.8:
        by = own if known < 0.6 else rnd.choice(agents)
        said = held if known < 0.7 else held[:1]
        mark["data_areas_read_by"] = sorted(touched.read_by(by, said))
    if (asked := rnd.random()) < 0.3:
        mark["data_areas_unasked"] = asked < 0.2
    return mark


@pytest.fixture
async def filled(app_session: AppSessionFactory) -> Filled:
    w = World(app_session)
    rnd = random.Random(189)
    sales, finance = await w.team("Sales"), await w.team("Finance")
    people = {
        "ben": await w.person("ben@acme.test", sales),
        "boss": await w.person("boss@acme.test"),
        "aud": await w.person("aud@acme.test"),
        "eva": await w.person("eva@acme.test", finance),
    }
    agents = [
        await w.agent(sales),
        await w.agent(sales),
        await w.agent(sales, data_rights_review_until=in_days(3)),
        await w.agent(finance, data_rights_review_until=in_days(-1)),
    ]
    conn = await w.system(odoo(w.tenant))
    await w.release(sales, conn.name, {"contacts", "sales"})
    await w.release_agent(agents[1], conn.name, {"all"}, sales)
    system = "/".join(touched.system_of(conn))
    entries = [f"{system}:{area}" for area in ("contacts", "sales", "accounting", "?")]
    entries += [f"{system}:member:{person}" for person in people.values()]
    # Released, released through an agent alone, not at all, and one name of two.
    for name in ("open", "asked", "shut", "twice", "twice"):
        server = await w.system(custom(w.tenant, name))
        entries.append(f"{touched.system_key(server)}:all")
    await w.release(sales, "open", {"all"})
    await w.release(sales, "twice", {"all"})
    await w.release_agent(agents[0], "asked", {"all"}, sales)
    entries += ["gone/gone:all", OUTSIDE_WORDS]
    now = dt.datetime.now(dt.UTC)
    async with app_session(w.tenant) as db:
        chats = [
            m.ChatSession(tenant_id=w.tenant, agent_id=agents[0].id, member_id=person)
            for person in people.values()
        ]
        trigger = m.Trigger(
            tenant_id=w.tenant,
            agent_id=agents[0].id,
            kind="cron",
            cron_expression="* * * * *",
            task_text="x",
            created_by_member_id=people["ben"],
        )
        db.add_all([*chats, trigger])
        await db.flush()
        for n in range(RUNS):
            agent = rnd.choice(agents).id
            source, whose = _whose_work(rnd, list(people.values()), chats, trigger.id)
            mark = _mark(rnd, entries, [a.id for a in agents], agent)
            card = {"component_key": "table", "props": {}}
            shown = {"rendered_components": [card] if n % 3 else []} if n % 5 else {}
            # Several at the same moment: the id decides.
            at = now - dt.timedelta(seconds=n // 3)
            run = m.AgentRun(
                id=uuid.uuid4(),
                tenant_id=w.tenant,
                agent_id=agent,
                state="done",
                source=source,
                context={"task": "x", "output": "o", **whose, **shown, **mark},
                created_at=at,
                updated_at=now - dt.timedelta(seconds=n),
                says_private_words=True,
            )
            db.add_all(
                [
                    run,
                    m.ActivityEvent(
                        tenant_id=w.tenant, agent_id=agent, run_id=run.id, ts=at, message="m"
                    ),
                    m.FileAttachment(
                        tenant_id=w.tenant,
                        owner_type="agent_run",
                        owner_id=run.id,
                        bucket_key=str(run.id),
                        filename="f",
                        content_type="text/plain",
                        size_bytes=1,
                        data_rights=(mark or None) if n % 4 else None,
                    ),
                ]
            )
        for run_id in (None, uuid.uuid4()):
            db.add(
                m.ActivityEvent(
                    tenant_id=w.tenant, agent_id=agents[0].id, run_id=run_id, ts=now, message="m"
                )
            )
    return Filled(w, people, agents, entries)


@pytest.fixture(params=["filled", "half filled", "not filled"])
def marks(request: pytest.FixtureRequest, shipped_capas: None, filled: Filled, pg_url: str) -> str:
    """The same runs in every state of an upgrade: migration 0189 done with
    them, half done while code of before writes, or its trigger only just made."""
    if request.param == "filled":
        return "filled"
    trigger = "ALTER TABLE agent_run {} TRIGGER trg_agent_run_write_data_mark"
    third = "WHERE get_byte(uuid_send(id), 15) % 3 = "
    with psycopg.connect(pg_url.replace("+psycopg", ""), autocommit=True) as conn:
        conn.execute(trigger.format("DISABLE"))
        conn.execute("UPDATE agent_run SET data_mark = NULL")
        conn.execute(trigger.format("ENABLE"))
        if request.param == "half filled":
            conn.execute(f"UPDATE agent_run SET data_mark = '{{}}' {third} 0")
            # What code of before does: it knows the context alone.
            conn.execute(f"UPDATE agent_run SET context = context || '{{\"old\": 1}}' {third} 1")
    return str(request.param)
