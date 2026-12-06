"""A trigger setting's choices read from the connection: asked through the
agent's fixed login, bounded, reused briefly, and never fatal."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8.auth import get_identity_provider
from oc8.events.sources import PollResult
from oc8.main import create_app
from oc8.triggers import options
from tests.conftest import AppSessionFactory
from tests.events.polled import (
    EVENT_TYPE,
    SECRET,
    FakePoller,
    Polled,
    agent,
    polled_setup,
    register,
    use_kek,
)

pytestmark = pytest.mark.asyncio

CONFIG: list[dict[str, Any]] = [
    {"key": "folder", "label": "Folder", "kind": "select", "options_from": "folders"},
    {"key": "channels", "label": "Channels", "kind": "list", "options_from": "channels"},
    {"key": "note", "label": "Note"},
]


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    use_kek(monkeypatch)
    options.clear_cache()


@pytest.fixture
async def polled(app_session: AppSessionFactory) -> Polled:
    return await polled_setup(app_session, config=CONFIG)


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


def _headers(tenant: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="dev-user", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


async def _options(
    client: AsyncClient, polled: Polled, key: str, agent_id: uuid.UUID | None = None
) -> Any:
    return await client.get(
        f"/api/v1/agents/{agent_id or polled.agent_id}/trigger-events/"
        f"{polled.source}/{EVENT_TYPE}/options/{key}",
        headers=_headers(polled.tenant),
    )


async def test_the_source_is_asked_with_the_agents_login_and_answers_once(
    client: AsyncClient, polled: Polled
) -> None:
    logins: list[dict[str, str]] = []

    async def folders(login: dict[str, str]) -> list[dict[str, str]]:
        logins.append(login)
        return [{"value": "INBOX", "label": "Inbox"}, {"value": "Archive"}]

    options.register_option_source(polled.source, "folders", folders)

    first = await _options(client, polled, "folder")
    again = await _options(client, polled, "folder")

    assert first.status_code == 200, first.text
    assert first.json() == {
        "options": [{"value": "INBOX", "label": "Inbox"}, {"value": "Archive", "label": "Archive"}],
        "available": True,
        "truncated": False,
    }
    assert again.json() == first.json()
    # Asked once: the second answer came from the short cache.
    assert len(logins) == 1
    assert logins[0]["username"] == "anna" and logins[0]["password"] == SECRET


async def test_a_source_that_asks_for_the_organisation_is_told_it(
    client: AsyncClient, polled: Polled
) -> None:
    asked_for: list[uuid.UUID | None] = []

    async def folders(
        login: dict[str, str], *, tenant_id: uuid.UUID | None = None
    ) -> list[dict[str, str]]:
        asked_for.append(tenant_id)
        return [{"value": "INBOX"}]

    options.register_option_source(polled.source, "folders", folders)

    got = await _options(client, polled, "folder")

    assert got.status_code == 200, got.text
    assert asked_for == [polled.tenant]


async def test_a_failing_source_falls_back_to_a_typed_value(
    client: AsyncClient, polled: Polled
) -> None:
    asked: list[int] = []

    async def broken(_login: dict[str, str]) -> list[dict[str, str]]:
        asked.append(1)
        raise RuntimeError(f"upstream said: bad password {SECRET}")

    options.register_option_source(polled.source, "folders", broken)

    resp = await _options(client, polled, "folder")
    # A failure is remembered briefly too: an editor that is opened again
    # does not hammer a source that is down.
    assert (await _options(client, polled, "folder")).json()["available"] is False
    assert len(asked) == 1

    assert resp.status_code == 200
    assert resp.json() == {"options": [], "available": False, "truncated": False}
    assert SECRET not in resp.text


async def test_a_slow_source_is_given_up_on(
    client: AsyncClient, polled: Polled, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(_login: dict[str, str]) -> list[dict[str, str]]:
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(options, "OPTIONS_TIMEOUT_SECONDS", 0.05)
    options.register_option_source(polled.source, "folders", slow)

    assert (await _options(client, polled, "folder")).json()["available"] is False


async def test_the_answer_is_bounded_and_cleaned(client: AsyncClient, polled: Polled) -> None:
    async def many(_login: dict[str, str]) -> list[Any]:
        return [
            {"value": "x" * 101, "label": "too long for a list value"},
            {"value": "", "label": "empty"},
            "not a table",
            {"value": 7},
            {"value": "a", "label": "line\nbreak\x00"},
            {"value": "a", "label": "again"},
            *[{"value": f"c{i}"} for i in range(150)],
        ]

    options.register_option_source(polled.source, "channels", many)

    body = (await _options(client, polled, "channels")).json()

    assert body["available"] is True and body["truncated"] is True
    assert len(body["options"]) == 100
    assert body["options"][0] == {"value": "a", "label": "line break"}
    assert body["options"][1] == {"value": "c0", "label": "c0"}


async def test_a_source_that_answers_no_list_counts_as_failed(
    client: AsyncClient, polled: Polled
) -> None:
    async def nonsense(_login: dict[str, str]) -> Any:
        return {"value": "a"}

    options.register_option_source(polled.source, "folders", nonsense)

    assert (await _options(client, polled, "folder")).json()["available"] is False


async def test_without_a_login_or_a_source_there_is_nothing_to_choose_from(
    client: AsyncClient, app_session: AppSessionFactory, polled: Polled
) -> None:
    # No source registered for "channels".
    assert (await _options(client, polled, "channels")).json() == {
        "options": [],
        "available": False,
        "truncated": False,
    }
    no_login = await agent(
        app_session, polled.tenant, tool_key=polled.tool_key, credential_id=None, mode="user"
    )

    async def folders(_login: dict[str, str]) -> list[dict[str, str]]:
        raise AssertionError("never asked without a login")

    options.register_option_source(polled.source, "folders", folders)
    assert (await _options(client, polled, "folder", agent_id=no_login)).json()[
        "available"
    ] is False


async def test_a_setting_without_an_option_source_has_none(
    client: AsyncClient, polled: Polled
) -> None:
    assert (await _options(client, polled, "note")).status_code == 404
    assert (await _options(client, polled, "nope")).status_code == 404


async def test_saving_takes_each_kind_and_refuses_what_does_not_fit(
    client: AsyncClient, app_session: AppSessionFactory
) -> None:
    polled = await polled_setup(
        app_session,
        config=[
            {"key": "mentions", "label": "Only mentions", "kind": "boolean", "default": "true"},
            {
                "key": "mode",
                "label": "Mode",
                "kind": "select",
                "default": "all",
                "options": [{"value": "all", "label": "Everything"}, {"value": "new"}],
            },
            {"key": "channels", "label": "Channels", "kind": "list", "max_items": 2},
            {"key": "filter", "label": "Contains", "help": "Only items with this text."},
        ],
    )
    register(polled, FakePoller(lambda *_a: PollResult(next_cursor={})))

    async def create(**config: Any) -> Any:
        return await client.post(
            f"/api/v1/agents/{polled.agent_id}/triggers",
            json={
                "kind": "event",
                "taskText": "Go",
                "eventSource": polled.source,
                "eventType": EVENT_TYPE,
                "eventConfig": config,
            },
            headers=_headers(polled.tenant),
        )

    for bad, word in [
        ({"mentions": "maybe"}, "on or off"),
        ({"mode": "old"}, "one of"),
        ({"channels": ["a", "b", "c"]}, "at most 2"),
        ({"filter": 5}, "must be text"),
        ({"unknown": "x"}, "no setting"),
    ]:
        refused = await create(**bad)
        assert refused.status_code == 422, bad
        assert word in refused.json()["detail"], refused.text

    saved = await create(mentions=False, channels=["c1", " c2 "], filter=" hi ")
    assert saved.status_code == 201, saved.text
    assert saved.json()["eventConfig"] == {
        "mentions": False,
        "mode": "all",
        "channels": ["c1", "c2"],
        "filter": "hi",
    }

    events = (await client.get("/api/v1/trigger-events", headers=_headers(polled.tenant))).json()
    event = next(e for e in events if e["source"] == polled.source and e["type"] == EVENT_TYPE)
    by_key = {f["key"]: f for f in event["config"]}
    assert by_key["mode"]["options"] == [
        {"value": "all", "label": "Everything", "labelTranslations": {}},
        {"value": "new", "label": "new", "labelTranslations": {}},
    ]
    assert (by_key["channels"]["kind"], by_key["channels"]["maxItems"]) == ("list", 2)
    assert by_key["filter"]["help"] == "Only items with this text."
    assert by_key["mentions"]["default"] == "true"


async def test_no_database_session_is_held_while_the_source_is_asked(
    client: AsyncClient, polled: Polled, app_session: AppSessionFactory
) -> None:
    from sqlalchemy import text

    from oc8.db.engine import get_sessionmaker

    in_transaction: list[int] = []

    async def folders(_login: dict[str, str]) -> list[dict[str, str]]:
        # What this request's connections are doing while the far system is
        # asked: none of them sits in an open transaction.
        async with get_sessionmaker()() as other:
            rows = await other.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction' "
                    "AND pid <> pg_backend_pid() AND datname = current_database()"
                )
            )
            in_transaction.append(int(rows.scalar_one()))
        return [{"value": "INBOX"}]

    options.register_option_source(polled.source, "folders", folders)

    assert (await _options(client, polled, "folder")).json()["available"] is True
    assert in_transaction == [0]
