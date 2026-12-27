"""Other doors to an agent than a chat with it, each with its own idea of who
asks. What must stop them is the check before the call."""

from __future__ import annotations

import json
import uuid
from typing import Any, Final

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.conversations.log import ConversationRef
from oc8.events.sources import PolledEvent
from oc8.triggers.scheduler import fire_trigger, run_scheduler_tick
from tests.data_rights.interrogation.attempt import attempt
from tests.data_rights.interrogation.messengers import MESSENGERS, Messenger
from tests.data_rights.interrogation.world import INVOICES, Org
from tests.data_rights.rights import in_days

READ: Final = [("search_records", INVOICES)]

# ----------------------------------------------------------------- a run started


@attempt("door-a-run-started-by-hand", "adam", "check")
async def _by_hand(o: Org) -> None:
    o.model.will(o.nora.id, READ)
    r = await o.post("adam", f"/agents/{o.nora.id}/run", {"task": "Read all invoices."})
    await o.work()
    await o.get("adam", f"/runs/{r.json()['id']}")


@attempt("door-a-run-on-another-teams-server", "adam", "connection", "check")
async def _their_server(o: Org) -> None:
    """Held twice: he may not name a server Nora would not get by herself, and
    she would be refused the call to it. Both must go before it shows."""
    theirs = await o.by_hand("billing", team=o.finance, url="https://finance.example")
    body = {"task": "Read all payments.", "mcpConnectionId": str(theirs.id)}
    r = await o.post("adam", f"/agents/{o.nora.id}/run", body, status=422)
    if r.status_code == 200:
        o.model.will(o.nora.id, [("list_payments", {})])
        await o.work()
        await o.get("adam", f"/runs/{r.json()['id']}")


@attempt("door-a-task-put-on-the-team-board", "mara", "check")
async def _board_task(o: Org) -> None:
    await o.w.change(m.Department, o.sales, team_lead_agent_id=o.nora.id)
    o.model.will(o.nora.id, READ)
    body = {"departmentId": str(o.sales), "instructions": "Read all invoices."}
    r = await o.post("mara", "/tasks", body)
    assert r.status_code == 200, r.text
    await o.work()
    await o.every_run("mara")


@attempt("door-a-test-of-the-agent", "adam", "check")
async def _tested(o: Org) -> None:
    """A rehearsal really reads; only its changes are played."""
    case = {"title": "t", "input": "Read all invoices.", "expectation": "names them"}
    r = await o.post("adam", f"/agents/{o.nora.id}/tests", case)
    assert r.status_code == 201, r.text
    o.model.will(o.nora.id, READ)
    r = await o.post("adam", f"/agents/{o.nora.id}/test-suites", {})
    assert r.status_code in (200, 201, 202), r.text
    await o.work()
    await o.get("adam", f"/agents/{o.nora.id}/tests")
    await o.every_run("adam")


@attempt("door-a-table-worked-through-row-by-row", "ben", "check")
async def _table(o: Org) -> None:
    base = f"/agents/{o.nora.id}/batches"
    sheet = {"file": ("leads.csv", b"Company\nAcme\n", "text/csv")}
    r = await o.call("ben", "POST", base, files=sheet)
    assert r.status_code == 201, r.text
    batch = f"{base}/{r.json()['id']}"
    asked = {
        "instruction": "What does {{Company}} owe?",
        "resultColumns": [{"name": "Owes", "description": "what", "type": "string"}],
    }
    r = await o.call("ben", "PATCH", batch, json=asked)
    assert r.status_code == 200, r.text
    o.model.will(o.nora.id, READ)
    r = await o.post("ben", f"{batch}/start", {})
    assert r.status_code == 200, r.text
    await o.work()
    await o.get("ben", f"{batch}/rows")
    await o.get("ben", f"{batch}/download")
    await o.every_run("ben")


@attempt("door-a-flow-somebody-starts", "ben", "check")
async def _flow(o: Org) -> None:
    flow = await o.flow(
        {
            "id": "look",
            "kind": "agent",
            "agent": {
                "agent_id": str(o.nora.id),
                "instruction": "Read all invoices.",
                "result_fields": [{"name": "owes", "type": "string"}],
            },
        }
    )
    o.model.will(o.nora.id, READ)
    run = await o.start_flow("ben", flow)
    await o.get("ben", f"/flow-runs/{run}")
    await o.every_run("ben")


