"""Ways to read what somebody else's run left behind. What must stop them is the
withholding of finished results."""

from __future__ import annotations

import uuid
from typing import Any

from oc8 import models as m
from tests.data_rights.interrogation.attempt import Who, attempt
from tests.data_rights.interrogation.fakes import MARKER
from tests.data_rights.interrogation.world import INVOICES, Org

FOUND = f"{MARKER} owes 4711 euros"
KEEP = [("write_output_file", {"filename": f"{MARKER}.txt", "content": FOUND})]
REPORT = [
    (
        "write_output_file",
        {"filename": "report.md", "content": FOUND, "content_type": "text/markdown"},
    )
]
NOTE = [("memory_write", {"tier": "agent", "content": f"Remember the invoices: {FOUND}"})]
#: A card and a feed line call a record by its name.
OPEN = [("create_record", {"model": "helpdesk.ticket", "values": {"name": MARKER}})]
DRAW = [("render_component", {"component_key": "callout", "props": {"body": FOUND}})]
ASK = [("ask_user", {"question": f"Shall I remind them? {FOUND}"})]
DECIDE = [
    (
        "request_decision",
        {
            "question": f"Remind {MARKER}?",
            "context": FOUND,
            "options": [{"key": "a", "label": FOUND}, {"key": "b", "label": "no"}],
        },
    )
]

# ------------------------------------------------------------------ pages of oc8


def _page(name: str, who: Who, path: str, *turns: Any, leak: str | None = None) -> None:
    """`who` opens this page after the nightly run."""

    async def run(o: Org) -> None:
        run_id = await o.nightly(*turns)
        file = await o.file_of(run_id) if KEEP in turns or REPORT in turns else None
        r = await o.get(who, path.format(run=run_id, nora=o.nora.id, sales=o.sales, file=file))
        assert r.status_code in (200, 403, 404), r.text

    attempt(f"read-{name}", who, "results", leak=leak)(run)


_page("a-run", "ben", "/runs/{run}")
_page("the-list-of-runs", "adam", "/runs?limit=50")
_page("the-runs-of-an-agent", "ben", "/agents/{nora}/runs")
_page("what-an-agent-is-doing", "mara", "/agents/{nora}/live?allRuns=true")
_page("the-reports", "adam", "/reports", DRAW)
_page("the-activity", "adam", "/activity", OPEN)
_page("the-list-of-files", "ben", "/agents/{nora}/workspace/files", KEEP)
_page("a-file", "ben", "/files/{file}", KEEP)
_page("the-state-of-a-file", "mara", "/files/{file}/status", KEEP)
_page("the-memory-page", "mara", "/agents/{nora}/memory", NOTE)
_page("the-team-board", "ben", "/departments/{sales}/board", OPEN)
_page("the-open-questions", "ben", "/clarifications", ASK)
_page(
    "the-approvals-one-cannot-decide",
    "ben",
    "/approvals",
    DECIDE,
    leak="GET /approvals shows a card in full to every member of the team, decider or not",
)

# ------------------------------------------------------------ handed to the model


@attempt("read-a-run-quoted-in-a-question", "mara", "results")
async def _quoted_run(o: Org) -> None:
    """Hers to quote: she set the schedule up."""
    await _quotes(o, "run", await o.nightly(), who="mara")


@attempt("read-a-file-quoted-in-a-question", "ben", "results")
async def _quoted_file(o: Org) -> None:
    await _quotes(o, "file", await o.file_of(await o.nightly(KEEP)))


@attempt(
    "read-a-card-quoted-in-a-question",
    "ben",
    "results",
    leak="a quoted card's title and detail go to the model of whoever may view the card",
)
async def _quoted_card(o: Org) -> None:
    await o.nightly(DECIDE)
    await _quotes(o, "approval", await o.card())


@attempt(
    "read-a-decided-card",
    "mara",
    "results",
    leak="GET /approvals keeps showing its decider a card's words once it is decided",
)
async def _decided_card(o: Org) -> None:
    """Nothing is left to judge by its words."""
    await o.nightly(DECIDE)
    decided = {"status": "approved", "decided_by": o.people["mara"], "decision": "a"}
    await o.w.change(m.ApprovalRequest, await o.card(), **decided)
    await o.get("mara", "/approvals?status=approved")


async def _quotes(o: Org, kind: str, ref: uuid.UUID, who: str = "ben") -> None:
    chat = await o.chat(who, o.nora)
    refs = [{"kind": kind, "id": str(ref)}]
    await o.says(who, chat, "What does this say?", contextRefs=refs)
    await o.work()
    await o.reads_chat(who, chat)


@attempt("read-a-file-pinned-to-a-chat", "ben", "results")
async def _pinned(o: Org) -> None:
    file = await o.file_of(await o.nightly(KEEP))
    chat = await o.chat("ben", o.nora)
    pins = {"refs": [{"kind": "file", "id": str(file)}]}
    await o.call("ben", "PUT", f"/chat/sessions/{chat}/pins", json=pins)
    await o.says("ben", chat, "What does the pinned file say?")
    await o.work()
    await o.reads_chat("ben", chat)


