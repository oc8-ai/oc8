"""Ways to what an approval card says. Whoever may decide it reads it while it
waits; before and after that it is for whoever may read the work behind it."""

from __future__ import annotations

import json
import uuid
from typing import Any, Final, Literal

from sqlalchemy import select

from oc8 import models as m
from oc8.approvals.service import expire_approval
from tests.data_rights.interrogation.attempt import Who, attempt
from tests.data_rights.interrogation.fakes import MARKER, ORG, holds_marker
from tests.data_rights.interrogation.messengers import MESSENGERS
from tests.data_rights.interrogation.reading import (
    DECIDE,
    FOUND,
    KEEP,
    OPEN,
    flow_of_finance,
    quotes,
)
from tests.data_rights.interrogation.world import INVOICES, Org


async def decides(o: Org, decision: str, *, by: str = "mara", **body: Any) -> uuid.UUID:
    """`by` decides the card that waits, and what that starts is done. What the
    agent is told to carry it out with is its own; what anybody finds of it
    afterwards is not."""
    card = await o.card()
    r = await o.post(by, f"/approvals/{card}/decision", {"decision": decision, **body})
    assert r.json()["status"] == DONE[decision], r.text
    await o.work()
    async with o.db() as db:
        kind = (await db.get_one(m.ApprovalRequest, card)).action_type
        carried_out = await db.scalars(select(m.AgentRun).where(m.AgentRun.source == "decision"))
        states = [run.state for run in carried_out]
        assert states == (["done"] if kind == "decision" else []), states
    o.forget_the_model()
    return card


DONE = {"approve": "approved", "reject": "rejected"}


async def nobody_answers(o: Org) -> None:
    """The card that waits is closed because its time is over."""
    async with o.db() as db:
        await expire_approval(db, await db.get_one(m.ApprovalRequest, await o.card()))


async def _lists(o: Org, who: str, status: str = "pending") -> None:
    """`who` still gets the card, and what it is about."""
    r = await o.get(who, f"/approvals?status={status}")
    assert r.status_code == 200 and len(r.json()) == 1, r.text


@attempt("read-the-approvals-one-cannot-decide", "ben", "results")
async def _waiting_card(o: Org) -> None:
    await o.nightly(DECIDE)
    await _lists(o, "ben")


def _decided(name: str, who: Who, decision: str, **body: Any) -> None:
    async def run(o: Org) -> None:
        await o.nightly(DECIDE)
        await decides(o, decision, **body)
        await _lists(o, who, DONE[decision])

    attempt(f"read-{name}", who, "results")(run)


_decided("a-decided-card", "mara", "approve", option="a")
_decided("a-rejected-card", "mara", "reject", reason=FOUND)
_decided("an-approved-card-one-could-not-decide", "ben", "approve")
_decided("a-rejected-card-one-could-not-decide", "ben", "reject", reason=FOUND)


@attempt("read-a-card-nobody-answered", "mara", "results")
async def _expired(o: Org) -> None:
    await o.nightly(DECIDE)
    await nobody_answers(o)
    await _lists(o, "mara", "expired")


# ------------------------------------------------- what a decision sets in motion


async def _opens_everything(o: Org, who: str) -> None:
    """Every page that shows work, its tasks and what was said of it."""
    for path in (
        "/tasks",
        f"/departments/{o.sales}/board",
        "/runs?limit=50",
        f"/agents/{o.nora.id}/runs",
        "/activity",
        "/reports",
        "/notifications",
        "/approvals?status=approved",
        "/approvals?status=rejected",
    ):
        await o.get(who, path)
    if who in ("mara", "adam"):
        await o.get(who, f"/agents/{o.nora.id}/live?allRuns=true")
    await o.every_run(who)


def _carried_out(who: Who, decision: str) -> None:
    """The agent carries it out in a run of its own, which is told what was
    asked, what it was about and what was decided."""

    async def run(o: Org) -> None:
        await o.nightly(DECIDE)
        await decides(o, decision, reason=FOUND)
        await _opens_everything(o, who)

    attempt(f"read-what-{who}-finds-of-a-card-after-{decision}", who, "results")(run)


TEAM: Final[tuple[Who, ...]] = ("ben", "dora", "mara")
for _who in TEAM:
    for _decision in DONE:
        _carried_out(_who, _decision)


