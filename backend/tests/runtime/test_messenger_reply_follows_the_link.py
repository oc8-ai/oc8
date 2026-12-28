"""What a run sends to a messenger goes to the account its member has linked NOW,
and says no more there than what the run read allows."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Collection
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.channels.notice import ChannelCapabilities
from oc8.config import get_settings
from oc8.data_rights.touched import take_over
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.repository import RunRepository
from tests.conftest import AppSessionFactory

CHANNEL = "telegram"
ANSWER = "Carl owes 4,200 EUR."
_QUESTION = {
    "id": "who",
    "prompt": "Remind Carl of 4,200 EUR?",
    "kind": "single",
    "options": [{"key": "y", "label": "Yes"}, {"key": "n", "label": "No"}],
}


class _Channel:
    def __init__(self, ceiling: str = "internal") -> None:
        self.ceiling = ceiling
        self.said: list[tuple[str, str]] = []

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(max_classification=self.ceiling)

    def is_direct(self, external_id: str) -> bool:
        return True

    async def say(self, external_id: str, text: str) -> None:
        self.said.append((external_id, text))


class _SaysNotIfDirect:
    """A capa from before core asked for `is_direct`."""

    def __init__(self) -> None:
        self.said: list[tuple[str, str]] = []

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(max_classification="restricted")

    async def say(self, external_id: str, text: str) -> None:
        self.said.append((external_id, text))


class _World:
    def __init__(self, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> None:
        self.app_session = app_session
        self.tenant = uuid.uuid4()
        self.channel: Any = _Channel()
        self.member = self.agent = self.session = self.run = uuid.uuid4()

        async def channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
            return {CHANNEL: self.channel}

        monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", channels)

    async def open(self, read: Collection[str] = (), **context: Any) -> None:
        """Anna writes from the account "old"; the run that answers her is queued."""
        async with self.app_session(self.tenant) as db:
            anna = m.OrgMember(tenant_id=self.tenant, subject="anna", subject_uuid=uuid.uuid4())
            department = m.Department(tenant_id=self.tenant, name="Sales")
            db.add_all([anna, department])
            await db.flush()
            agent = m.Agent(tenant_id=self.tenant, department_id=department.id, name="Oscar")
            db.add(agent)
            await db.flush()
            session = m.ChatSession(tenant_id=self.tenant, agent_id=agent.id, member_id=anna.id)
            db.add(session)
            await db.flush()
            self.member, self.agent, self.session = anna.id, agent.id, session.id
            run = await RunRepository(db).create(
                tenant_id=self.tenant,
                agent_id=agent.id,
                source="chat",
                context={
                    "task": "hi",
                    "chat_session_id": str(session.id),
                    "chat_channel": CHANNEL,
                    "chat_channel_external_id": "old",
                    **context,
                },
            )
            self.run = run.id
            if read:
                await take_over(db, run, read)
        await self.links("old")

    async def links(self, account: str, member: uuid.UUID | None = None) -> None:
        async with self.app_session(self.tenant) as db:
            db.add(
                m.ApprovalChannelBinding(
                    tenant_id=self.tenant,
                    channel=CHANNEL,
                    user_id=uuid.uuid4(),
                    member_id=member or self.member,
                    external_id=account,
                )
            )

    async def unlinks(self) -> None:
        async with self.app_session(self.tenant) as db:
            for row in await db.scalars(select(m.ApprovalChannelBinding)):
                row.revoked_at = dt.datetime.now(tz=dt.UTC)

    async def runs(self, meanwhile: Any = None, **result: Any) -> None:
        async def runner(_db: Any, **kw: Any) -> RunResult:
            if meanwhile is not None:
                await meanwhile()
            if result.get("status") == "raises":
                raise RuntimeError(ANSWER)
            said = {"status": "done", "output": ANSWER, "tool_calls": [], "steps": 1, **result}
            return RunResult(task_id=uuid.uuid4(), agent_id=kw["agent"].id, **said)

        class _Runtime:
            async def execute(self, db: Any, **kw: Any) -> RunResult:
                return await runner(db, **kw)

        await execute_run(
            RunMessage(
                run_id=str(self.run), tenant_id=str(self.tenant), entry_id="0-0", redelivered=False
            ),
            runtime=_Runtime(),
        )

    @property
    def said(self) -> list[tuple[str, str]]:
        said: list[tuple[str, str]] = self.channel.said
        return said

    @property
    def link(self) -> str:
        return f"{get_settings().frontend_base_url.rstrip('/')}/oscar?session={self.session}"


@pytest.fixture
def world(app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(app_session, monkeypatch)


#: Every way a run ends or parks with words for its messenger.
_ENDINGS = [
    pytest.param({}, id="answer"),
    pytest.param({"status": "failed"}, id="failed"),
    pytest.param({"status": "raises"}, id="raised"),
    pytest.param({"status": "waiting_for_approval"}, id="approval"),
    pytest.param({"status": "waiting_for_input", "output": "Which?"}, id="question"),
    pytest.param(
        {"status": "waiting_for_input", "output": "Which?", "pending_questions": [_QUESTION]},
        id="numbered question",
    ),
]


@pytest.mark.parametrize("ending", _ENDINGS)
async def test_nothing_goes_to_an_account_that_was_unlinked_meanwhile(
    world: _World, ending: dict[str, Any]
) -> None:
    await world.open()
    await world.runs(world.unlinks, **ending)
    assert world.said == []


async def test_the_answer_stays_in_the_chat_when_no_account_is_linked(world: _World) -> None:
    await world.open()
    await world.runs(world.unlinks)
    async with world.app_session(world.tenant) as db:
        said = list(await db.scalars(select(m.ChatMessage.content)))
    assert said == [ANSWER] and world.said == []


@pytest.mark.parametrize("ending", _ENDINGS)
async def test_it_goes_to_the_account_the_member_linked_meanwhile(
    world: _World, ending: dict[str, Any]
) -> None:
    async def new_phone() -> None:
        await world.unlinks()
        await world.links("new")

    await world.open()
    await world.runs(new_phone, **ending)
    assert [account for account, _ in world.said] == ["new"]


@pytest.mark.parametrize("ending", _ENDINGS)
async def test_nothing_goes_to_a_member_who_was_removed(
    world: _World, ending: dict[str, Any]
) -> None:
    """Also while the link itself still stands."""

    async def leaves() -> None:
        async with world.app_session(world.tenant) as db:
            (await db.get_one(m.OrgMember, world.member)).deleted_at = dt.datetime.now(tz=dt.UTC)

    await world.open()
    await world.runs(leaves, **ending)
    assert world.said == []


async def test_nothing_goes_to_the_colleague_who_has_the_account_now(world: _World) -> None:
    async def takes_over() -> None:
        await world.unlinks()
        async with world.app_session(world.tenant) as db:
            carl = m.OrgMember(tenant_id=world.tenant, subject="carl", subject_uuid=uuid.uuid4())
            db.add(carl)
            await db.flush()
            carl_id = carl.id
        await world.links("old", carl_id)

    await world.open()
    await world.runs(takes_over)
    assert world.said == []


@pytest.mark.parametrize("ceiling", ["internal", "confidential", "restricted"])
@pytest.mark.parametrize(
    "ending",
    [
        {},
        {"status": "failed"},
        {"status": "waiting_for_input", "pending_questions": [_QUESTION]},
    ],
    ids=["answer", "failure that quotes", "question"],
)
async def test_restricted_text_never_leaves_only_a_hint_with_the_link(
    world: _World, ceiling: str, ending: dict[str, Any]
) -> None:
    world.channel = _Channel(ceiling)
    await world.open()
    await world.runs(contains_restricted=True, **ending)
    [(account, text)] = world.said
    assert account == "old" and "4,200" not in text and world.link in text


@pytest.mark.parametrize("ceiling", ["public", "internal", "confidential", "restricted"])
@pytest.mark.parametrize("own", [True, False], ids=["own login", "shared login"])
async def test_what_a_right_decides_on_needs_a_channel_for_confidential(
    world: _World, ceiling: str, own: bool
) -> None:
    world.channel = _Channel(ceiling)
    entry = f"custom/mail:member:{uuid.uuid4()}" if own else "odoo/odoo:sales"
    await world.open(read=[entry])
    await world.runs()
    [(_, text)] = world.said
    if ceiling in ("confidential", "restricted"):
        assert text == ANSWER
    else:
        assert "4,200" not in text and world.link in text


async def test_what_limits_nobody_is_told_as_before(world: _World) -> None:
    await world.open(read=["oc8/private:words", "oc8/outside:words", "oc8/directory:people"])
    await world.runs()
    assert world.said == [("old", ANSWER)]


async def test_a_fixed_notice_quotes_nothing_and_is_sent_as_it_is(world: _World) -> None:
    await world.open(read=["odoo/odoo:sales"])
    await world.runs(status="waiting_for_approval")
    assert world.said == [("old", "This needs an approval before I can continue -- see oc8.")]


@pytest.mark.parametrize(
    ("base", "source", "told"),
    [
        ("internal", None, True),
        ("confidential", None, False),
        ("internal", "confidential", False),
    ],
)
async def test_an_agent_that_reads_confidential_knowledge(
    world: _World, base: str, source: str | None, told: bool
) -> None:
    await world.open()
    async with world.app_session(world.tenant) as db:
        agent = await db.get_one(m.Agent, world.agent)
        kb = m.KnowledgeBase(
            tenant_id=world.tenant, name="Prices", embedding_model="m", classification=base
        )
        db.add(kb)
        await db.flush()
        db.add(
            m.KnowledgeGrant(
                tenant_id=world.tenant,
                kb_id=kb.id,
                grantee_type="department",
                grantee_id=agent.department_id,
            )
        )
        if source is not None:
            listed = m.DataSource(
                tenant_id=world.tenant,
                name="List",
                connector_type="upload",
                classification=source,
            )
            db.add(listed)
            await db.flush()
            kb.source_ids = [str(listed.id)]
    await world.runs()
    [(_, text)] = world.said
    assert (text == ANSWER) is told


async def test_a_capa_that_cannot_say_whether_an_account_is_direct_gets_nothing(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    from oc8.channels.dispatch import tell_sender

    world.channel = _SaysNotIfDirect()
    await world.open()
    with caplog.at_level(logging.WARNING, logger="oc8.channels.dispatch"):
        await world.runs()
        await tell_sender(world.channel, "old", "Connected.")
    assert world.said == []
    warned = [one.getMessage() for one in caplog.records if "is_direct" in one.getMessage()]
    assert len(warned) == 1 and "old" not in warned[0]
