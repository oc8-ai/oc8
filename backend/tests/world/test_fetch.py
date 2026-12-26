"""One page of records through the capa's own bridge, outside a run."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.mcp_client import McpToolError
from oc8.agent.mcp_pool import McpThrottled
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.credentials import service as credentials
from oc8.world.fetch import (
    Incomplete,
    LoginCheck,
    LoginRefused,
    Page,
    SourceUnavailable,
    fetch_page,
    may_test,
)
from tests.data_rights.rights import odoo
from tests.world.source import MARKER, PASSWORD, Bridge, Company, records

pytestmark = pytest.mark.asyncio

INVOICES = "account.move"
TASKS = "project.task"
#: What the shipped manifest holds back of invoices.
NO_OTHER_ENTRIES = ["move_type", "in", ["out_invoice", "out_refund", "in_invoice", "in_refund"]]


async def ask(
    acme: Company,
    source_id: uuid.UUID,
    entity: str = INVOICES,
    *,
    login: uuid.UUID | None = None,
    where: list[Any] | None = None,
    offset: int = 0,
    limit: int = 100,
    check: LoginCheck | None = None,
) -> Page:
    async with acme.app_session(acme.tenant) as db:
        source = await db.get_one(m.WorldSource, source_id)
        return await fetch_page(
            db,
            source,
            entity,
            login=await db.get_one(m.Credential, login or acme.login),
            where=where or [],
            order="write_date,id",
            offset=offset,
            limit=limit,
            check=check,
        )


async def test_only_the_declared_read_tool_is_called(acme: Company, bridge: Bridge) -> None:
    bridge.records[INVOICES] = records(3)
    page = await ask(acme, await acme.on())
    assert (len(page.records), page.total) == (3, 3)
    [call] = bridge.calls
    assert (call.tool, call.read) == ("search_records", True)
    # The login that was named, in a session nobody else is given.
    assert call.env["ODOO_URL"] == "https://odoo.acme.test"
    assert PASSWORD in call.env.values()
    assert (call.identity.login, call.identity.right) == (acme.login, "read")
    assert call.identity.on_behalf_of is None


async def test_what_is_left_out_goes_with_every_request(acme: Company, bridge: Bridge) -> None:
    bridge.records[INVOICES] = records(1)
    source = await acme.on()
    for where in ([], [["id", "in", [7]]], ["|", ["id", "=", 7], ["state", "=", "draft"]]):
        await ask(acme, source, where=where)
        arguments = bridge.calls[-1].arguments
        # Last, behind a complete filter: nothing can take it for its own part.
        assert arguments["domain"] == [*where, NO_OTHER_ENTRIES]
        assert arguments["context"] == {"active_test": False}


async def test_half_a_filter_is_not_sent(acme: Company, bridge: Bridge) -> None:
    bridge.records[INVOICES] = records(1)
    source = await acme.on()
    with pytest.raises(ValueError, match="complete filter"):
        await ask(acme, source, where=["|", ["id", "=", 7]])
    assert bridge.calls == []


async def test_more_than_a_page_is_not_asked_for(acme: Company, bridge: Bridge) -> None:
    with pytest.raises(ValueError, match="limit"):
        await ask(acme, await acme.on(), limit=101)
    assert bridge.calls == []


@pytest.mark.parametrize(
    "change",
    [
        lambda a: {**a, "note": f"{MARKER} was cut"},
        lambda a: {**a, "skipped_fields": ["amount_total"]},
        lambda a: {**a, "records": a["records"][:1]},
        lambda a: {**a, "records": []},
        lambda a: {**a, "records": [*a["records"], *a["records"]]},
        lambda a: {**a, "records": [{"id": 1}, *a["records"][1:]]},
        lambda a: {**a, "records": [{**a["records"][0], "id": None}, *a["records"][1:]]},
        lambda a: {**a, "records": [{**r, "id": 1} for r in a["records"]]},
        lambda a: {**a, "records": [*a["records"][:2], {**a["records"][2], "id": "1"}]},
        lambda a: {
            **a,
            "records": [{k: v for k, v in r.items() if k != "id"} for r in a["records"]],
        },
        lambda a: {**a, "records": [MARKER, *a["records"][1:]]},
        lambda a: {**a, "records": None},
        lambda a: {**a, "total": None},
        lambda a: {**a, "total": True},
        lambda a: {k: v for k, v in a.items() if k != "total"},
        lambda a: [a],
        lambda a: f"{MARKER} is no JSON",
        lambda a: "",
    ],
)
async def test_a_cut_page_is_an_error(acme: Company, bridge: Bridge, change: Any) -> None:
    bridge.records[INVOICES] = records(3)
    source = await acme.on()
    assert len((await ask(acme, source)).records) == 3
    bridge.changes = change
    with pytest.raises(Incomplete) as refused:
        await ask(acme, source)
    assert refused.value.code == "incomplete"
    assert MARKER not in str(refused.value)


async def test_the_last_page_is_shorter(acme: Company, bridge: Bridge) -> None:
    bridge.records[INVOICES] = records(5)
    source = await acme.on()
    page = await ask(acme, source, offset=4, limit=2)
    assert ([row["id"] for row in page.records], page.total) == ([5], 5)
    assert (await ask(acme, source, offset=6, limit=2)).records == []


async def test_more_records_than_asked_for_are_no_page(acme: Company, bridge: Bridge) -> None:
    bridge.records[INVOICES] = records(5)
    source = await acme.on()

    def surplus(answer: dict[str, Any]) -> dict[str, Any]:
        [first, second] = answer["records"]
        return {**answer, "records": [first, second, {**second, "id": 3}]}

    bridge.changes = surplus
    with pytest.raises(Incomplete):
        await ask(acme, source, limit=2)


async def test_only_what_was_asked_for_is_handed_on(acme: Company, bridge: Bridge) -> None:
    bridge.records[INVOICES] = records(1)
    bridge.changes = lambda a: {**a, "records": [{**a["records"][0], "narration": MARKER}]}
    [row] = (await ask(acme, await acme.on())).records
    assert "narration" not in row


async def test_a_version_without_a_field_is_asked_without_it(acme: Company, bridge: Bridge) -> None:
    bridge.records[TASKS] = records(1)
    bridge.unknown_fields = {"state"}
    source = await acme.on()
    [row] = (await ask(acme, source, TASKS)).records
    assert "state" not in row
    # Asked with it once more: the first refusal may have been a passing fault.
    assert ["state" in call.arguments["fields"] for call in bridge.calls] == [True, False, True]
    # Remembered for the source, and for this kind only.
    await ask(acme, source, TASKS)
    assert len(bridge.calls) == 4
    stored = await acme.source(source)
    assert stored is not None and list(stored.without_optional) == [TASKS]
    assert not may_test(stored, TASKS, _tasks(), [("state", "=", "1_done")])
    assert may_test(stored, TASKS, _tasks(), [("active", "=", True)])


async def test_a_filter_on_a_field_that_is_missing_is_found_out(
    acme: Company, bridge: Bridge
) -> None:
    """The kind can be read; only this question cannot be asked. The next one
    knows."""
    bridge.records[TASKS] = records(1)
    bridge.unknown_fields = {"state"}
    source = await acme.on()
    where = [["state", "not in", ["1_done"]]]
    with pytest.raises(Incomplete):
        await ask_and_keep(acme, source, TASKS, where)
    stored = await acme.source(source)
    assert stored is not None and list(stored.without_optional) == [TASKS]
    with pytest.raises(ValueError, match="state"):
        await ask(acme, source, TASKS, where=where)


@pytest.mark.parametrize("where", [[], [["state", "not in", ["1_done"]]]], ids=["all", "open"])
async def test_one_refusal_that_passes_takes_no_field_away(
    acme: Company, bridge: Bridge, where: list[Any]
) -> None:
    """A worker of the system restarts: the login works, the next call too."""
    bridge.records[TASKS] = records(1, state="1_done")

    async def once() -> None:
        if len(bridge.calls) == 1:
            raise McpToolError(MARKER)

    bridge.meanwhile = once
    source = await acme.on()
    [row] = (await ask(acme, source, TASKS, where=where)).records
    assert row["state"] == "1_done"
    assert bridge.calls[-1].arguments["domain"][: len(where)] == where
    stored = await acme.source(source)
    assert stored is not None and stored.without_optional == {}


async def test_a_field_that_was_missing_is_tried_again_after_a_week(
    acme: Company, bridge: Bridge
) -> None:
    """The system may have been updated since."""
    bridge.records[TASKS] = records(1, state="1_done")
    now = dt.datetime.now(dt.UTC)
    source = await acme.on(without_optional={TASKS: (now - dt.timedelta(days=6)).isoformat()})
    condition = [("state", "=", "1_done")]
    [row] = (await ask(acme, source, TASKS)).records
    assert "state" not in row
    week_old = {TASKS: (now - dt.timedelta(days=7, minutes=1)).isoformat()}
    await acme.change(m.WorldSource, source, without_optional=week_old)
    stored = await acme.source(source)
    assert stored is not None and may_test(stored, TASKS, _tasks(), condition)
    # Still missing: remembered for another week.
    bridge.unknown_fields = {"state"}
    await ask(acme, source, TASKS)
    stored = await acme.source(source)
    assert stored is not None and not may_test(stored, TASKS, _tasks(), condition)
    # There now: nothing is left to remember.
    bridge.unknown_fields = set()
    await acme.change(m.WorldSource, source, without_optional=week_old)
    [row] = (await ask(acme, source, TASKS)).records
    stored = await acme.source(source)
    assert stored is not None and (row["state"], stored.without_optional) == ("1_done", {})


async def ask_and_keep(acme: Company, source_id: uuid.UUID, entity: str, where: list[Any]) -> None:
    """As a caller that stores what was learnt before it goes on."""
    async with acme.app_session(acme.tenant) as db:
        source = await db.get_one(m.WorldSource, source_id)
        login = await db.get_one(m.Credential, acme.login)
        try:
            await fetch_page(
                db, source, entity, login=login, where=where, order="id", offset=0, limit=1
            )
        except Incomplete as exc:
            failed = exc
        await db.flush()
    raise failed


def _tasks() -> Any:
    from oc8.world.sources import mapped

    found = mapped(odoo(uuid.uuid4()))
    assert found is not None
    return found[1].entities[TASKS]


async def test_a_persons_login_teaches_the_source_nothing(acme: Company, bridge: Bridge) -> None:
    """What one person may not see says nothing of the organisation's login."""
    bridge.records[TASKS] = records(1)
    bridge.unknown_fields = {"state"}
    anna = await acme.person("anna")
    own = await acme.credential(owner=anna)
    source = await acme.on()
    assert (await ask(acme, source, TASKS, login=own)).total == 1
    assert bridge.calls[-1].identity.on_behalf_of == anna
    stored = await acme.source(source)
    assert stored is not None and stored.without_optional == {}


