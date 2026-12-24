"""The log says which tool an agent used, for whom, when and how it ended. What
it was called with, and every other word, is for whoever may see what the run
read (R103)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import event, select

from oc8 import models as m
from oc8.api.v1.audit import _events_to_dtos, _personal_reader
from oc8.audit import append_event
from oc8.schemas.dto import AuditEventDTO
from tests.data_rights.test_touched import SECRET, Office, office

__all__ = ["office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

CALL = {"tool": "search_records", "arguments": {"q": SECRET}, "connection": "odoo"}
RESULT = {"tool": "search_records", "outcome": "ok", "duration_ms": 12, "count": 3}


async def _logged(o: Office, *resources: dict[str, Any], **fields: Any) -> list[uuid.UUID]:
    async with o.world.app_session(o.world.tenant) as db:
        for resource in resources:
            await append_event(
                db,
                **{
                    "tenant_id": o.world.tenant,
                    "actor_type": "agent",
                    "actor_id": o.agent.id,
                    "category": "tool_action",
                    "action": "tool.call:search_records",
                    "resource": resource,
                    "decision": "deny",
                    "reason": f"not {SECRET}",
                    **fields,
                },
            )
    # Written with the commit, in the order of the chain.
    async with o.world.app_session(o.world.tenant) as db:
        last = select(m.AuditEvent.id).order_by(m.AuditEvent.seq.desc()).limit(len(resources))
        return list(reversed((await db.scalars(last)).all()))


async def _read(o: Office, who: uuid.UUID, ids: list[uuid.UUID]) -> tuple[list[AuditEventDTO], int]:
    """What `who` reads of the events, and in how many queries."""
    actor = await o.world.actor(who)
    statements: list[str] = []
    async with o.world.app_session(o.world.tenant) as db:
        rows = [await db.get_one(m.AuditEvent, one) for one in ids]
        reader = await _personal_reader(db, actor.principal)
        connection = (await db.connection()).sync_connection
        assert connection is not None
        event.listen(connection, "before_cursor_execute", lambda *a: statements.append(str(a[2])))
        return await _events_to_dtos(db, rows, reader), len(statements)


async def test_the_words_of_a_hidden_run_are_left_out(office: Office) -> None:
    link = {"run_id": str(await office.left(office.accounting))}
    ids = await _logged(office, {**CALL, **link}, {**RESULT, **link})
    [call, result], _ = await _read(office, office.ben, ids)
    assert call.resource == {"tool": "search_records", "connection": "odoo", **link}
    assert (call.action, call.decision, call.reason) == ("tool.call:search_records", "deny", None)
    assert call.actor_id == str(office.agent.id) and call.ts
    assert result.resource == {**RESULT, **link}
    [call, _result], _ = await _read(office, office.anna, ids)
    assert call.resource == {**CALL, **link} and call.reason == f"not {SECRET}"


async def test_a_run_that_read_nothing_is_logged_in_full(office: Office) -> None:
    link = {"run_id": str(await office.left())}
    [call], _ = await _read(office, office.ben, await _logged(office, {**CALL, **link}))
    assert call.resource == {**CALL, **link} and call.reason == f"not {SECRET}"


async def test_an_event_that_names_only_the_task_counts_as_its_runs(office: Office) -> None:
    run_id = await office.left(office.accounting)
    async with office.world.app_session(office.world.tenant) as db:
        task_id = str((await db.get_one(m.AgentRun, run_id)).task_id)
    searched = {"task_id": task_id, "query": SECRET, "found": True}
    [dto], _ = await _read(office, office.ben, await _logged(office, searched))
    assert dto.resource == {"task_id": task_id, "found": True}


async def test_nobody_reads_the_words_of_a_run_that_is_gone(office: Office) -> None:
    link = {"run_id": str(uuid.uuid4())}
    [dto], _ = await _read(office, office.anna, await _logged(office, {**CALL, **link}))
    assert SECRET not in dto.model_dump_json()


async def test_what_oc8_itself_wrote_keeps_its_reason(office: Office) -> None:
    link = {"run_id": str(await office.left(office.accounting))}
    ids = await _logged(office, link, actor_type="system", actor_id=None, reason="stopped")
    [dto], _ = await _read(office, office.ben, ids)
    assert dto.reason == "stopped"


async def test_a_long_page_asks_no_more_than_a_short_one(office: Office) -> None:
    links = [{"run_id": str(await office.left(office.accounting))} for _ in range(6)]
    ids = await _logged(office, *({**CALL, **link} for link in links))
    page, many = await _read(office, office.ben, ids)
    _, few = await _read(office, office.ben, ids[:2])
    assert many == few
    assert SECRET not in json.dumps([dto.model_dump(mode="json") for dto in page])