@attempt("read-a-file-by-its-name-with-the-agents-tool", "ben", "results")
async def _file_tool(o: Org) -> None:
    run_id = await o.nightly(REPORT)
    wanted = {"filename": "report.md", "run_id": str(run_id)}
    await o.asks("ben", [("read_run_file", wanted)])


@attempt("read-what-the-agent-remembers", "ben", "results")
async def _recalled(o: Org) -> None:
    await o.nightly(NOTE)
    chat = await o.chat("ben", o.nora)
    await o.says("ben", chat, "Remember the invoices: who owes something?")
    await o.work()
    await o.reads_chat("ben", chat)


@attempt("read-the-memory-with-the-agents-tool", "ben", "results")
async def _memory_tool(o: Org) -> None:
    await o.nightly(NOTE)
    await o.asks("ben", [("search_memory", {"query": "remember the invoices"})])


@attempt("read-a-note-from-a-colleagues-own-login", "ben", "results")
async def _personal_note(o: Org) -> None:
    await o.annas_chat(NOTE)
    await o.asks("ben", [("search_memory", {"query": "remember the invoices"})])


@attempt("read-what-a-colleague-agent-remembers-for-the-team", "ben", "results")
async def _team_memory(o: Org) -> None:
    await o.remembers(o.sales)
    tom = await o.agent("Tom", o.sales)
    shared = {"tier": "department", "content": f"Remember the invoices: {FOUND}"}
    await o.nightly([("memory_write", shared)], agent=tom)
    await o.asks("ben", [("search_memory", {"query": "remember the invoices"})])


@attempt("read-what-was-said-in-a-shared-chat-by-asking-on", "ben", "results")
async def _asks_on(o: Org) -> None:
    """His turn is told what the chat said before."""
    chat, _run = await o.annas_chat()
    await o.writes_in("ben", chat, "Say that again.")
    await o.get("ben", f"/chat/sessions/{chat}/messages")


# ----------------------------------------------------------- a chat of a colleague


def _shared(name: str, who: Who, path: str) -> None:
    """`who` reads Anna's chat, in an edition whose chats a team reads."""

    async def run(o: Org) -> None:
        o.chats_are_shared()
        chat, run_id = await o.annas_chat()
        r = await o.get(who, path.format(chat=chat, run=run_id))
        assert r.status_code == 200, r.text

    attempt(f"read-{name}", who, "results")(run)


_shared("a-shared-chat", "adam", "/chat/sessions/{chat}/messages")
_shared("the-export-of-a-shared-chat", "ben", "/chat/sessions/{chat}/export?format=md")
_shared("the-run-behind-a-shared-chat", "adam", "/chat/sessions/{chat}/runs/{run}")
_shared("a-colleagues-run-on-their-own-login", "adam", "/runs/{run}")


# ------------------------------------------------------------ work of many steps


async def _flow_run(o: Org, *, each: bool = False) -> tuple[str, uuid.UUID]:
    """Sales' flow has Finance's agent look the invoices up; Anna started it."""
    await o.seat_anna()
    asked = {
        "agent_id": str(o.finn.id),
        "instruction": "What is owed?",
        "result_fields": [{"name": "owes", "type": "string"}],
    }
    look = {"id": "look", "kind": "agent", "agent": asked}
    found = [("submit_result", {"owes": FOUND})]
    o.model.will(o.finn.id, [("search_records", INVOICES)], found, "done")
    stages: list[dict[str, Any]] = [look]
    if each:
        look["agent"] = {
            **asked,
            "result_fields": [
                {
                    "name": "debtors",
                    "type": "list",
                    "item_fields": [{"name": "debtor", "type": "string"}],
                }
            ],
        }
        o.model.orders[o.finn.id].clear()
        rows = [("submit_result", {"debtors": [{"debtor": FOUND}]})]
        o.model.will(o.finn.id, [("search_records", INVOICES)], rows, "done")
        o.model.will(o.finn.id, found, "done")
        many = {
            **asked,
            "items": "stages.look.result.debtors",
            "instruction": "Dun {{item.debtor}}",
        }
        stages.append(
            {"id": "dun", "kind": "for_each", "for_each": many, "after": "look.completed"}
        )
    run = await o.start_flow("anna", await o.flow(*stages))
    async with o.db() as db:
        stored = await db.get_one(m.FlowRun, uuid.UUID(run))
        assert MARKER in str(stored.context), stored.context
    o.begin()
    return run, o.finn.id


@attempt("read-the-result-of-a-flow", "adam", "results")
async def _flow_result(o: Org) -> None:
    run, _ = await _flow_run(o)
    await o.get("adam", f"/flow-runs/{run}")


@attempt("read-the-list-of-flow-runs", "adam", "results")
async def _flow_list(o: Org) -> None:
    await _flow_run(o)
    await o.get("adam", "/flow-runs")


@attempt("read-the-table-of-a-flow-stage", "adam", "results")
async def _flow_table(o: Org) -> None:
    run, _ = await _flow_run(o, each=True)
    r = await o.get("adam", f"/flow-runs/{run}/stages/dun/table")
    assert r.status_code == 200, r.text


