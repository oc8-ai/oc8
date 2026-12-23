"""What a run leaves outside its page: rows on a dashboard, what a handoff
carries, the values behind a rule suggestion."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool
from oc8.authz.pdp import Decision, Effect
from oc8.collab.flow_engine import FLOW_ACTOR
from oc8.data_rights.touched import FLOW_AREAS_KEY, note_areas
from oc8.modelrouter import ToolCall
from tests.connections.helpers import api, headers
from tests.data_rights.rights import in_days
from tests.data_rights.test_touched import SECRET, Office, _embedder, office

__all__ = ["_embedder", "office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

SPEC: dict[str, Any] = {
    "datasets": [
        {
            "key": "sales",
            "label": "Sales",
            "grain": "day",
            "fields": [{"key": "amount", "label": "Amount", "type": "money", "currency": "EUR"}],
        }
    ],
    "blocks": [{"type": "kpi", "dataset": "sales", "field": "amount"}],
}


async def _send(office: Office, method: str, path: str, who: str, role: str, body: Any) -> Any:
    async with api() as c:
        return await c.request(
            method,
            f"/api/v1{path}",
            json=body,
            headers=headers(office.world.tenant, f"{who}@acme.test", role),
        )


# ------------------------------------------------------------------- dashboards


class Board:
    def __init__(self, office: Office) -> None:
        self.office = office

    async def open(self) -> Board:
        w = self.office.world
        async with w.app_session(w.tenant) as db:
            row = m.DataBoard(
                tenant_id=w.tenant,
                department_id=self.office.team,
                agent_id=self.office.agent.id,
                title="Open invoices",
                spec=SPEC,
            )
            db.add(row)
            await db.flush()
            self.id = row.id
        return self

    async def write(
        self, *entries: str, day: str, amounts: list[int], note: str = "", **forged: Any
    ) -> None:
        run_id = await self.office.left(*entries, by=self.office.anna)
        said = await self.office.tool(
            run_id,
            "board_write",
            board=str(self.id),
            dataset="sales",
            as_of=day,
            rows=[{"amount": amount} for amount in amounts],
            note=note,
            **forged,
        )
        assert said.startswith("Recorded"), said

    async def query(self, who: str, **fields: Any) -> dict[str, Any]:
        body = {
            "dataset": "sales",
            "fields": ["amount"],
            "period": {"from": "2026-03-01", "to": "2026-04-01"},
            **fields,
        }
        r = await _send(self.office, "POST", f"/boards/{self.id}/query", who, "org_admin", body)
        assert r.status_code == 200, r.text
        return dict(r.json())

    async def total(self, who: str, **fields: Any) -> float | None:
        value = (await self.query(who, **fields))["totals"][0]["values"]["amount"]
        return None if value is None else float(value)

    async def summary(self, who: str) -> dict[str, Any]:
        r = await self.office.get(f"/boards/{self.id}", f"{who}@acme.test")
        [listed] = (await self.office.get("/boards", f"{who}@acme.test")).json()
        assert listed["recordCount"] == r.json()["recordCount"]
        return dict(r.json())


@pytest.mark.parametrize("entry", ["area", "member"])
async def test_rows_reach_only_whoever_may_see_what_they_are_from(
    office: Office, entry: str
) -> None:
    """D4: they are all administrators."""
    board = await Board(office).open()
    await board.write(day="2026-03-02", amounts=[7], note="as usual")
    before = (
        await board.summary("ben"),
        await board.query("ben"),
        await board.query("ben", mode="rows"),
    )
    held = office.accounting if entry == "area" else office.own(office.anna)
    # A run cannot say itself that it read nothing.
    await board.write(held, day="2026-03-05", amounts=[100, 20], note=SECRET, data_rights=None)
    for who, sees in {"anna": True, "cleo": entry == "area", "ben": False}.items():
        assert await board.total(who) == (127 if sees else 7), who
        result = await board.query(who, mode="rows", page={"offset": 0, "limit": 50})
        assert result["totalRows"] == (3 if sees else 1), who
        assert (SECRET in json.dumps(result)) is sees, who
        assert (await board.summary(who))["recordCount"] == (3 if sees else 1), who
    # To Ben nothing has happened at all.
    after = (
        await board.summary("ben"),
        await board.query("ben"),
        await board.query("ben", mode="rows"),
    )
    assert after == before


async def test_a_hidden_report_does_not_blank_the_one_before(office: Office) -> None:
    board = await Board(office).open()
    await board.write(day="2026-03-02", amounts=[7])
    await board.write(office.accounting, day="2026-03-02", amounts=[9000])
    assert await board.total("anna") == 9000
    assert await board.total("ben") == 7
    for reported in ("first", "latest"):
        compared = await board.query(
            "ben",
            reported=reported,
            period={"from": "2026-04-01", "to": "2026-05-01"},
            compare="previous_period",
        )
        assert "9000" not in json.dumps(compared)


async def test_a_board_is_deleted_by_what_its_reader_sees(office: Office) -> None:
    board = await Board(office).open()
    await board.write(day="2026-03-02", amounts=[7])
    await board.write(office.accounting, day="2026-03-05", amounts=[100, 20])
    for records, status in ((3, 409), (1, 204)):
        path = f"/boards/{board.id}?records={records}"
        r = await _send(office, "DELETE", path, "ben", "org_admin", None)
        assert r.status_code == status, r.text
    async with office.world.app_session(office.world.tenant) as db:
        logged = await db.scalar(
            select(m.AuditEvent.resource).where(m.AuditEvent.action == "board.deleted")
        )
    assert logged is not None and logged["record_count"] == 1


@pytest.mark.parametrize("days", [3, -1], ids=["in-review", "over"])
async def test_in_review_only_a_personal_login_hides_rows(office: Office, days: int) -> None:
    await office.world.change(m.Agent, office.agent.id, data_rights_review_until=in_days(days))
    board = await Board(office).open()
    await board.write(office.accounting, day="2026-03-02", amounts=[7])
    await board.write(office.own(office.anna), day="2026-03-05", amounts=[100])
    assert await board.total("ben") == (7 if days > 0 else None)


async def test_rows_hold_what_their_run_read_just_before(office: Office) -> None:
    """The engine's leg has not committed it yet, and the rows are written on a
    connection of their own."""
    board = await Board(office).open()
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, office.run_id)
        await note_areas(
            db,
            run,
            tool_key=office.system,
            areas=frozenset({"accounting"}),
            own_account=False,
        )
        outcome = await execute_control_tool(
            db,
            tenant_id=office.world.tenant,
            agent=await db.get_one(m.Agent, office.agent.id),
            task=await db.get_one(m.Task, run.task_id),
            tc=ToolCall(
                id="c",
                name="board_write",
                arguments={
                    "board": str(board.id),
                    "dataset": "sales",
                    "as_of": "2026-03-02",
                    "values": {"amount": 9000},
                },
            ),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run.id,
        )
        assert outcome is not None and outcome.output.startswith("Recorded")
    assert (await board.total("anna"), await board.total("ben")) == (9000, None)


# --------------------------------------------------------------------- handoffs


async def _handoff(office: Office, *, status: str, **source: Any) -> uuid.UUID:
    w = office.world
    async with w.app_session(w.tenant) as db:
        kind = m.HandoffType(
            tenant_id=w.tenant, name=f"dunning-{uuid.uuid4()}", payload_schema={"type": "object"}
        )
        db.add(kind)
        await db.flush()
        row = m.Handoff(
            tenant_id=w.tenant,
            handoff_type_id=kind.id,
            source_department_id=office.team,
            target_department_id=office.finance,
            payload={"why": SECRET},
            status=status,
            created_by=source.pop("created_by", office.agent.id),
            **source,
        )
        db.add(row)
        await db.flush()
        return row.id


async def _shown(office: Office, handoff_id: uuid.UUID, who: str, role: str) -> dict[str, Any]:
    r = await _send(office, "GET", "/handoffs", who, role, None)
    assert r.status_code == 200, r.text
    [found] = [h for h in r.json() if h["id"] == str(handoff_id)]
    assert (SECRET in json.dumps(found)) is not found["contentHidden"]
    return dict(found)


@pytest.mark.parametrize("entry", ["area", "member"])
async def test_a_handoff_shows_what_it_carries_like_its_run(office: Office, entry: str) -> None:
    held = office.accounting if entry == "area" else office.own(office.anna)
    run_id = await office.left(held, by=office.anna)
    async with office.world.app_session(office.world.tenant) as db:
        task_id = (await db.get_one(m.AgentRun, run_id)).task_id
    for status in ("pending", "accepted", "in_progress", "completed", "rejected", "expired"):
        handoff_id = await _handoff(office, status=status, source_task_id=task_id)
        for who, sees in {"anna": True, "cleo": entry == "area", "ben": False}.items():
            # Whoever only looks on, and whoever decides it (R72): nobody can
            # decide blind, but what is somebody's own is not theirs to see.
            looks_on = await _shown(office, handoff_id, who, "auditor")
            assert looks_on["contentHidden"] is not sees, (who, status)
            assert (looks_on["status"], bool(looks_on["createdAt"])) == (status, True)
            decides = await _shown(office, handoff_id, who, "org_admin")
            asked = status == "pending" and entry == "area"
            assert decides["contentHidden"] is not (sees or asked), (who, status)
            assert decides["type"] and decides["sourceDept"] and decides["targetDept"]


async def test_a_decided_handoff_answers_like_the_list(office: Office) -> None:
    run_id = await office.left(office.accounting)
    async with office.world.app_session(office.world.tenant) as db:
        task_id = (await db.get_one(m.AgentRun, run_id)).task_id
    handoff_id = await _handoff(office, status="pending", source_task_id=task_id)
    r = await _send(office, "POST", f"/handoffs/{handoff_id}/reject", "ben", "org_admin", None)
    assert r.status_code == 200, r.text
    assert SECRET not in r.text and r.json()["contentHidden"] is True


@pytest.mark.parametrize("behind", ["task", "flow start", "flow stage"])
@pytest.mark.parametrize("entry", ["area", "member"])
async def test_the_answer_to_accepting_shows_what_was_accepted(
    office: Office, entry: str, behind: str
) -> None:
    """Only that answer: the list does not show it any more."""
    held = office.accounting if entry == "area" else office.own(office.anna)
    run_id = await office.left(held, by=office.anna)
    w = office.world
    async with w.app_session(w.tenant) as db:
        source: dict[str, Any] = {"source_task_id": (await db.get_one(m.AgentRun, run_id)).task_id}
        if behind != "task":
            begun = {FLOW_AREAS_KEY: {"data_areas": [held], "agents": []}}
            stage = {"stages": {"one": {"run_id": str(run_id), "status": "done"}}}
            flow_run = m.FlowRun(
                tenant_id=w.tenant,
                flow_version_id=uuid.uuid4(),
                status="running",
                context=begun if behind == "flow start" else stage,
            )
            db.add(flow_run)
            await db.flush()
            source = {"flow_run_id": flow_run.id, "created_by": FLOW_ACTOR}
    handoff_id = await _handoff(office, status="pending", **source)
    waiting = await _shown(office, handoff_id, "ben", "org_admin")
    assert waiting["contentHidden"] is (entry == "member")
    r = await _send(office, "POST", f"/handoffs/{handoff_id}/accept", "ben", "org_admin", {})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "accepted"
    assert r.json()["contentHidden"] is (entry == "member")
    assert (SECRET in r.text) is (entry == "area")
    assert (await _shown(office, handoff_id, "ben", "org_admin"))["contentHidden"] is True
    assert (await _shown(office, handoff_id, "anna", "org_admin"))["contentHidden"] is False


async def test_a_handoff_of_a_flow_shows_what_the_flow_shows(office: Office) -> None:
    w = office.world
    async with w.app_session(w.tenant) as db:
        flow_run = m.FlowRun(
            tenant_id=w.tenant,
            flow_version_id=uuid.uuid4(),
            status="running",
            context={FLOW_AREAS_KEY: {"data_areas": [office.accounting], "agents": []}},
        )
        db.add(flow_run)
        await db.flush()
        flow_run_id = flow_run.id
    handoff_id = await _handoff(
        office, status="completed", flow_run_id=flow_run_id, created_by=FLOW_ACTOR
    )
    for who, sees in {"anna": True, "cleo": True, "ben": False}.items():
        assert (await _shown(office, handoff_id, who, "auditor"))["contentHidden"] is not sees


async def test_whoever_works_on_a_flows_handoff_holds_what_the_flow_holds(office: Office) -> None:
    """Its task quotes the payload, and no task is behind it to say so."""
    w = office.world
    async with w.app_session(w.tenant) as db:
        flow_run = m.FlowRun(
            tenant_id=w.tenant,
            flow_version_id=uuid.uuid4(),
            status="running",
            context={FLOW_AREAS_KEY: {"data_areas": [office.accounting], "agents": []}},
        )
        db.add(flow_run)
        dept = await db.get_one(m.Department, office.finance)
        dept.team_lead_agent_id = office.agent.id
        await db.flush()
        flow_run_id = flow_run.id
    handoff_id = await _handoff(
        office, status="pending", flow_run_id=flow_run_id, created_by=FLOW_ACTOR
    )
    r = await _send(office, "POST", f"/handoffs/{handoff_id}/accept", "anna", "org_admin", {})
    assert r.status_code == 200, r.text
    async with w.app_session(w.tenant) as db:
        run_id = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.source == "handoff"))
    assert run_id is not None
    assert await office.areas(run_id) == [office.accounting]
    assert (await office.get(f"/runs/{run_id}", "ben@acme.test")).json()["contentHidden"] is True


async def test_a_handoff_without_a_source_shows_as_before(office: Office) -> None:
    run_id = await office.left()
    async with office.world.app_session(office.world.tenant) as db:
        task_id = (await db.get_one(m.AgentRun, run_id)).task_id
    for source in ({}, {"source_task_id": task_id}):
        handoff_id = await _handoff(office, status="completed", **source)
        assert (await _shown(office, handoff_id, "ben", "auditor"))["contentHidden"] is False


# -------------------------------------------------------------- rule suggestions (R70)


class Suggested:
    """One suggestion for `mail_draft`, from the decided cards of `runs`."""

    KEY: dict[str, str] = {"connection": "email", "tool": "mail_draft", "tier": "write"}

    def __init__(self, office: Office) -> None:
        self.office = office
        self.cards: list[uuid.UUID] = []

    async def card(self, run_id: uuid.UUID | None, *, names_its_run: bool = True) -> uuid.UUID:
        w = self.office.world
        async with w.app_session(w.tenant) as db:
            run = await db.get(m.AgentRun, run_id) if run_id is not None else None
            named = {"run_id": str(run_id or uuid.uuid4())} if names_its_run else {}
            card = m.ApprovalRequest(
                tenant_id=w.tenant,
                department_id=self.office.team,
                agent_id=self.office.agent.id,
                task_id=run.task_id if run is not None else uuid.uuid4(),
                action_type="tool_send",
                title="Draft",
                payload={
                    **named,
                    "tool": "mail_draft",
                    "arguments": {},
                    "risk_tier": "write",
                    "connection_id": str(uuid.uuid4()),
                    "guardrail": {
                        "source": "basic",
                        "state": "approval",
                        "connection": "email",
                        "tool": "mail_draft",
                    },
                },
                status="approved",
            )
            db.add(card)
            await db.flush()
            self.cards.append(card.id)
            return card.id

    async def signal(self, card_id: uuid.UUID, **fields: Any) -> None:
        w = self.office.world
        async with w.app_session(w.tenant) as db:
            db.add(
                m.RuleSignal(
                    tenant_id=w.tenant,
                    agent_id=self.office.agent.id,
                    approval_id=card_id,
                    decided_by=self.office.anna,
                    marker="now",
                    **self.KEY,
                    **{
                        "decision": "approved",
                        "hold": "plain",
                        "decided_at": in_days(-1),
                        **fields,
                    },
                )
            )

    async def make(
        self, pattern: str = "up_to", *, ids: bool = True, approved: int = 5, rejected: int = 1
    ) -> Suggested:
        w = self.office.world
        proposal: dict[str, Any] = {"change": "new_rule", "field": None, "target": None}
        evidence: dict[str, Any] = {
            "approved": approved,
            "rejected": rejected,
            "approvers": {},
        }
        if pattern == "up_to":
            proposal["field"] = {"source": "capa", "key": "value_eur"}
            evidence |= {"highest_approved": "500", "lowest_rejected": "9001"}
        if pattern == "domains":
            proposal |= {"domains": ["partner.de"], "accepted": [], "irreversible_send": False}
            evidence |= {"domains": {"partner.de": approved}}
        if ids:
            evidence["approvals"] = [str(card) for card in self.cards]
        async with w.app_session(w.tenant) as db:
            row = m.RuleSuggestion(
                tenant_id=w.tenant,
                agent_id=self.office.agent.id,
                pattern=pattern,
                bound=500 if pattern == "up_to" else None,
                proposal=proposal,
                evidence=evidence,
                marker="now",
                **self.KEY,
            )
            db.add(row)
            await db.flush()
            self.id = row.id
        for member in (self.office.anna, self.office.ben, self.office.cleo):
            await w.change(m.OrgMember, member, last_token_role="org_admin")
        return self

    async def shown(self, who: str) -> dict[str, bool]:
        """Which of the four ways out tell `who` of it."""
        from oc8.channels.dispatch import _Hints
        from oc8.copilot.guardrail_rules import copilot_suggestion_lines

        w, member = self.office.world, getattr(self.office, who)
        listed = await self.office.get(
            f"/agents/{self.office.agent.id}/rule-suggestions", f"{who}@acme.test"
        )
        cards = await self.office.get("/approvals?status=approved", f"{who}@acme.test")
        assert (listed.status_code, cards.status_code) == (200, 200), cards.text
        [card] = [c for c in cards.json() if c["id"] == str(self.cards[0])]
        # Which decisions it is from is nobody's business but the server's.
        assert "approvals" not in listed.text and str(self.cards[0]) not in listed.text
        async with w.app_session(w.tenant) as db:
            agent = await db.get_one(m.Agent, self.office.agent.id)
            lines = await copilot_suggestion_lines(
                db, agent, member_id=member, token_role="org_admin"
            )
            hints = _Hints(await db.get_one(m.ApprovalRequest, self.cards[0]))
            hint = await hints.for_member(member)
            await hints.close()
        return {
            "list": listed.json() != [],
            "card": card["ruleSuggestion"] is not None,
            "copilot": lines != [],
            "messenger": hint is not None,
        }


@pytest.fixture
def _hint_sessions(shipped_capas: None, monkeypatch: pytest.MonkeyPatch, office: Office) -> None:
    monkeypatch.setattr("oc8.channels.dispatch.tenant_session", office.world.app_session)


EVERYWHERE = dict.fromkeys(("list", "card", "copilot", "messenger"), True)
NOWHERE = dict.fromkeys(EVERYWHERE, False)
#: What a decision has to do with a suggestion of `Suggested`'s.
VALUES: dict[str, dict[str, Any]] = {
    "up_to": {"value": 500, "value_field": {"source": "capa", "key": "value_eur"}},
    "domains": {"recipient_domains": {"domains": ["partner.de"]}},
}


@pytest.mark.usefixtures("_hint_sessions")
@pytest.mark.parametrize("entry", ["area", "member"])
@pytest.mark.parametrize("pattern", ["up_to", "domains"])
async def test_a_suggestion_from_a_hidden_run_is_nowhere(
    office: Office, entry: str, pattern: str
) -> None:
    """Its bound (500 is a record's exact value) and domains are what the runs
    read. The hidden run's signal is gone after 90 days, the other's is not."""
    held = office.accounting if entry == "area" else office.own(office.anna)
    suggested = Suggested(office)
    await suggested.card(await office.left(held, by=office.anna))
    await suggested.signal(
        await suggested.card(await office.left()),
        value=300,
        recipient_domains={"domains": ["partner.de"]},
    )
    await suggested.make(pattern)
    for who, sees in {"anna": True, "cleo": entry == "area", "ben": False}.items():
        assert await suggested.shown(who) == (EVERYWHERE if sees else NOWHERE), who


@pytest.mark.usefixtures("_hint_sessions")
async def test_a_suggestion_to_always_allow_stays(office: Office) -> None:
    suggested = Suggested(office)
    await suggested.card(await office.left(office.accounting))
    await suggested.make("always")
    assert await suggested.shown("ben") == EVERYWHERE


@pytest.mark.usefixtures("_hint_sessions")
async def test_a_suggestion_whose_run_is_gone_is_nobodys(office: Office) -> None:
    suggested = Suggested(office)
    await suggested.card(await office.left())
    await suggested.card(None)
    await suggested.make()
    assert await suggested.shown("anna") == NOWHERE


@pytest.mark.usefixtures("_hint_sessions")
@pytest.mark.parametrize("pattern", ["up_to", "domains"])
@pytest.mark.parametrize("names_its_run", [True, False])
async def test_an_older_suggestion_goes_by_the_signals_there_are(
    office: Office, pattern: str, names_its_run: bool
) -> None:
    suggested = Suggested(office)
    card = await suggested.card(await office.left(office.accounting), names_its_run=names_its_run)
    await suggested.signal(card, **VALUES[pattern])
    await suggested.make(pattern, ids=False, approved=1, rejected=0)
    assert await suggested.shown("cleo") == EVERYWHERE
    assert await suggested.shown("ben") == NOWHERE


@pytest.mark.usefixtures("_hint_sessions")
@pytest.mark.parametrize("missing", ["approved", "rejected"])
@pytest.mark.parametrize("pattern", ["up_to", "domains"])
async def test_an_older_suggestion_with_a_decision_missing_is_nobodys(
    office: Office, pattern: str, missing: str
) -> None:
    """Whose run that was cannot be told. What else was decided on the same
    action does not stand in for it."""
    suggested = Suggested(office)
    await suggested.signal(await suggested.card(await office.left()), **VALUES[pattern])
    same = VALUES[pattern]
    others: list[dict[str, Any]] = [
        {"value": 7, "value_field": {"source": "capa", "key": "quantity"}},
        {"recipient_domains": {"domains": ["elsewhere.de"]}},
        # Held by a rule the suggestion does not change; too old; decided since.
        {**same, "hold": "condition", "rule_id": "another"},
        {**same, "decided_at": in_days(-95)},
        {**same, "decided_at": in_days(1)},
        # No evidence for a bound.
        {**VALUES["up_to"], "value": 0},
    ]
    for other in others:
        await suggested.signal(await suggested.card(await office.left()), **other)
    counts = {"approved": 1, "rejected": 0}
    await suggested.make(pattern, ids=False, **{**counts, missing: counts[missing] + 1})
    assert await suggested.shown("anna") == NOWHERE


@pytest.mark.usefixtures("_hint_sessions")
async def test_an_older_suggestion_goes_by_a_domain_it_leaves_out_too(office: Office) -> None:
    """A rejection takes an accepted domain out, which is not counted."""
    suggested = Suggested(office)
    await suggested.signal(await suggested.card(await office.left()), **VALUES["domains"])
    await suggested.signal(
        await suggested.card(await office.left(office.accounting)),
        decision="rejected",
        recipient_domains={"domains": ["old.de"]},
    )
    await suggested.make("domains", ids=False, approved=1, rejected=0)
    assert await suggested.shown("cleo") == EVERYWHERE
    assert await suggested.shown("ben") == NOWHERE


@pytest.mark.parametrize("pattern", ["up_to", "domains"])
async def test_the_audit_names_nothing_the_runs_of_a_suggestion_read(
    office: Office, pattern: str
) -> None:
    """R71: an administrator without the area read the bound there."""
    from oc8.guardrails.learned_rule import decline_suggestion
    from oc8.learning.rule_suggestions import supersede

    suggested = Suggested(office)
    await suggested.card(await office.left())
    w = office.world
    for deed in ("supersede", "decline"):
        await suggested.make(pattern)
        async with w.app_session(w.tenant) as db:
            row = await db.get_one(m.RuleSuggestion, suggested.id)
            if deed == "supersede":
                await supersede(db, row, reason="evidence", now=in_days(0))
            else:
                await decline_suggestion(
                    db,
                    suggestion_id=row.id,
                    agent=await db.get_one(m.Agent, office.agent.id),
                    member_id=office.cleo,
                    token_role="org_admin",
                )
    r = await office.get("/audit?limit=100", "ben@acme.test")
    assert r.status_code == 200, r.text
    for action in ("suggestion_superseded", "suggestion_declined"):
        assert f"agent.guardrails.{action}" in r.text
    async with w.app_session(w.tenant) as db:
        written = await db.scalars(
            select(m.AuditEvent.resource).where(
                m.AuditEvent.action.like("agent.guardrails.suggestion_%")
            )
        )
        for resource in written:
            assert resource["pattern"] == pattern and resource["suggestion_id"]
            assert not {"bound", "domains"} & resource.keys()
            assert "partner.de" not in str(resource)


@pytest.mark.parametrize("pattern", ["up_to", "domains"])
async def test_a_hidden_suggestion_is_decided_like_one_that_is_not_there(
    office: Office, pattern: str
) -> None:
    suggested = Suggested(office)
    await suggested.card(await office.left(office.accounting))
    await suggested.make(pattern)
    for deed in ("accept", "decline"):
        # Also with what a real one of the kind would refuse first.
        for body in ({}, {"bound": 5}, {"domains": ["x.de"]}):
            answers = [
                await _send(
                    office,
                    "POST",
                    f"/agents/{office.agent.id}/rule-suggestions/{row}/{deed}",
                    "ben",
                    "org_admin",
                    body,
                )
                for row in (suggested.id, uuid.uuid4())
            ]
            assert answers[0].status_code == answers[1].status_code == 409, answers[0].text
            assert answers[0].json() == answers[1].json()
    async with office.world.app_session(office.world.tenant) as db:
        assert (await db.get_one(m.RuleSuggestion, suggested.id)).state == "open"
    path = f"/agents/{office.agent.id}/rule-suggestions/{suggested.id}/decline"
    r = await _send(office, "POST", path, "cleo", "org_admin", None)
    assert r.status_code == 200, r.text


async def test_the_bell_rings_only_for_whoever_may_see_the_suggestion(office: Office) -> None:
    from oc8.learning.notify import announce_rule_suggestion

    suggested = Suggested(office)
    await suggested.card(await office.left(office.accounting))
    await suggested.make()
    w = office.world
    async with w.app_session(w.tenant) as db:
        await announce_rule_suggestion(
            db,
            agent=await db.get_one(m.Agent, office.agent.id),
            suggestion=await db.get_one(m.RuleSuggestion, suggested.id),
        )
    async with w.app_session(w.tenant) as db:
        told = set(
            await db.scalars(
                select(m.MemberNotification.member_id).where(
                    m.MemberNotification.kind == "agent_rule_suggested"
                )
            )
        )
    assert office.cleo in told and office.ben not in told
