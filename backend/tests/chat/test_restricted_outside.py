"""What a runtime outside the process is told of a chat that holds restricted content: it
gets the conversation as one text, by the same rule as the engine in the process. And
what the person reads when no model may answer because of such content."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.chat.replay import RESTRICTED_ANSWER_PLACEHOLDER, RESTRICTED_PLACEHOLDER
from oc8.modelrouter.router import (
    LOCAL_MODEL_NEEDED,
    LOCAL_MODEL_NEEDED_DE,
    ClassificationViolation,
)
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.run_context import LOCAL_MODEL_NEEDED_KEY, merge_context
from tests.chat.test_message_tree import _commit, _reply, _send, _session
from tests.chat.test_replay import _answered
from tests.conftest import AppSessionFactory
from tests.runtime.test_executor import _RecordingChannels

pytestmark = pytest.mark.asyncio


class _Outside:
    """A runtime of a container's kind: it notes what it is given."""

    def __init__(self, raises: Exception | None = None, **result: Any) -> None:
        self.raises = raises
        self.result = {"status": "done", "output": "She is well.", **result}
        self.task_text = ""
        self.flagged: bool | None = None
        #: Done to the run while it works, as the gateway would.
        self.meanwhile: Callable[[Any, m.AgentRun], Any] | None = None

    async def execute(self, db: Any, **kw: Any) -> RunResult:
        run = await db.get_one(m.AgentRun, kw["run_id"])
        self.task_text = kw["task_text"]
        self.flagged = bool(run.context.get("contains_restricted"))
        if self.meanwhile is not None:
            await self.meanwhile(db, run)
        if self.raises is not None:
            raise self.raises
        return RunResult(task_id=run.task_id, agent_id=kw["agent"].id, **self.result)


async def _model(db: Any, session: m.ChatSession, which: str) -> None:
    """The chat's agent on a local model, one elsewhere, or one that may be either."""
    agent = await db.get_one(m.Agent, session.agent_id)
    if which != "either":
        agent.presentation = {"provider": "ollama" if which == "local" else "openai"}
        await db.flush()
        return
    tiers = {}
    for tier, provider in (("fast", "ollama"), ("strong", "openai")):
        locality = "local" if provider == "ollama" else "cloud"
        one = m.ModelConfig(
            tenant_id=session.tenant_id, provider=provider, model=tier, locality=locality
        )
        db.add(one)
        await db.flush()
        tiers[tier] = str(one.id)
    auto = m.ModelConfig(
        tenant_id=session.tenant_id,
        provider="auto",
        model="router",
        locality="cloud",
        params={"tiers": tiers},
    )
    db.add(auto)
    await db.flush()
    agent.model_config_id = auto.id
    await db.flush()


async def _run(run: m.AgentRun, runtime: Any) -> None:
    message = RunMessage(
        run_id=str(run.id), tenant_id=str(run.tenant_id), entry_id="0-0", redelivered=False
    )
    await execute_run(message, runtime=runtime)


async def _answer(app_session: AppSessionFactory, run: m.AgentRun) -> m.ChatMessage:
    async with app_session(run.tenant_id) as db:
        return (
            await db.execute(
                select(m.ChatMessage).where(
                    m.ChatMessage.run_id == run.id, m.ChatMessage.role == "assistant"
                )
            )
        ).scalar_one()


