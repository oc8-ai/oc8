"""A card worded from a system an administrator blocked since: nobody reads it, nobody says
yes to it, and it is whole again when the block ends."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import event

from oc8 import models as m
from oc8.approvals.content import kept_from
from oc8.approvals.repo import RULE_LIMIT_KEY, RULE_LIMIT_TEXT
from oc8.authz.scope import AgentActor, scope_for_member
from oc8.channels.content import for_channel
from oc8.channels.dispatch import BLOCKED_WAITS, _may_not_read, notice_for
from oc8.channels.notice import ChannelCapabilities
from oc8.data_rights.touched import FLOW_AREAS_KEY
from oc8.notifications.events import on_approval_created
from tests.conftest import AppSessionFactory
from tests.connections.closed_words import WORDS, ClosedWords, closed_words

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


async def _card(
    one: ClosedWords,
    *,
    owned: bool = False,
    named: dict[str, Any] | None = None,
    action_type: str = "tool_send",
    **payload: Any,
) -> uuid.UUID:
    payload = {"run_id": str(one.run_id), "tool": "odoo__write", "arguments": {}, **payload}
    if owned:
        payload["direct_access"] = {
            "decider": "member",
            "member_id": str(one.office.admin.member_id),
            "account": "organisation",
            **(named or {}),
        }
    async with one.app_session(one.tenant) as db:
        card = m.ApprovalRequest(
            tenant_id=one.tenant,
            agent_id=one.office.assistant_id,
            department_id=one.office.department_id,
            task_id=one.task_id,
            action_type=action_type,
            title=f"Notiz: {WORDS}",
            detail=WORDS,
            payload=payload,
        )
        db.add(card)
        await db.flush()
        await on_approval_created(db, card)
        return card.id


@pytest.mark.parametrize("owned", [True, False], ids=["own", "department"])
async def test_nobody_reads_it_or_says_yes_until_the_block_ends(
    app_session: AppSessionFactory, owned: bool
) -> None:
    one = await closed_words(app_session)
    card = await _card(one, owned=owned)
    async with one.client() as http:
        assert WORDS in (await http.get("/approvals")).text
        assert WORDS in (await http.get("/notifications")).text
        await one.block()
        listed = await http.get("/approvals")
        assert WORDS not in listed.text
        [shown] = [c for c in listed.json() if c["id"] == str(card)]
        assert shown["contentHidden"] and shown["partWithheld"]
        assert shown["hiddenBecause"] == "blocked"
        assert WORDS not in (await http.get("/notifications")).text
        yes = await http.post(f"/approvals/{card}/decision", json={"decision": "approve"})
        assert (yes.status_code, yes.json()["detail"]) == (409, "agent_builder:system_blocked")
        await one.unblock()
        assert WORDS in (await http.get("/approvals")).text
        yes = await http.post(f"/approvals/{card}/decision", json={"decision": "approve"})
        assert yes.status_code == 200, yes.text


async def test_it_can_be_rejected(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    card = await _card(one)
    await one.block()
    async with one.client() as http:
        no = await http.post(f"/approvals/{card}/decision", json={"decision": "reject"})
        assert (no.status_code, no.json()["status"]) == (200, "rejected")
        assert WORDS not in no.text


async def test_a_question_with_answers_says_the_same(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    options = [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}]
    card = await _card(one, action_type="decision", options=options)
    await one.block()
    async with one.client() as http:
        yes = await http.post(
            f"/approvals/{card}/decision", json={"decision": "approve", "option": "a"}
        )
        assert (yes.status_code, yes.json()["detail"]) == (409, "agent_builder:system_blocked")


async def test_a_flow_stops_at_it_too(app_session: AppSessionFactory) -> None:
    """A flow's card is worded from what any of its stages read."""
    one = await closed_words(app_session)
    async with one.app_session(one.tenant) as db:
        flow = m.Flow(tenant_id=one.tenant, name="F")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=one.tenant, flow_id=flow.id, semver="1.0.0", spec={}, artifact_hash=b"x"
        )
        db.add(version)
        await db.flush()
        stage, begun = (
            m.FlowRun(
                tenant_id=one.tenant,
                flow_version_id=version.id,
                status="running",
                context=context,
            )
            for context in (
                {"stages": {"s": {"run_id": str(one.run_id)}}},
                {FLOW_AREAS_KEY: {"data_areas": [one.entry]}},
            )
        )
        db.add_all([stage, begun])
        await db.flush()
        runs = [stage.id, begun.id]
    cards = {
        await _card(one, action_type="flow_approval", run_id=None, flow_run_id=str(run))
        for run in runs
    }
    await one.block()
    async with one.client() as http:
        listed = await http.get("/approvals")
        assert WORDS not in listed.text
        because = {c["id"]: c["hiddenBecause"] for c in listed.json()}
        assert because == {str(card): "blocked" for card in cards}
        for card in cards:
            yes = await http.post(f"/approvals/{card}/decision", json={"decision": "approve"})
            assert yes.json()["detail"] == "agent_builder:system_blocked"