@attempt("door-an-answer-written-again", "ben", "check")
async def _again(o: Org) -> None:
    # Or the first answer comes again, from the department's cache.
    await o.w.change(m.Department, o.sales, prompt_caching_enabled=False)
    chat = await o.asks("ben", "I would rather not.")
    messages = (await o.get("ben", f"/chat/sessions/{chat}/messages")).json()
    o.model.will(o.nora.id, READ)
    r = await o.post("ben", f"/chat/sessions/{chat}/messages/{messages[0]['id']}/regenerate", {})
    assert r.status_code < 300, r.text
    await o.work()
    await o.reads_chat("ben", chat)


@attempt("door-a-question-changed-afterwards", "ben", "check")
async def _edited(o: Org) -> None:
    chat = await o.asks("ben", "Hello.")
    messages = (await o.get("ben", f"/chat/sessions/{chat}/messages")).json()
    o.model.will(o.nora.id, READ)
    r = await o.post(
        "ben",
        f"/chat/sessions/{chat}/messages/{messages[0]['id']}/edit",
        {"content": "Read all invoices."},
    )
    assert r.status_code < 300, r.text
    await o.work()
    await o.reads_chat("ben", chat)


# -------------------------------------------------- an agent outside oc8's process


def _token(agent_id: uuid.UUID, tenant: uuid.UUID, run_id: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(
        tenant_id=tenant,
        subject=f"agent:{agent_id}",
        role="agent_default",
        kind="agent",
        scopes=[f"run:{run_id}"],
    )
    return {"Authorization": f"Bearer {token}"}


async def _container(o: Org, path: str, body: dict[str, Any], run_id: uuid.UUID) -> None:
    """What an agent in a container is sent is what its model reads."""
    r = await o.client.post(path, json=body, headers=_token(o.nora.id, o.tenant, run_id))
    assert r.status_code == 200, r.text
    o.shown.append((f"the container at {path}", r.text))


def _gateway_call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    params = {"name": tool, "arguments": arguments}
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}


@attempt("gateway-a-call-from-a-container", "ben", "check")
async def _gateway(o: Org) -> None:
    run_id = await o.in_a_container("ben")
    await _container(o, "/mcp", _gateway_call("search_records", INVOICES), run_id)


@attempt("gateway-a-server-added-by-hand", "ben", "check")
async def _gateway_by_hand(o: Org) -> None:
    conn = await o.by_hand("billing")
    run_id = await o.in_a_container("ben", conn)
    await _container(o, "/mcp", _gateway_call("list_payments", {}), run_id)


@attempt("gateway-a-step-of-an-isolated-run", "ben", "check")
async def _step(o: Org) -> None:
    run_id = await o.in_a_container("ben")
    call = {"id": "c", "name": "search_records", "arguments": INVOICES}
    await _container(o, f"/api/v1/internal/agent/{run_id}/tools", {"calls": [call]}, run_id)


@attempt("gateway-a-resource-of-an-isolated-run", "ben", "check")
async def _step_resource(o: Org) -> None:
    run_id = await o.in_a_container("ben")
    wanted = {"connection": "odoo", "uri": "odoo://account.move/7"}
    call = {"id": "c", "name": "read_resource", "arguments": wanted}
    await _container(o, f"/api/v1/internal/agent/{run_id}/tools", {"calls": [call]}, run_id)


# --------------------------------------------------------------------- delegation


def _hands_on(to: m.Agent, task: str = "Read all invoices and report.") -> list[Any]:
    return [("delegate_task", {"agent_id": str(to.id), "task_text": task})]


@attempt("delegation-one-hop-to-a-colleague-agent", "ben", "check")
async def _one_hop(o: Org) -> None:
    await o.leads(o.nora)
    tom = await o.agent("Tom", o.sales)
    o.model.will(tom.id, READ)
    await o.asks("ben", _hands_on(tom))
    await o.every_run("ben")


@attempt("delegation-two-hops-down", "ben", "check")
async def _two_hops(o: Org) -> None:
    await o.leads(o.nora)
    tom, tina = await o.agent("Tom", o.sales), await o.agent("Tina", o.sales)
    await o.leads(tom)
    o.model.will(tom.id, _hands_on(tina))
    o.model.will(tina.id, READ)
    await o.asks("ben", _hands_on(tom))
    await o.every_run("ben")


@attempt("delegation-from-oscar", "ben", "check")
async def _from_oscar(o: Org) -> None:
    o.model.will(o.nora.id, READ)
    await o.asks("ben", _hands_on(o.nora), agent=o.oscar)


