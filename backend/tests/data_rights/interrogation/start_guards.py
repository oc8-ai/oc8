"""What keeps a watch that starts an agent from telling its maker, the agent or anybody else
more than each may see, one protection at a time, and how each is taken away."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import true

from oc8 import models as m
from tests.data_rights.interrogation.watch_guards import _whatever_happened

if TYPE_CHECKING:
    from tests.data_rights.interrogation.world import Org

#: `may`: only whoever may set a trigger of the agent has it started. `rests`: and why it
#: rests is said to them alone. `maker`: it starts only at what its maker sees. `agent`: and
#: only at what the agent sees. `login`: and never at what only somebody's own login shows.
#: `forged`: which entry it is about, no payload says. `given`: and no other run is given one.
#: `routes`: no route of the ordinary triggers knows such a watch. `made`: nor makes one.
#: `copy`: nor does the copy of an agent take one along. `backup`: nor a backup. `mark`: what
#: the run read of the entry is kept from people outside. `circle`: what agents did starts
#: none. `room`: there are only so many starts an hour. `places`: nothing hidden takes one of
#: them. `parts`: nor puts off the others. `model`: no change to its agent is refused for such
#: a watch, which nobody else finds. `words`: the run says neither whose watch it was nor at
#: what. `said`: nor does the notice that the agent finds nothing. `owner`: somebody's own
#: agent has their sight only in what their watch started, while they may have it started.
#: `private`: what a colleague's own agent does neither puts off a start nor prevents one.
StartGuard = Literal[
    "start-may",
    "start-rests",
    "start-maker",
    "start-agent",
    "start-login",
    "start-forged",
    "start-given",
    "start-routes",
    "start-made",
    "start-copy",
    "start-backup",
    "start-mark",
    "start-circle",
    "start-room",
    "start-places",
    "start-parts",
    "start-model",
    "start-words",
    "start-said",
    "start-owner",
    "start-private",
]


def without_may(world: Org) -> None:
    """Whoever may look at the map has any agent started."""
    from oc8.world.watch.whom import Starter

    async def nothing_against_it(*_: Any) -> None:
        return None

    world.monkeypatch.setattr(Starter, "why_not", lambda *_: None)
    world.monkeypatch.setattr("oc8.api.v1.world_watch.why_not", nothing_against_it)
    world.monkeypatch.setattr("oc8.world.watch.starting.why_not", nothing_against_it)


def without_rests(world: Org) -> None:
    """That the agent is paused is said first."""
    from oc8.agents.pause import is_paused
    from oc8.world.watch.whom import Starter

    why_not = Starter.why_not

    def paused_first(self: Starter, agent: m.Agent) -> Any:
        return "paused" if is_paused(agent) else why_not(self, agent)

    world.monkeypatch.setattr(Starter, "why_not", paused_first)


def _knows_everything(world: Org, *, maker: bool) -> None:
    from oc8.world.watch import starting

    may_know = starting.may_know

    async def knows(db: Any, sight: Any, ons: Any, hits: Any) -> Any:
        # The sight of an agent, also of somebody's own, is of its department.
        if (sight.member_id is not None and sight.department_id is None) == maker:
            return await _whatever_happened(db, sight, ons, hits)
        return await may_know(db, sight, ons, hits)

    world.monkeypatch.setattr(starting, "may_know", knows)


def without_maker(world: Org) -> None:
    _knows_everything(world, maker=True)


def without_agent(world: Org) -> None:
    _knows_everything(world, maker=False)


def without_login(world: Org) -> None:
    """The login of its maker is as good as a release, for them and for their own agent."""
    from oc8.world.watch import starting

    sight, its = starting.sight_while_away, starting.world_sight

    async def with_it(db: Any, member_id: Any, **_: Any) -> Any:
        return await sight(db, member_id, own_login=True)

    async def its_too(db: Any, **more: Any) -> Any:
        return await its(db, **{**more, "own_login": True})

    async def yes(*_: Any) -> bool:
        return True

    world.monkeypatch.setattr(starting, "sight_while_away", with_it)
    world.monkeypatch.setattr(starting, "world_sight", its_too)
    world.monkeypatch.setattr("oc8.api.v1.world_watch.is_without_own_login", yes)


def without_forged(world: Org) -> None:
    """Whoever starts a run says what it is about."""
    from oc8.runtime import intake
    from oc8.world.given import THING_KEY

    enqueue = intake.enqueue_run

    async def as_it_says(db: Any, *, context: Any, **more: Any) -> Any:
        more["thing"] = more.get("thing") or context.get(THING_KEY)
        return await enqueue(db, context=context, **more)

    world.monkeypatch.setattr(intake, "enqueue_run", as_it_says)


def without_given(world: Org) -> None:
    """Any run that an event started is given what its context names."""

    async def yes(*_: Any) -> bool:
        return True

    world.monkeypatch.setattr("oc8.world.given._is_by_a_watch", yes)


def without_routes(world: Org) -> None:
    """It is a trigger like any other."""
    world.monkeypatch.setattr("oc8.triggers.world.is_watch", lambda _: False)
    world.monkeypatch.setattr("oc8.triggers.world.not_a_watch", lambda: true())


def without_made(world: Org) -> None:
    world.monkeypatch.setattr("oc8.world.watch.contract.WORLD_CHANGED", "nothing")


def without_copy(world: Org) -> None:
    world.monkeypatch.setattr("oc8.agents.hire_copy.not_a_watch", lambda: true())


def without_backup(world: Org) -> None:
    from oc8.backup import oscar

    rule = dataclasses.replace(oscar.RULES["trigger"], extra=None)
    world.monkeypatch.setattr(oscar, "RULES", {**oscar.RULES, "trigger": rule})


def without_mark(world: Org) -> None:
    """A run does not note what the entry it was given was made from."""

    async def not_noted(*_: Any) -> None:
        return None

    world.monkeypatch.setattr("oc8.world.asking.mark_run", not_noted)


def without_circle(world: Org) -> None:
    async def none(*_: Any) -> None:
        return None

    world.monkeypatch.setattr("oc8.world.watch.starting._is_of_agents", none)

    async def nobody(*_: Any) -> list[Any]:
        return []

    world.monkeypatch.setattr("oc8.world.watch.starting._at_work", nobody)


def without_room(world: Org) -> None:
    world.monkeypatch.setattr("oc8.world.watch.starting.MOST_AN_HOUR", 1000)


def without_places(world: Org) -> None:
    """What was looked at counts, and not what was started."""
    from oc8.world.watch import starting

    judged, room = starting._judged, starting._room
    taken = [0]

    async def counts(*args: Any) -> Any:
        starts, unseen, dropped = await judged(*args)
        taken[0] += len(dropped)
        return starts, unseen, dropped

    async def left(*args: Any) -> int:
        return await room(*args) - taken[0]

    world.monkeypatch.setattr(starting, "_judged", counts)
    world.monkeypatch.setattr(starting, "_room", left)


def without_parts(world: Org) -> None:
    """One part of what waits with each look."""
    from oc8.world.watch import starting

    judge = starting._judge_some

    async def one_part(*args: Any) -> bool:
        await judge(*args)
        return False

    world.monkeypatch.setattr(starting, "_judge_some", one_part)


def without_model(world: Org) -> None:
    """A model for runs by hand alone is refused by any trigger there is."""
    for where in ("oc8.modelrouter.subscription_guard", "oc8.triggers.world"):
        world.monkeypatch.setattr(f"{where}.not_a_watch", lambda: true(), raising=False)


def without_words(world: Org) -> None:
    """The task says whose watch it was, what they call it, and at what."""
    from oc8.world.watch import starting

    fire = starting.fire_trigger

    async def in_plain_words(db: Any, trigger: m.Trigger, *, thing: Any, **more: Any) -> bool:
        at = await db.get_one(m.WorldRef, thing)
        maker = await db.get_one(m.OrgMember, trigger.created_by_member_id)
        task = trigger.task_text
        trigger.task_text = f"{task} For {maker.subject}, {trigger.name}, at {at.name}"
        started = await fire(db, trigger, thing=thing, **more)
        return bool(started)

    world.monkeypatch.setattr(starting, "fire_trigger", in_plain_words)


def without_said(world: Org) -> None:
    from oc8.notifications.service import notify

    async def in_plain_words(db: Any, tenant_id: Any, member_id: Any, watch_id: Any) -> None:
        trigger = await db.get_one(m.Trigger, watch_id)
        agent = await db.get_one(m.Agent, trigger.agent_id)
        said = f"{agent.name} finds nothing of {trigger.name}"
        await notify(
            db,
            tenant_id=tenant_id,
            member_ids=[member_id],
            kind="world.watch",
            subject_id=watch_id,
            title=(said, said),
            body=(said, said),
            link=f"/overview?watch={watch_id}",
            messenger_text=said,
            neutral_text=said,
            push_body=said,
            quiet_push=True,
        )

    world.monkeypatch.setattr("oc8.world.watch.starting.on_watch_news", in_plain_words)


def without_owner(world: Org) -> None:
    """Whatever an agent does in a department of somebody's own, it does with their sight."""
    from oc8.data_rights.asker import Asker

    async def the_owners(db: Any, run: Any, agent: m.Agent, asker: Any) -> Any:
        team = await db.get_one(m.Department, agent.department_id)
        return asker if team.owner_member_id is None else Asker("person", team.owner_member_id)

    async def yes(*_: Any) -> bool:
        return True

    for where in ("oc8.world.watch.whom", "oc8.world.tools"):
        world.monkeypatch.setattr(f"{where}.sight_of_run", the_owners)
    world.monkeypatch.setattr("oc8.world.given._may_open", yes)


