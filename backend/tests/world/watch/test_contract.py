"""What a watch is on, wherever it is kept, and that only the watches start on it."""

from __future__ import annotations

import datetime as dt
import json
import traceback
import uuid
from typing import Any

import pytest
from pydantic import ValidationError

from oc8.automation.catalogue import CORE_I18N, list_automation_events
from oc8.collab.flow_finished import CORE_SOURCE
from oc8.schemas.dto import WorldWatchCreateDTO
from oc8.triggers.service import InvalidTriggerConfig, create_trigger, plan_flow_trigger
from oc8.world.watch.contract import WORLD_CHANGED, Hit, WatchOn
from tests.conftest import AppSessionFactory

_SINCE = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)
_THING: dict[str, Any] = {
    "kind": "thing",
    "system_key": "x",
    "target": "0",
    "entity": "partner",
    "record_id": "7",
    "events": ["ticket:status_changed", "invoice:created", "ticket:created", "ticket:created"],
    "since": _SINCE.isoformat(),
}
_LIST: dict[str, Any] = {
    "kind": "list",
    "list_kind": "ticket",
    "open_only": True,
    "events": ["ticket:created"],
    "link_kind": "deal",
    "link_open": True,
    "since": _SINCE,
}


def test_a_watch_on_a_thing_and_on_a_list() -> None:
    assert WatchOn.parse(_THING) == WatchOn(
        kind="thing",
        events=(("invoice", "created"), ("ticket", "created"), ("ticket", "status_changed")),
        since=_SINCE,
        record_ref=("x", "0", "partner", "7"),
    )
    assert WatchOn.parse(_LIST) == WatchOn(
        kind="list",
        events=(("ticket", "created"),),
        since=_SINCE,
        list_kind="ticket",
        open_only=True,
        link_kind="deal",
        link_open=True,
    )


@pytest.mark.parametrize("given", [_THING, _LIST])
def test_it_is_kept_in_a_trigger_and_read_again(given: dict[str, Any]) -> None:
    on = WatchOn.parse(given)
    assert WatchOn.parse(json.loads(json.dumps(on.as_config()))) == on
    # Two watches on the same are told apart.
    event, record = uuid.UUID(int=1), ("x", "0", "partner", "7")
    assert len({Hit(uuid.UUID(int=of), on, event, record, _SINCE) for of in (2, 3)}) == 2


@pytest.mark.parametrize(
    "given",
    [
        {},
        {**_THING, "kind": "both"},
        {**_THING, "record_id": None},
        {**_THING, "record_id": 7},
        {**_THING, "record_id": ""},
        {**_THING, "list_kind": "ticket"},
        {**_THING, "open_only": True},
        {**_THING, "events": []},
        {**_THING, "events": "ticket:created"},
        {**_THING, "events": ["created"]},
        {**_THING, "events": ["ticket:renamed"]},
        {**_THING, "events": ["No kind:created"]},
        {**_THING, "events": ["ticket:created", None]},
        {**_THING, "events": [["ticket", "created"]]},
        {**_LIST, "events": ["ticket:created", "invoice:created"]},
        {**_THING, "since": None},
        {**_THING, "since": "2026-12-01T09:00:00"},
        {**_THING, "since": "soon"},
        {**_LIST, "record_id": "7"},
        {**_LIST, "list_kind": "No kind"},
        {**_LIST, "open_only": "yes"},
        {**_LIST, "link_open": None},
        {**_LIST, "link_kind": None},
    ],
)
def test_what_is_no_watch_is_refused(given: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        WatchOn.parse(given)


_MARK = "MARK 77"


@pytest.mark.parametrize(
    "given",
    [
        {**_THING, "record_id": _MARK, "list_kind": "ticket"},
        {**_THING, "record_id": _MARK, "events": []},
        {**_THING, "record_id": [_MARK]},
        {**_THING, "kind": _MARK},
        {**_THING, "events": [_MARK]},
        {**_THING, "since": _MARK},
        {**_LIST, "record_id": _MARK},
        {**_LIST, "list_kind": _MARK},
        {**_LIST, "link_kind": _MARK},
        {**_LIST, "link_open": _MARK},
    ],
)
def test_a_refusal_quotes_nothing_of_it(given: dict[str, Any]) -> None:
    with pytest.raises(ValueError) as refused:
        WatchOn.parse(given)
    assert _MARK not in "".join(traceback.format_exception(refused.value))


def test_the_catalogue_has_the_event_in_both_languages() -> None:
    events = {(one.source, one.type): one for one in list_automation_events()}
    event = events[CORE_SOURCE, WORLD_CHANGED]
    assert not event.polled and not event.flow_only
    assert {event.label, event.description} <= set(CORE_I18N["de"])


async def test_the_ordinary_ways_to_a_trigger_refuse_it(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    event: dict[str, Any] = {
        "kind": "event",
        "event_source": CORE_SOURCE,
        "event_type": WORLD_CHANGED,
        "event_config": WatchOn.parse(_THING).as_config(),
    }
    async with app_session(tenant) as db:
        with pytest.raises(InvalidTriggerConfig, match="watch"):
            await create_trigger(
                db, tenant_id=tenant, agent_id=uuid.uuid4(), task_text="look", **event
            )
        with pytest.raises(InvalidTriggerConfig):
            await plan_flow_trigger(
                db, tenant_id=tenant, flow_id=uuid.uuid4(), created_by_member_id=None, **event
            )


def test_what_is_asked_for_when_making_one() -> None:
    ref, agent = str(uuid.uuid4()), str(uuid.uuid4())
    made = WorldWatchCreateDTO.model_validate(
        {
            "listKind": "ticket",
            "openOnly": True,
            "events": [{"kind": "ticket", "what": "created"}],
            "link": {"kind": "deal", "open": True},
            "ownLogin": True,
        }
    )
    assert (made.ref_id, made.list_kind, made.open_only, made.own_login) == (
        None,
        "ticket",
        True,
        True,
    )
    paid = {"kind": "invoice", "what": "paid"}
    thing = {"refId": ref, "events": [paid]}
    assert WorldWatchCreateDTO.model_validate(thing).model_dump(by_alias=True)["events"] == [paid]
    assert WorldWatchCreateDTO.model_validate(thing).own_login is False
    WorldWatchCreateDTO.model_validate({**thing, "agentId": agent, "task": "Look"})
    for wrong in (
        {"events": [paid]},
        {"listKind": "ticket", "events": [paid]},
        {**thing, "events": ["paid"]},
        {**thing, "events": [{"kind": "invoice"}]},
        {**thing, "listKind": "ticket"},
        {**thing, "openOnly": True},
        {**thing, "events": []},
        {**thing, "events": [{"kind": "invoice", "what": "renamed"}]},
        {**thing, "agentId": agent},
        {**thing, "agentId": agent, "task": "Look", "ownLogin": True},
        {**thing, "task": "Look"},
        {**thing, "name": "n" * 201},
    ):
        with pytest.raises(ValidationError):
            WorldWatchCreateDTO.model_validate(wrong)