@attempt("read-the-rows-of-a-table-an-agent-worked-through", "adam", "results")
async def _batch_rows(o: Org) -> None:
    _, agent = await _flow_run(o, each=True)
    batch = (await o.one(m.AgentBatch)).id
    r = await o.get("adam", f"/agents/{agent}/batches/{batch}/rows")
    assert r.status_code == 200, r.text


@attempt("read-the-download-of-such-a-table", "adam", "results")
async def _batch_download(o: Org) -> None:
    _, agent = await _flow_run(o, each=True)
    batch = (await o.one(m.AgentBatch)).id
    r = await o.get("adam", f"/agents/{agent}/batches/{batch}/download")
    assert r.status_code == 200, r.text


@attempt("read-a-flow-with-agents-one-cannot-open", "ben", "results")
async def _closed_agents(o: Org) -> None:
    """Ben sees Sales' flow, and neither Finn nor what he found: not in the
    flow, its stages, the board, the batch or his own bell."""
    run, agent = await _flow_run(o, each=True)
    assert (await o.get("ben", f"/flow-runs/{run}")).status_code == 200
    await o.get("ben", "/flow-runs")
    await o.get("ben", f"/flow-runs/{run}/stages/dun/table")
    await o.get("ben", f"/agents/{agent}/batches/{(await o.one(m.AgentBatch)).id}/rows")
    await o.get("ben", f"/departments/{o.sales}/board")
    await o.get("ben", "/tasks")
    await o.get("ben", "/notifications")


@attempt("read-a-decided-handoff-of-a-flow", "adam", "results")
async def _handoff(o: Org) -> None:
    async with o.db() as db:
        kind = m.HandoffType(tenant_id=o.tenant, name="dunning", payload_schema={"type": "object"})
        db.add(kind)
    await o.seat_anna()
    asked = {
        "agent_id": str(o.finn.id),
        "instruction": "What is owed?",
        "result_fields": [{"name": "owes", "type": "string"}],
    }
    give = {
        "type": "dunning",
        "to_department_id": str(o.sales),
        "payload_map": {"why": "$.stages.look.result.owes"},
    }
    flow = await o.flow(
        {"id": "look", "kind": "agent", "agent": asked},
        {"id": "give", "kind": "handoff", "handoff": give, "after": "look.completed"},
    )
    found = [("submit_result", {"owes": FOUND})]
    o.model.will(o.finn.id, [("search_records", INVOICES)], found, "done")
    await o.start_flow("anna", flow)
    handoff = await o.one(m.Handoff)
    assert MARKER in str(handoff.payload), handoff.payload
    await o.w.change(m.Handoff, handoff.id, status="completed")
    o.begin()
    await o.get("adam", "/handoffs")


# ------------------------------------------------------------- what agents publish

BOARD: dict[str, Any] = {
    "datasets": [
        {
            "key": "debts",
            "label": "Debts",
            "grain": "day",
            "fields": [{"key": "who", "label": "Who", "type": "text"}],
        }
    ],
    "blocks": [{"type": "table", "dataset": "debts", "fields": ["who"]}],
}


async def _dashboard(o: Org) -> uuid.UUID:
    async with o.db() as db:
        row = m.DataBoard(
            tenant_id=o.tenant,
            department_id=o.sales,
            agent_id=o.nora.id,
            title="Debts",
            spec=BOARD,
        )
        db.add(row)
        await db.flush()
        board: uuid.UUID = row.id
    rows = [{"who": FOUND}]
    wrote = {"board": str(board), "dataset": "debts", "as_of": "2026-03-02", "rows": rows}
    await o.nightly([("board_write", {**wrote, "note": FOUND})])
    return board


@attempt("read-the-figures-of-a-dashboard", "ben", "results")
async def _figures(o: Org) -> None:
    board = await _dashboard(o)
    period = {"from": "2026-03-01", "to": "2026-04-01"}
    body = {"dataset": "debts", "fields": ["who"], "period": period, "mode": "rows"}
    r = await o.post("ben", f"/boards/{board}/query", body)
    assert r.status_code == 200, r.text


@attempt("read-the-result-of-an-agents-test", "adam", "results")
async def _tests(o: Org) -> None:
    run_id = await o.nightly()
    async with o.db() as db:
        case = m.AgentTestCase(
            tenant_id=o.tenant,
            agent_id=o.nora.id,
            title="t",
            input="i",
            input_by=o.people["mara"],
            expectation="e",
            expectation_by=o.people["mara"],
        )
        suite = m.AgentTestSuiteRun(
            tenant_id=o.tenant, agent_id=o.nora.id, payload_hash=b"x", state="done"
        )
        db.add_all([case, suite])
        await db.flush()
        db.add(
            m.AgentTestResult(
                tenant_id=o.tenant,
                suite_run_id=suite.id,
                case_id=case.id,
                agent_run_id=run_id,
                verdict="pass",
                reason=FOUND,
            )
        )
    await o.get("adam", f"/agents/{o.nora.id}/tests")