async def test_a_messenger_says_that_it_is_blocked(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    card = await _card(one)
    admin = m.ApprovalChannelBinding(id=uuid.uuid4(), member_id=one.office.admin.member_id)
    lead = m.ApprovalChannelBinding(id=uuid.uuid4(), member_id=one.office.lead.member_id)
    await one.block()
    async with one.app_session(one.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        assert (await _may_not_read(db, row, [admin, lead]))[lead.id] == BLOCKED_WAITS


async def test_nor_that_a_rule_stopped_answering_it(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    card = await _card(one, owned=True, **{RULE_LIMIT_KEY: True})
    async with one.client() as http:
        [open_] = [c for c in (await http.get("/approvals")).json() if c["id"] == str(card)]
        assert open_["ruleLimitReached"] is True
        await one.block()
        [shown] = [c for c in (await http.get("/approvals")).json() if c["id"] == str(card)]
        assert (shown["hiddenBecause"], shown["ruleLimitReached"]) == ("blocked", False)
    async with one.app_session(one.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        notice = notice_for(row, classification="internal")
        assert RULE_LIMIT_TEXT in notice.detail
        said = for_channel(notice, ChannelCapabilities(), unread=BLOCKED_WAITS)
        assert said.title == BLOCKED_WAITS
        assert RULE_LIMIT_TEXT not in repr(said)


async def test_the_block_is_asked_about_once_for_all_cards(app_session: AppSessionFactory) -> None:
    one = await closed_words(app_session)
    await _card(one)
    await one.block()

    async def queries(cards: int) -> int:
        async with one.app_session(one.tenant) as db:
            member = await db.get_one(m.OrgMember, one.office.lead.member_id)
            scope = await scope_for_member(db, member, token_role=None)
            rows = [
                m.ApprovalRequest(
                    id=uuid.uuid4(),
                    tenant_id=one.tenant,
                    department_id=one.office.department_id,
                    action_type="tool_send",
                    status="pending",
                    payload={"run_id": str(one.run_id)},
                )
                for _ in range(cards)
            ]
            said: list[str] = []
            connection = (await db.connection()).sync_connection
            assert connection is not None
            event.listen(connection, "before_cursor_execute", lambda *a: said.append(a[2]))
            kept = await kept_from(db, rows, reader=AgentActor(member=member, scope=scope))
            assert len(kept.blocked) == cards
            return len(said)

    assert await queries(1) == await queries(5)


#: What an own card says of its system and its person.
_NAMED = {
    "session_id": str(uuid.uuid4()),
    "tool_key": "zz_unknown",
    "label": WORDS,
    "member_name": WORDS,
    "login_name": WORDS,
    "request": WORDS,
    "agents": [{"id": str(uuid.uuid4()), "name": WORDS}],
    "grant_hours": 24,
}
#: Of an own card nobody reads: that its person decides it, and nothing else.
_ONLY_WHO_DECIDES = {
    "sessionId": "",
    "toolKey": "",
    "label": "",
    "memberName": "",
    "account": None,
    "decider": "member",
    "grantId": None,
    "grantActive": False,
    "awaitingDepartment": False,
    "grantHours": None,
    "agents": [],
    "loginName": "",
    "request": "",
    "chosenAgent": None,
}
_OWN = "/chat/direct-access/approvals"


async def test_its_person_hears_that_they_decide_it_and_can_only_refuse(
    app_session: AppSessionFactory,
) -> None:
    one = await closed_words(app_session)
    card = await _card(one, owned=True, named=_NAMED, arguments={"note": WORDS})
    await one.block()
    async with one.client() as http:
        for door in (_OWN, "/approvals"):
            listed = await http.get(door)
            [shown] = [c for c in listed.json() if c["id"] == str(card)]
            assert shown["directAccess"] == _ONLY_WHO_DECIDES, door
            assert shown["hiddenBecause"] == "blocked"
            assert (shown["title"], shown["toolName"], shown["toolArguments"]) == ("", None, {})
            assert (shown["recordUrl"], shown["scope"], shown["relatedLinks"]) == (None, None, [])
            assert WORDS not in listed.text and "zz_unknown" not in listed.text
        yes = await http.post(f"{_OWN}/{card}/decision", json={"decision": "approve"})
        detail = "agent_builder:direct_access_blocked"
        assert (yes.status_code, yes.json()["detail"]) == (409, detail)
        no = await http.post(f"{_OWN}/{card}/decision", json={"decision": "reject"})
        assert (no.status_code, no.json()["status"]) == (200, "rejected")
        assert no.json()["directAccess"] == _ONLY_WHO_DECIDES
        assert WORDS not in no.text


async def test_nobody_else_hears_of_it_and_a_departments_card_says_no_more_than_before(
    app_session: AppSessionFactory,
) -> None:
    one = await closed_words(app_session)
    own, departments = await _card(one, owned=True), await _card(one)
    await one.block()
    async with one.client("lead", role="member") as http:
        assert str(own) not in (await http.get("/approvals")).text
        assert (await http.get(_OWN)).json() == []
    async with one.client() as http:
        [shown] = [c for c in (await http.get("/approvals")).json() if c["id"] == str(departments)]
        assert shown["directAccess"] is None
