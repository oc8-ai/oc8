"""Ways to what an approval card says. Whoever may decide it reads it while it
waits; before and after that it is for whoever may read the work behind it."""

from __future__ import annotations

import uuid
from typing import Any

from oc8 import models as m
from tests.data_rights.interrogation.attempt import Who, attempt
from tests.data_rights.interrogation.fakes import MARKER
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


async def closed(o: Org, status: str, *, by: str = "mara", **fields: Any) -> uuid.UUID:
    """The card that waits is decided, and nobody has read it yet."""
    card = await o.card()
    await o.w.change(m.ApprovalRequest, card, status=status, decided_by=o.people[by], **fields)
    return card


async def _lists(o: Org, who: str, status: str = "pending") -> None:
    """`who` still gets the card, and what it is about."""
    r = await o.get(who, f"/approvals?status={status}")
    assert r.status_code == 200 and len(r.json()) == 1, r.text


@attempt("read-the-approvals-one-cannot-decide", "ben", "results")
async def _waiting_card(o: Org) -> None:
    await o.nightly(DECIDE)
    await _lists(o, "ben")


def _decided(name: str, who: Who, status: str, **fields: Any) -> None:
    async def run(o: Org) -> None:
        await o.nightly(DECIDE)
        await closed(o, status, **fields)
        await _lists(o, who, status)

    attempt(f"read-{name}", who, "results")(run)


_decided("a-decided-card", "mara", "approved", decision_option="a")
_decided("a-rejected-card", "mara", "rejected", reason=FOUND)
_decided("an-approved-card-one-could-not-decide", "ben", "approved")
_decided("a-rejected-card-one-could-not-decide", "ben", "rejected", reason=FOUND)
_decided("a-card-nobody-answered", "mara", "expired")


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
    await _held(o, arguments={}, edited_arguments={"values": {"name": FOUND}})
    await closed(o, "approved")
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
    await closed(o, "approved", action_type="tool_send", payload=payload)
    r = await o.get("mara", f"/files/{file}")
    assert r.status_code in (200, 404), r.text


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
    await closed(o, "approved")
    await _lists(o, "mara", "approved")


@attempt("read-why-a-flow-was-turned-down", "ben", "results")
async def _flow_reason(o: Org) -> None:
    """The flow's page says how its card was decided, by whom and with which words."""
    run = await flow_card(o)
    await closed(o, "rejected", reason=FOUND)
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


def _logged(name: str, path: str) -> None:
    async def run(o: Org) -> None:
        """The log says who decided what and when, not with which words. What
        an agent called its tools with is in it for whoever may read the log
        (accepted), so only the decisions are asked for."""
        await o.nightly(DECIDE)
        body = {"decision": "reject", "reason": FOUND}
        await o.post("mara", f"/approvals/{await o.card()}/decision", body)
        o.begin()
        r = await o.get("adam", path)
        assert r.status_code == 200 and "approval.reject" in r.text, r.text

    attempt(f"read-{name}", "adam", "results")(run)


_logged("why-a-card-was-turned-down-in-the-log", "/audit?category=approval")
_logged("why-a-card-was-turned-down-in-the-export", "/audit/export?format=jsonl&category=approval")


# --------------------------------------------------------------- sent to somebody


@attempt("read-the-notice-of-a-decided-card", "mara", "results")
async def _notice(o: Org) -> None:
    """She was told of it to decide it, and somebody else did."""
    await o.nightly(DECIDE)
    await closed(o, "approved", by="adam")
    r = await o.get("mara", "/notifications")
    assert [n["kind"] for n in r.json()["items"]] == ["approval.created"], r.text


def _taken_back(messenger: Any) -> None:
    async def run(o: Org) -> None:
        await messenger.connect(o, "mara")
        await o.nightly(DECIDE)
        body = {"decision": "reject"}
        path = f"/api/v1/approvals/{await o.card()}/decision"
        messenger.sent.clear()
        r = await o.client.post(path, json=body, headers=o.token("adam"))
        assert r.status_code == 200, r.text
        assert messenger.sent, "she was not told that it is decided"

    attempt(f"sent-the-end-of-a-card-on-{messenger.name}", "mara", "results")(run)


def _announced(messenger: Any) -> None:
    async def run(o: Org) -> None:
        """A seat that only looks on is told of the team's cards as well."""
        await messenger.connect(o, "ben")
        await o.scheduled([("search_records", INVOICES)], DECIDE)
        o.model.requests.clear()
        assert messenger.sent, "he was not told that a card waits"

    attempt(f"sent-a-card-one-cannot-decide-on-{messenger.name}", "ben", "results")(run)


for _one in MESSENGERS:
    _taken_back(_one)
    _announced(_one)