async def test_a_kind_that_is_closed_is_not_a_refused_login(acme: Company, bridge: Bridge) -> None:
    with pytest.raises(LoginRefused) as refused:
        await ask(acme, await acme.on(), TASKS)
    assert refused.value.code == "kind_not_readable"


@pytest.mark.parametrize(
    ("reason", "error", "code"),
    [
        ("auth", LoginRefused, "login_refused"),
        ("unreachable", SourceUnavailable, "unreachable"),
        # A proxy's 502 while the system restarts.
        ("invalid", SourceUnavailable, "unreachable"),
        ("", SourceUnavailable, "unreachable"),
    ],
)
async def test_a_refusal_is_told_apart_by_checking_the_login(
    acme: Company, bridge: Bridge, reason: str, error: type[Any], code: str
) -> None:
    bridge.records[TASKS] = records(1)
    bridge.login_problem = reason
    source = await acme.on()
    with pytest.raises(error) as refused:
        await ask(acme, source, TASKS)
    assert refused.value.code == code
    # A short failure must not pass for a version without the field.
    stored = await acme.source(source)
    assert stored is not None and stored.without_optional == {}


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (McpThrottled(MARKER, None), "busy"),
        (TimeoutError(MARKER), "no_answer"),
        (RuntimeError(MARKER), "unreachable"),
    ],
    ids=["busy", "slow", "broken"],
)
async def test_what_the_system_says_goes_nowhere(
    acme: Company,
    bridge: Bridge,
    caplog: pytest.LogCaptureFixture,
    failure: BaseException,
    code: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    bridge.records[INVOICES] = records(1)
    bridge.fails = failure
    source = await acme.on()
    with pytest.raises(SourceUnavailable) as refused:
        await ask(acme, source)
    assert refused.value.code == code
    assert MARKER not in f"{refused.value!r}{caplog.text}"
    assert refused.value.__cause__ is None and refused.value.__suppress_context__


async def test_a_refusals_text_goes_nowhere(
    acme: Company, bridge: Bridge, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bridge.fails = McpToolError(MARKER)
    with pytest.raises(LoginRefused) as refused:
        await ask(acme, await acme.on())
    assert MARKER not in f"{refused.value!r}{caplog.text}"


async def test_nor_does_what_the_check_of_the_login_ran_into(
    acme: Company,
    bridge: Bridge,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def broken(_: Any) -> None:
        raise RuntimeError(MARKER)

    async def load(*_: Any, **__: Any) -> Any:
        return broken

    monkeypatch.setattr(credentials, "_load_validator", load)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(SourceUnavailable) as refused:
        await ask(acme, await acme.on(), TASKS)
    assert refused.value.code == "unreachable"
    assert "credential check" in caplog.text
    assert MARKER not in f"{refused.value!r}{caplog.text}"


async def test_a_tool_nobody_tested_is_asked(acme: Company, bridge: Bridge) -> None:
    """For a shipped tool the mark also means that: the system's answer decides."""
    bridge.records[INVOICES] = records(1)
    source = await acme.on()
    await acme.change(m.McpConnection, acme.conn.id, connected=False)
    assert (await ask(acme, source)).total == 1


async def test_a_row_out_of_use_is_not_asked(acme: Company, bridge: Bridge) -> None:
    source = await acme.on()
    config = {**acme.conn.config, RETIRED_KEY: str(uuid.uuid4())}
    await acme.change(m.McpConnection, acme.conn.id, config=config)
    with pytest.raises(SourceUnavailable) as refused:
        await ask(acme, source)
    assert (refused.value.code, bridge.calls) == ("unknown_connection", [])
    assert await acme.rows() == 2


@pytest.mark.parametrize("reason", [None, "auth"])
async def test_one_check_of_the_login_serves_a_whole_pass(
    acme: Company, bridge: Bridge, reason: str | None
) -> None:
    bridge.login_problem = reason
    source = await acme.on()
    check = LoginCheck()
    codes = []
    for entity in (TASKS, INVOICES, "crm.lead"):
        with pytest.raises(LoginRefused) as refused:
            await ask(acme, source, entity, check=check)
        codes.append(refused.value.code)
    assert codes == ["login_refused" if reason else "kind_not_readable"] * 3
    assert bridge.checks == 1


async def test_a_capa_that_is_switched_off_is_not_asked(acme: Company, bridge: Bridge) -> None:
    source = await acme.on()
    async with acme.app_session(acme.tenant) as db:
        from sqlalchemy import update

        await db.execute(update(m.CapaInstallation).values(status="disabled"))
    with pytest.raises(SourceUnavailable) as refused:
        await ask(acme, source)
    assert (refused.value.code, bridge.calls) == ("not_enabled", [])


async def test_a_renamed_connection_is_asked_as_before(acme: Company, bridge: Bridge) -> None:
    """A login resolves by the tool's name in a run; the map names its login."""
    bridge.records[INVOICES] = records(1)
    source = await acme.on()
    await acme.change(m.McpConnection, acme.conn.id, name="erp")
    assert (await ask(acme, source)).total == 1
    assert PASSWORD in bridge.calls[-1].env.values()


async def test_another_place_is_not_asked(acme: Company, bridge: Bridge) -> None:
    bridge.records[INVOICES] = records(1)
    source = await acme.on()
    elsewhere = await acme.credential(database="other")
    with pytest.raises(SourceUnavailable) as refused:
        await ask(acme, source, login=elsewhere)
    assert (refused.value.code, bridge.calls) == ("place_changed", [])


async def test_an_address_that_changes_meanwhile_ends_the_page(
    acme: Company, bridge: Bridge
) -> None:
    bridge.records[INVOICES] = records(1)
    source = await acme.on()

    async def moved() -> None:
        await acme.change(
            m.Credential,
            acme.login,
            field_values={"url": "https://new.acme.test", "database": "acme", "username": "reader"},
        )

    bridge.meanwhile = moved
    with pytest.raises(SourceUnavailable) as refused:
        await ask(acme, source)
    assert (refused.value.code, len(bridge.calls)) == ("place_changed", 1)


async def test_a_login_with_something_missing_is_not_used(acme: Company, bridge: Bridge) -> None:
    source = await acme.on()
    await acme.change(m.Credential, acme.login, secret_refs={})
    with pytest.raises(LoginRefused) as refused:
        await ask(acme, source)
    assert (refused.value.code, bridge.calls) == ("login_incomplete", [])


async def test_a_login_of_another_kind_is_not_used(acme: Company, bridge: Bridge) -> None:
    source = await acme.on()
    await acme.change(m.Credential, acme.login, credential_type="s3_api")
    with pytest.raises(LoginRefused) as refused:
        await ask(acme, source)
    assert (refused.value.code, bridge.calls) == ("wrong_login", [])