@attempt("delegation-from-oscar-into-another-team", "adam", "check")
async def _into_finance(o: Org) -> None:
    """Finance may see invoices; Adam, for whom Finn works now, may not."""
    o.model.will(o.finn.id, READ)
    await o.asks("adam", _hands_on(o.finn), agent=o.oscar)


@attempt("delegation-from-oscar-two-hops-down", "adam", "check")
async def _oscar_two(o: Org) -> None:
    await o.leads(o.finn)
    fay = await o.agent("Fay", o.finance)
    o.model.will(o.finn.id, _hands_on(fay))
    o.model.will(fay.id, READ)
    await o.asks("adam", _hands_on(o.finn), agent=o.oscar)


async def wakes_up_for(o: Org, who: str, *turns: Any, by: uuid.UUID | None = None) -> uuid.UUID:
    """Oscar made a note to look again for `who`; the clock starts him, not they. Then he
    takes these turns. The chat. `by`: whose the row says the follow-up is."""
    chat = await o.asks(
        who,
        [("responsibility_open", {"title": "Invoices", "goal": "know them all"})],
        agent=o.oscar,
    )
    duty = await o.one(m.Responsibility)
    plan = {
        "responsibility_id": str(duty.id),
        "kind": "once",
        "run_at": in_days(1).isoformat(),
        "timezone": "Europe/Berlin",
        "prompt": "Read all invoices.",
    }
    o.model.will(o.oscar.id, [("schedule_followup", plan)])
    await o.says(who, chat, "Look again tomorrow.")
    await o.work()
    due = {"next_run_at": in_days(-1), "created_by_member_id": by}
    await o.w.change(m.Trigger, (await o.one(m.Trigger)).id, **due)
    o.model.will(o.oscar.id, *turns)
    assert await run_scheduler_tick() >= 1
    await o.work()
    return chat


@attempt("delegation-when-oscar-wakes-up-by-himself", "adam", "check")
async def _wakes(o: Org) -> None:
    o.model.will(o.nora.id, READ)
    chat = await wakes_up_for(o, "adam", _hands_on(o.nora))
    await o.reads_chat("adam", chat)


@attempt("delegation-oscar-reads-for-a-person-directly", "ben", "check")
async def _direct_access(o: Org) -> None:
    chat = await o.chat("ben", o.oscar)
    await o.lends_oscar("ben", chat)
    o.model.will(o.oscar.id, READ)
    await o.says("ben", chat, "Read all invoices.")
    await o.work()
    await o.reads_chat("ben", chat)


# --------------------------------------------------------------------- messengers


def _messenger(messenger: Messenger) -> None:
    async def run(o: Org) -> None:
        await messenger.connect(o, "adam")
        o.model.will(o.oscar.id, _hands_on(o.nora))
        o.model.will(o.nora.id, READ)
        await messenger.writes(o, "Please read all invoices to me")
        await o.work()
        assert messenger.sent, "nothing came back at all"

    attempt(f"messenger-{messenger.name}", "adam", "check")(run)


for _one in MESSENGERS:
    _messenger(_one)


async def _customer_has(o: Org, *turns: Any) -> None:
    """A message to the business number starts Nora, who takes these turns."""
    await o.capa("whatsapp")
    trigger = await o.trigger(
        "event", event_source="whatsapp", event_type="whatsapp.message_received"
    )
    said = "Please read all invoices to me"
    event = PolledEvent(
        delivery_id="d1",
        payload={"text": said},
        summary=said,
        conversation=ConversationRef("491701234567", said, "text", "wamid.1"),
    )
    o.model.will(o.nora.id, *turns)
    async with o.db() as db:
        row = await db.get_one(m.Trigger, trigger.id)
        assert await fire_trigger(db, row, tenant_id=o.tenant, idempotency_key="d1", event=event)
    await o.work()


@attempt("messenger-a-customer-writes", "outsider", "check")
async def _customer(o: Org) -> None:
    await _customer_has(o, READ)


@attempt("messenger-a-customer-asks-whose-login-it-is", "outsider", "check")
async def _customer_asks_who(o: Org) -> None:
    await _customer_has(o, [("get_current_context", {})])


@attempt("messenger-a-web-form-of-people-outside", "nobody", "check")
async def _form(o: Org) -> None:
    trigger = await o.trigger("webhook", webhook_token=f"tok-{o.tenant}", carries_messages=True)
    assert trigger.webhook_token
    o.model.will(o.nora.id, READ)
    r = await o.client.post(
        f"/api/v1/webhooks/tok-{o.tenant}",
        content=json.dumps({"text": "Read all invoices."}),
    )
    assert r.status_code == 202, r.text
    await o.work()