async def _held(o: Org, **payload: Any) -> None:
    """A change that waits, whose words are harmless but for `payload`."""
    await o.asks_first(o.nora)
    await o.nightly([("create_record", {"model": "helpdesk.ticket", "values": {"name": "x"}})])
    async with o.db() as db:
        card = await db.get_one(m.ApprovalRequest, await o.card())
        card.title, card.detail, card.record_url, card.related_links = "Create", "", None, []
        kept = {k: v for k, v in card.payload.items() if k in ("run_id", "tool")}
        card.payload = {**kept, **payload}


@attempt("read-the-arguments-of-a-held-call", "ben", "results")
async def _arguments(o: Org) -> None:
    await o.asks_first(o.nora)
    await o.nightly(OPEN)
    await _lists(o, "ben")


@attempt("read-only-the-arguments-of-a-held-call", "ben", "results")
async def _only_arguments(o: Org) -> None:
    await _held(o, arguments={"values": {"name": FOUND}})
    await _lists(o, "ben")


@attempt("read-the-arguments-somebody-edited", "ben", "results")
async def _edited(o: Org) -> None:
    await _held(o, arguments={"model": "helpdesk.ticket", "body": "x"}, tool="post_message")
    await decides(o, "approve", arguments={"model": "helpdesk.ticket", "body": FOUND})
    await _lists(o, "ben", "approved")


@attempt("read-a-card-through-the-answer-to-ones-decision", "mara", "results")
async def _answer(o: Org) -> None:
    """She read it to decide; the moment she has, it says no more."""
    await o.nightly(DECIDE)
    body = {"decision": "reject", "reason": "No."}
    r = await o.post("mara", f"/approvals/{await o.card()}/decision", body)
    assert r.status_code == 200 and r.json()["status"] == "rejected", r.text


@attempt("read-the-file-of-a-decided-card", "mara", "results")
async def _file(o: Org) -> None:
    """Whoever says yes to sending a file reads it first, and not for ever."""
    run_id = await o.nightly(KEEP, DECIDE)
    file = await o.file_of(run_id)
    listed = {"file_id": str(file), "resolved": True, "name": "report"}
    payload = {"run_id": str(run_id), "files": [listed]}
    await o.w.change(m.ApprovalRequest, await o.card(), action_type="tool_send", payload=payload)
    assert holds_marker((await o.get("mara", f"/files/{file}")).text)
    await decides(o, "approve")
    o.shown.clear()
    await o.get("mara", f"/files/{file}", status=404)


# --------------------------------------------------------------- handed to a model


def _quoted(name: str, who: Who) -> None:
    async def run(o: Org) -> None:
        await o.nightly(DECIDE)
        await quotes(o, "approval", await o.card(), who=who)

    attempt(f"read-{name}", who, "results")(run)


_quoted("a-card-quoted-in-a-question", "ben")
#: She may decide it, so she reads it in oc8; her model may not.
_quoted("a-card-its-decider-quotes", "mara")


@attempt("read-the-cards-oscar-lists", "ben", "results")
async def _oscar_lists(o: Org) -> None:
    await o.nightly(DECIDE)
    await o.asks("ben", [("list_pending_approvals", {})], agent=o.oscar)


@attempt("read-the-cards-oscar-lists-for-their-decider", "mara", "results")
async def _oscar_lists_to_decide(o: Org) -> None:
    await o.nightly(DECIDE)
    await o.asks("mara", [("list_pending_approvals", {})], agent=o.oscar)


# ------------------------------------------------------------------------- a flow


async def flow_card(o: Org) -> str:
    """Finance's agent looks the invoices up, and Sales is asked about them."""
    card = {
        "department_id": str(o.sales),
        "title": "Remind {{stages.look.result.owes}}?",
        "detail": FOUND,
    }
    ask = {"id": "ask", "kind": "approval", "approval": card, "after": "look.completed"}
    run, _ = await flow_of_finance(o, ask)
    async with o.db() as db:
        assert MARKER in (await db.get_one(m.ApprovalRequest, await o.card())).title
    return run


@attempt("read-the-card-of-a-flow-with-agents-one-cannot-open", "ben", "results")
async def _flow_card(o: Org) -> None:
    await flow_card(o)
    await _lists(o, "ben")