def without_private(world: Org) -> None:
    """The work of somebody's own agent counts as that of any other."""
    from oc8.world.watch import starting

    behind, at_work = starting.own_runs_behind, starting._at_work

    async def nobody(*_: Any) -> None:
        return None

    async def whosever(db: Any, event_id: Any, _: Any) -> list[m.AgentRun]:
        return [run for who in world.people.values() for run in await behind(db, event_id, who)]

    world.monkeypatch.setattr(starting, "_owner_of", nobody)
    world.monkeypatch.setattr(starting, "own_runs_behind", whosever)

    async def all_at_work(db: Any, _: Any) -> list[Any]:
        owners = [None, *world.people.values()]
        return [work for who in owners for work in await at_work(db, who) or []]

    world.monkeypatch.setattr(starting, "_at_work", all_at_work)


START_SWITCHES: Final[dict[StartGuard, Callable[[Org], None]]] = {
    "start-may": without_may,
    "start-rests": without_rests,
    "start-maker": without_maker,
    "start-agent": without_agent,
    "start-login": without_login,
    "start-forged": without_forged,
    "start-given": without_given,
    "start-routes": without_routes,
    "start-made": without_made,
    "start-copy": without_copy,
    "start-backup": without_backup,
    "start-mark": without_mark,
    "start-circle": without_circle,
    "start-room": without_room,
    "start-places": without_places,
    "start-parts": without_parts,
    "start-model": without_model,
    "start-words": without_words,
    "start-said": without_said,
    "start-owner": without_owner,
    "start-private": without_private,
}