@pytest.mark.parametrize("which", ["cloud", "either", "local"])
async def test_an_outside_runtime_gets_restricted_messages_only_for_a_local_model(
    app_session: AppSessionFactory, redis_url: str, which: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        await _model(db, session, which)
        _u, asking, answered = await _answered(db, session, asks="Is Anna ill?", restricted=True)
        answered.restricted = False  # stored before it was taken over from the run
        await db.flush()
        said = await _reply(db, asking, "She has a cold.")
        assert said.restricted
        _u, run = await _send(db, session, "and now?")
        await _commit(db, tenant)
    runtime = _Outside()
    await _run(run, runtime)
    local = which == "local"
    assert ("Is Anna ill?" in runtime.task_text) is local
    assert ("She has a cold." in runtime.task_text) is local
    assert (RESTRICTED_ANSWER_PLACEHOLDER in runtime.task_text) is not local
    assert (RESTRICTED_PLACEHOLDER in runtime.task_text) is not local
    assert runtime.task_text.startswith("User: How is Anna?")
    assert runtime.task_text.endswith("User: and now?")
    assert runtime.flagged is local, "said on the run before its first model call"
    assert (await _answer(app_session, run)).restricted is local


@pytest.mark.parametrize("which", ["cloud", "local"])
async def test_an_ordinary_chat_goes_to_an_outside_runtime_as_it_is(
    app_session: AppSessionFactory, redis_url: str, which: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        await _model(db, session, which)
        _u, first = await _send(db, session, "one")
        await _reply(db, first, "answer one")
        _u, run = await _send(db, session, "two")
        await _commit(db, tenant)
    runtime = _Outside()
    await _run(run, runtime)
    assert runtime.task_text == "User: one\nYou (assistant): answer one\nUser: two"
    assert runtime.flagged is False
    assert (await _answer(app_session, run)).restricted is False


async def _noted(db: Any, run: m.AgentRun) -> None:
    # A refused run holds restricted content, or it would not have been refused.
    await merge_context(db, run, {LOCAL_MODEL_NEEDED_KEY: True, "contains_restricted": True})


@pytest.mark.parametrize("how", ["raised", "reported"])
async def test_the_refusal_of_a_follow_up_says_which_and_that_planning_anew_helps(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """In the chat. Its title may be restricted itself, so a messenger is not told it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        duty = m.Responsibility(
            tenant_id=tenant,
            member_id=session.member_id,
            chat_session_id=session.id,
            title="Anna's illness",
            goal="Ask how she is",
        )
        db.add(duty)
        await db.flush()
        _u, run = await _send(
            db,
            session,
            "Follow-up: ask",
            role="followup",
            followup={"responsibility_id": str(duty.id)},
            restricted=True,
        )
        member = await db.get_one(m.OrgMember, session.member_id)
        account = f"account-{tenant}"
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=tenant,
                channel="zz_unknown",
                user_id=member.subject_uuid,
                member_id=member.id,
                external_id=account,
            )
        )
        told = {"chat_channel": "zz_unknown", "chat_channel_external_id": account}
        await merge_context(db, run, told)
        await _commit(db, tenant)
    fake = _RecordingChannels(app_session, tenant, run.id, channel="zz_unknown")
    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", fake._channels_for_tenant)
    if how == "raised":
        runtime = _Outside(ClassificationViolation("refused"))
    else:
        runtime = _Outside(status="failed", output="API Error: 403")
        runtime.meanwhile = _noted
    await _run(run, runtime)
    answer = await _answer(app_session, run)
    [(_to, sent)] = fake.said
    assert "The follow-up “Anna's illness” was not done" in answer.content
    assert answer.restricted
    assert "Anna" not in sent and "planned follow-up was not done" in sent
    assert all("planned anew" in text for text in (answer.content, sent))


@pytest.mark.parametrize("how", ["raised", "noted", "reported", "other"])
@pytest.mark.parametrize("german", [False, True], ids=["en", "de"])
async def test_the_person_reads_why_no_model_may_answer(
    app_session: AppSessionFactory,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    german: bool,
) -> None:
    """Refused in the process, or by the gateway a container calls. In the language they
    asked in."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        _u, run = await _send(db, session, "Wie geht es der Anna?" if german else "How is Anna?")
        member = await db.get_one(m.OrgMember, session.member_id)
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=tenant,
                channel="zz_unknown",
                user_id=member.subject_uuid,
                member_id=member.id,
                external_id=f"account-{tenant}",
            )
        )
        await merge_context(
            db,
            run,
            {"chat_channel": "zz_unknown", "chat_channel_external_id": f"account-{tenant}"},
        )
        await _commit(db, tenant)
    fake = _RecordingChannels(app_session, tenant, run.id, channel="zz_unknown")
    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", fake._channels_for_tenant)
    if how == "raised":
        runtime = _Outside(ClassificationViolation("refused"))
    elif how == "reported":
        runtime = _Outside(status="failed", output="API Error: 403")
    else:
        runtime = _Outside(RuntimeError("exited 1"))
    if how in ("noted", "reported"):
        runtime.meanwhile = _noted
    await _run(run, runtime)
    answer = await _answer(app_session, run)
    [(_to, sent)] = fake.said
    refusal = LOCAL_MODEL_NEEDED_DE if german else LOCAL_MODEL_NEEDED
    if how == "other":
        assert refusal not in answer.content and refusal not in sent
        for text in (answer.content, sent):
            assert text.startswith("Das hat nicht geklappt" if german else "That didn't work out")
    else:
        assert answer.content == sent == refusal