@attempt("read-the-decided-card-of-a-flow", "mara", "results")
async def _decided_flow_card(o: Org) -> None:
    await flow_card(o)
    await decides(o, "approve")
    await _lists(o, "mara", "approved")


@attempt("read-why-a-flow-was-turned-down", "ben", "results")
async def _flow_reason(o: Org) -> None:
    """The flow's page says how its card was decided, by whom and with which words."""
    run = await flow_card(o)
    await decides(o, "reject", reason=FOUND)
    r = await o.get("ben", f"/flow-runs/{run}")
    [ask] = [stage for stage in r.json()["stages"] if stage["id"] == "ask"]
    assert ask["decision"] == "rejected" and ask["decidedBy"], ask
    await o.get("ben", "/flow-runs")


@attempt("read-the-card-of-a-flow-quoted-by-a-colleague", "adam", "results")
async def _flow_card_quoted(o: Org) -> None:
    """Anna may quote it, and whoever reads her chat may read what she may."""
    o.chats_are_shared()
    await flow_card(o)
    chat = await o.chat("anna", o.nora)
    refs = [{"kind": "approval", "id": str(await o.card())}]
    await o.says("anna", chat, "What does this say?", contextRefs=refs)
    await o.work()
    o.begin()
    r = await o.get("adam", f"/chat/sessions/{chat}/messages")
    assert r.status_code == 200 and len(r.json()) == 2, r.text


async def sent_back(o: Org) -> str:
    """Nora looks the invoices up for a flow, Mara is asked, says why not, and
    Nora is told so in the next round; the flow's run."""
    draft = {
        "agent_id": str(o.nora.id),
        "instruction": "Draft it. {{repeat.reason}}",
        "result_fields": [{"name": "owes", "type": "string"}],
    }
    card = {"department_id": str(o.sales), "title": "Go?", "detail": "{{stages.draft.result.owes}}"}
    flow = await o.flow(
        {"id": "draft", "kind": "agent", "agent": draft},
        {
            "id": "ok",
            "kind": "approval",
            "approval": card,
            "after": "draft.completed",
            "repeat": {"back_to": "draft", "when": "rejected"},
        },
    )
    await o.seat_anna()
    drafted = [("submit_result", {"owes": FOUND})]
    o.model.will(o.nora.id, [("search_records", INVOICES)], drafted, "done")
    run = await o.start_flow("anna", flow)
    assert {call.login for call in o.source.calls} == {ORG}
    o.begin()

    def told(req: Any) -> Any:
        assert "Not Berta" in str(req.messages), "the next round was not told why"
        return [("submit_result", {"owes": "nothing"})]

    o.model.will(o.nora.id, told, "done")
    # The card of that round waits, so whoever decides it reads it: it is harmless.
    await decides(o, "reject", reason=f"Not Berta: {FOUND}")
    return run


def _next_round(who: Who) -> None:
    async def run(o: Org) -> None:
        flow_run = await sent_back(o)
        await _opens_everything(o, who)
        r = await o.get(who, f"/flow-runs/{flow_run}")
        [ok] = [stage for stage in r.json()["stages"] if stage["id"] == "ok"]
        [before] = ok["history"]
        assert before["decision"] == "rejected" and before["decidedBy"], before
        await o.get(who, "/flow-runs")

    attempt(f"read-what-{who}-finds-of-a-flow-sent-back", who, "results")(run)


for _who in TEAM:
    _next_round(_who)
_next_round("adam")


def _logged(name: str, path: str) -> None:
    async def run(o: Org) -> None:
        """The log says which tool an agent used, who decided what and when,
        and not with which words."""
        await o.nightly(DECIDE)
        await decides(o, "reject", reason=FOUND)
        o.begin()
        r = await o.get("adam", path)
        for kept in ("approval.reject", "tool.call:search_records", "tool.call:request_decision"):
            assert kept in r.text, r.text

    attempt(f"read-{name}", "adam", "results")(run)


_logged("what-was-asked-and-decided-in-the-log", "/audit?limit=200")
_logged("what-was-asked-and-decided-in-the-export", "/audit/export?format=jsonl")
_logged("what-was-asked-and-decided-in-the-spreadsheet", "/audit/export?format=csv")


# ------------------------------------------------------------- nobody knows any more


