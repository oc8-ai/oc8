"""How a call is held against the message that started the run."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.capas.manifest import ConversationCall
from oc8.data_rights.asker import OUTSIDE
from oc8.data_rights.conversation import ORIGIN_KEY, _is_of, conversation_call, message_values
from oc8.data_rights.decide import DataCheck, lookups_allowed
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import World, odoo

CALL = ConversationCall(
    tool="answer",
    does="reply",
    match={"id": "id", "to": "sender"},
    free=["text", "labels"],
    absent=["cc", "all"],
    lists=["to", "labels"],
)
MESSAGE = {"id": ["7"], "sender": ["carl@customer.test"]}
GOOD: dict[str, Any] = {"id": "7", "to": "carl@customer.test", "text": "Hi"}


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"to": ["carl@customer.test"]},
        {"text": None},
        {"text": 5},
        {"cc": [], "all": False},
        {"cc": None, "all": ""},
        {"labels": []},
        {"labels": ["a", "b", 3]},
        {"labels": "a"},
    ],
)
def test_it_answers_the_message(change: dict[str, Any]) -> None:
    assert _is_of(CALL, MESSAGE, {**GOOD, **change})


@pytest.mark.parametrize(
    "change",
    [
        {"id": 7},
        {"id": ["7"]},  # no list, says the manifest
        {"id": ""},
        {"id": None},
        {"id": " 7"},
        {"id": "7\n"},
        {"id": {"7": "7"}},
        {"to": []},
        {"to": "Carl@customer.test"},
        {"to": "Carl <carl@customer.test>"},
        {"to": "carl@customer.test, eve@evil.test"},
        {"to": ["carl@customer.test", "carl@customer.test"]},
        {"to": ["carl@customer.test", "eve@evil.test"]},
        {"to": [["carl@customer.test"]]},
        {"text": {"to": "eve@evil.test"}},
        {"text": ["Hi"]},
        {"cc": ["eve@evil.test"]},
        {"all": True},
        {"all": 0},
        {"all": "false"},
        {"bcc": None},
        {"labels": [["a"]]},
        {"labels": [{"to": "eve@evil.test"}]},
        {"labels": {"a": "b"}},
    ],
)
def test_it_does_not(change: dict[str, Any]) -> None:
    assert not _is_of(CALL, MESSAGE, {**GOOD, **change})


@pytest.mark.parametrize("left_out", ["id", "to"])
def test_what_must_match_must_be_there(left_out: str) -> None:
    assert not _is_of(CALL, MESSAGE, {k: v for k, v in GOOD.items() if k != left_out})


@pytest.mark.parametrize("known", [[], None, [""], "7", {"7": 1}])
def test_a_value_the_event_does_not_have_matches_nothing(known: Any) -> None:
    values: tuple[Any, ...] = ("7", "", None, [])
    for value in values:
        assert not _is_of(CALL, {**MESSAGE, "id": known}, {**GOOD, "id": value})


def test_only_texts_of_the_event_are_kept() -> None:
    payload = {"a": "x", "n": 5, "none": None, "files": [{"id": "1"}, {"id": 2}, {}, "3"]}
    names = ("a", "n", "none", "gone", "files", "files.id", "a.id")
    assert {name: message_values(payload, name) for name in names} == {
        **{name: [] for name in names},
        "a": ["x"],
        "files.id": ["1"],
    }


@pytest.mark.usefixtures("shipped_capas")
@pytest.mark.parametrize(
    ("capa", "tenant", "expected"),
    [("discord", "own", "reply"), ("slack", "own", None), ("discord", "other", None)],
)
def test_the_system_is_the_one_the_message_came_through(
    capa: str, tenant: str, expected: str | None
) -> None:
    """A tool of the same name elsewhere is another tool."""
    ours, login = uuid.uuid4(), uuid.uuid4()
    conn = m.McpConnection(
        tenant_id=ours if tenant == "own" else uuid.uuid4(),
        name="discord",
        config={"_plugin_name": capa},
    )
    origin = {
        "source": "discord",
        "type": "discord.message_received",
        "login_id": str(login),
        "messages": [{"channel_id": ["11"], "message_id": ["22"], "attachments.id": []}],
    }
    run = m.AgentRun(tenant_id=ours, source="event", context={ORIGIN_KEY: origin})
    call = {"channel_id": "11", "message_id": "22", "text": "Hi"}
    found = conversation_call(
        run, asker=OUTSIDE, conn=conn, login=login, tool="discord_reply", arguments=call
    )
    assert found == expected


@pytest.mark.asyncio
@pytest.mark.usefixtures("shipped_capas")
async def test_a_rule_looks_nothing_up_for_an_answer(app_session: AppSessionFactory) -> None:
    """Its answer decides whether the call is held, and so would tell him."""
    world = World(app_session)
    conn = await world.system(odoo(world.tenant, "discord"))
    agent = await world.agent(await world.team())
    check = DataCheck(asker=OUTSIDE, reads_data=True, conversation="reply")
    async with app_session(world.tenant) as db:
        assert not await lookups_allowed(
            db,
            check,
            agent=await db.get_one(m.Agent, agent.id),
            conn=await db.get_one(m.McpConnection, conn.id),
            reads=[("discord_get_message", {"channel_id": "11", "message_id": "23"})],
        )