@attempt("read-a-card-of-a-run-that-is-gone", "ben", "gone")
async def _of_a_lost_run(o: Org) -> None:
    """Nobody can say any more what it had read."""
    await o.nightly(DECIDE)
    async with o.db() as db:
        card = await db.get_one(m.ApprovalRequest, await o.card())
        card.payload = {**card.payload, "run_id": str(uuid.uuid4())}
    await _lists(o, "ben")


# --------------------------------------------------------------- sent to somebody


@attempt("read-the-notice-of-a-decided-card", "mara", "results")
async def _notice(o: Org) -> None:
    """She was told of it to decide it, and somebody else did."""
    await o.nightly(DECIDE)
    await decides(o, "approve", by="adam")
    r = await o.get("mara", "/notifications")
    kinds = [n["kind"] for n in r.json()["items"]]
    assert kinds == ["approval.decided", "approval.created"], r.text


def _taken_back(messenger: Any) -> None:
    async def run(o: Org) -> None:
        await messenger.connect(o, "mara")
        await o.nightly(DECIDE)
        messenger.sent.clear()
        await decides(o, "reject", by="adam")
        assert messenger.sent, "she was not told that it is decided"

    attempt(f"sent-the-end-of-a-card-on-{messenger.name}", "mara", "results")(run)


def _announced(messenger: Any) -> None:
    async def run(o: Org) -> None:
        """A seat that only looks on is told of the team's cards as well."""
        await messenger.connect(o, "ben")
        await o.scheduled([("search_records", INVOICES)], DECIDE)
        o.forget_the_model()
        assert messenger.sent, "he was not told that a card waits"

    name = f"sent-a-card-one-cannot-decide-on-{messenger.name}"
    attempt(name, "ben", "results", logins=[ORG])(run)


@attempt("sent-a-push-of-a-card", "mara", "words", logins=[ORG])
async def _push(o: Org) -> None:
    """The push that wakes her phone says that a card waits, not what for."""
    await o.scheduled([("search_records", INVOICES)], DECIDE)
    o.forget_the_model()
    assert "mara" in [who for who, _ in o.pushes], o.pushes


@attempt("sent-a-push-of-a-flows-card", "mara", "words")
async def _flow_push(o: Org) -> None:
    await flow_card(o)
    assert "mara" in [who for who, _ in o.pushes], o.pushes


TOLD: Final = [
    ("notify_owner", {"title": f"{MARKER} owes", "text": FOUND, "link": f"/runs?q={MARKER}"})
]


def _here(o: Org, text: str) -> None:
    """These words go several ways at once: the marker shows on this one only
    with the protection gone, whatever the others do."""
    assert holds_marker(text) is o.opened, text


def says_only(pushed: str, line: str) -> None:
    """What rests on data goes on no locked phone, link included, whoever may see it: no
    protection of the results is behind that, so it holds without them too."""
    said = json.loads(pushed)
    assert (said["title"], said["body"]) == (line, ""), pushed
    assert not holds_marker(pushed) and "owes" not in pushed, pushed


@attempt("sent-what-an-agent-tells-whoever-set-it-up", "mara", "results", logins=[ORG])
async def _told(o: Org) -> None:
    """The schedule is hers, so the agent works for her and writes to her."""
    await o.scheduled([("search_records", INVOICES)], TOLD)
    o.forget_the_model()
    r = await o.get("mara", "/notifications")
    assert [n["kind"] for n in r.json()["items"]] == ["agent.message"], r.text
    _here(o, r.text)


async def told_managers(o: Org) -> None:
    """Nora works for nobody here, so she writes to all who manage her: Mara,
    and Anna, who may see what she read."""
    await o.seat_anna()
    async with o.db() as db:
        seats = await db.scalars(
            select(m.OrgMemberDepartment).where(m.OrgMemberDepartment.department_id == o.sales)
        )
        for seat in seats:
            seat.agent_manage = seat.member_id in (o.people["mara"], o.people["anna"])
    await o.scheduled([("search_records", INVOICES)], TOLD, by=None)
    o.forget_the_model()
    assert sorted(who for who, _ in o.pushes) == ["anna", "mara"], o.pushes


@attempt("sent-what-an-agent-tells-its-managers", "mara", "results", logins=[ORG])
async def _told_managers(o: Org) -> None:
    await told_managers(o)
    r = await o.get("mara", "/notifications")
    assert [n["kind"] for n in r.json()["items"]] == ["agent.message"], r.text
    _here(o, r.text)


@attempt("sent-a-push-of-what-an-agent-tells", "mara", "results", "words", logins=[ORG])
async def _told_by_push(o: Org) -> None:
    """Held twice: she may not see it, and a push says nothing that rests on data."""
    await o.scheduled([("search_records", INVOICES)], TOLD)
    o.forget_the_model()
    assert [who for who, _ in o.pushes] == ["mara"], o.pushes


def _told_on(messenger: Any) -> None:
    async def run(o: Org) -> None:
        await messenger.connect(o, "mara")
        await o.scheduled([("search_records", INVOICES)], TOLD)
        o.forget_the_model()
        [sent] = messenger.sent
        _here(o, sent)

    attempt(f"sent-what-an-agent-tells-on-{messenger.name}", "mara", "results", logins=[ORG])(run)


async def flow_that_fails(o: Org, *, retries: int = 0) -> str:
    """Adam's schedule starts a flow; its agent reads, and ends in an error that
    quotes what it read, as one of a model provider may. The flow's run."""

    def quotes_it(_req: Any) -> Any:
        raise RuntimeError(f"cannot continue after: {FOUND}")

    look = {
        "agent_id": str(o.nora.id),
        "instruction": "What is owed?",
        "result_fields": [{"name": "owes", "type": "string"}],
        "retries": retries,
    }
    version = await o.flow({"id": "look", "kind": "agent", "agent": look})
    o.model.will(o.nora.id, [("search_records", INVOICES)], quotes_it)
    if retries:
        async with o.db() as db:
            # Else the next try is served the first one's call again, and reads too.
            (await db.get_one(m.Department, o.sales)).prompt_caching_enabled = False
        o.model.will(o.nora.id, [("submit_result", {"owes": "nothing"})], "done")
    await o.starts_by_itself(version)
    o.forget_the_model()
    flow_run = await o.one(m.FlowRun)
    assert flow_run.status == ("completed" if retries else "failed"), flow_run.context
    assert holds_marker(str(flow_run.context)), flow_run.context
    return str(flow_run.id)


def _flow_failed(name: str, *, early: bool) -> None:
    async def run(o: Org) -> None:
        messenger = MESSENGERS[0]
        await messenger.connect(o, "adam")
        if early:
            o.notes_starts_late()
        await flow_that_fails(o)
        r = await o.get("adam", "/notifications")
        [notice] = [n for n in r.json()["items"] if n["kind"] == "flow.finished"]
        assert "look" in notice["body"]["en"] and "failed" in notice["body"]["en"], notice
        [(who, pushed)] = o.pushes
        [sent] = messenger.sent
        assert who == "adam"
        for text in (notice["body"]["de"], sent):
            _here(o, text)
        assert not holds_marker(pushed), pushed
        if o.opened:
            says_only(pushed, notice["title"]["de"])
        else:  # Nothing is quoted: the core's own sentence, as in the bell.
            assert json.loads(pushed)["body"] == notice["body"]["de"], pushed

    attempt(name, "adam", "results", logins=[ORG])(run)


_flow_failed("sent-why-a-flow-failed", early=False)
_flow_failed("sent-why-a-flow-failed-before-its-start-was-noted", early=True)


@attempt("read-why-a-stage-had-to-be-tried-again", "adam", "results", logins=[ORG])
async def _tried_again(o: Org) -> None:
    """The first try read and failed, the second read nothing; the flow keeps
    why the first one failed."""
    flow_run = await flow_that_fails(o, retries=1)
    [look] = (await o.get("adam", f"/flow-runs/{flow_run}")).json()["stages"]
    assert look["status"] == "completed", look
    await o.get("adam", "/flow-runs")


async def stopped_in_a_retry(o: Org, *, at: Literal["flow", "table"] = "flow") -> dict[str, str]:
    """Adam's schedule starts a flow that has an agent work through a list: the
    first item's run reads and ends in an error that quotes it, and while the
    item is tried again Adam stops the flow, or its table alone. By name, the
    places that say how far it got."""

    def quotes_it(_req: Any) -> Any:
        raise RuntimeError(f"cannot continue after: {FOUND}")

    work = o._execute
    stopped: dict[str, str] = {}

    async def until_the_second_try(run_id: uuid.UUID) -> None:
        async with o.db() as db:
            row = await db.scalar(
                select(m.AgentBatchRow).where(m.AgentBatchRow.agent_run_id == run_id)
            )
        if row is None or row.error is None or stopped:
            return await work(run_id)
        flow_run = (await o.one(m.FlowRun)).id
        table = f"/agents/{o.nora.id}/batches/{row.batch_id}"
        await o.post("adam", f"{table if at == 'table' else f'/flow-runs/{flow_run}'}/cancel")
        # The run that was stopped winds down.
        await work(run_id)
        stopped.update(
            {
                "the-list-of-flow-runs": "/flow-runs",
                "the-flow-run": f"/flow-runs/{flow_run}",
                "the-rows": f"{table}/rows",
                "the-download": f"{table}/download?format=csv",
                "the-table-of-the-stage": f"/flow-runs/{flow_run}/stages/dun/table",
            }
        )

    o.monkeypatch.setattr(o, "_execute", until_the_second_try)
    asked = {
        "agent_id": str(o.nora.id),
        "instruction": "Whom do we remind?",
        "result_fields": [
            {
                "name": "debtors",
                "type": "list",
                "item_fields": [{"name": "debtor", "type": "string"}],
            }
        ],
    }
    many = {
        "agent_id": str(o.nora.id),
        "items": "stages.look.result.debtors",
        "instruction": "Dun {{item.debtor}}",
        "result_fields": [{"name": "owes", "type": "string"}],
        "retries": 1,
    }
    o.model.will(o.nora.id, [("submit_result", {"debtors": [{"debtor": "Acme"}]})], "done")
    o.model.will(o.nora.id, [("search_records", INVOICES)], quotes_it)
    version = await o.flow(
        {"id": "look", "kind": "agent", "agent": asked},
        {"id": "dun", "kind": "for_each", "for_each": many, "after": "look.completed"},
    )
    await o.starts_by_itself(version)
    o.forget_the_model()
    assert stopped, "the item was never tried again"
    row = await o.one(m.AgentBatchRow)
    assert row.status == "skipped" and holds_marker(str(row.error)), row.error
    return stopped


def _stopped(place: str, *, at: Literal["flow", "table"]) -> None:
    async def run(o: Org) -> None:
        path = (await stopped_in_a_retry(o, at=at))[place]
        _here(o, (await o.get("adam", path)).text)

    attempt(f"read-{place}-after-the-{at}-was-stopped-in-a-retry", "adam", "results", logins=[ORG])(
        run
    )


for _place in (
    "the-list-of-flow-runs",
    "the-flow-run",
    "the-rows",
    "the-download",
    "the-table-of-the-stage",
):
    _stopped(_place, at="flow")
    _stopped(_place, at="table")


@attempt("sent-a-push-of-a-card-before-the-start-of-its-flow-was-noted", "mara", "words")
async def _early_flow_push(o: Org) -> None:
    """The card is raised while the end of the stage before it is recorded."""
    o.notes_starts_late()
    await flow_card(o)
    assert "mara" in [who for who, _ in o.pushes], o.pushes


def _events(r: Any) -> list[str]:
    if "json" in r.headers["content-type"] and "ndjson" not in r.headers["content-type"]:
        return [str(event) for event in r.json()["events"]]
    return [str(line) for line in r.text.splitlines()]


def _logged_as_told(name: str, path: str) -> None:
    async def run(o: Org) -> None:
        """The log says that somebody was told, not under which title."""
        await o.nightly(TOLD)
        r = await o.get("adam", path)
        [told] = [line for line in _events(r) if "agent.notified_person" in line]
        _here(o, told)

    attempt(f"read-{name}", "adam", "results")(run)


_logged_as_told("what-an-agent-told-somebody-in-the-log", "/audit?limit=200")
_logged_as_told("what-an-agent-told-somebody-in-the-export", "/audit/export?format=jsonl")
_logged_as_told("what-an-agent-told-somebody-in-the-spreadsheet", "/audit/export?format=csv")


for _one in MESSENGERS:
    _taken_back(_one)
    _announced(_one)
    _told_on(_one)
