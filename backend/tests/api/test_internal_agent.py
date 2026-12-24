"""The isolated-agent internal API: token scoping + transcript serde. The full
container round-trip is exercised live (needs Docker), not here."""

from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from oc8.api.v1.internal_agent import RUN_SCOPE, _from_message, _to_messages
from oc8.modelrouter import NeutralMessage, ToolCall, chunk_from_result
from oc8.modelrouter.types import ImagePart, TextPart
from tests.data_rights.rights import NOBODY_ASKED


def _as_stream(fake_complete: Any) -> Any:
    """Wrap a fake `fake_complete(...) -> CompletionResult` callable so it can
    be monkeypatched onto `stream_completion_with_fallback` -- an async
    generator function of the same call signature, yielding the ONE chunk a
    non-streaming fake's whole answer becomes. Same synthesis
    stream_with_fallback itself does for any adapter without `.stream()`."""

    async def _stream(*args: object, **kw: object) -> Any:
        yield chunk_from_result(await fake_complete(*args, **kw))

    return _stream


def test_transcript_serde_round_trips() -> None:
    msgs = [
        NeutralMessage(role="system", content="sys"),
        NeutralMessage(role="user", content="do it"),
        NeutralMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="search_records", arguments={"model": "crm.lead"})],
        ),
        NeutralMessage(role="tool", content="result", tool_call_id="c1", name="search_records"),
    ]
    raw = [_from_message(m) for m in msgs]
    back = _to_messages(raw)
    assert [m.role for m in back] == ["system", "user", "assistant", "tool"]
    assert back[2].tool_calls[0].name == "search_records"
    assert back[2].tool_calls[0].arguments == {"model": "crm.lead"}
    assert back[3].tool_call_id == "c1" and back[3].name == "search_records"


def test_transcript_serde_round_trips_image_content_through_real_json() -> None:
    """A vision-enabled first step's transcript can hold list `content` mixing
    text and image parts -- this must survive an ACTUAL json.dumps/json.loads
    round trip (not just calling the serde helpers back-to-back in Python),
    since that's exactly what committing the transcript to the run's JSONB
    `context` column does between every /step + /tool request in this
    endpoint's stateless loop. `ImagePart.data` is raw bytes, which plain
    json.dumps cannot serialize at all without the base64 encode/decode in
    `_content_to_json`/`_content_from_json`."""
    image_bytes = bytes(range(256))
    msgs = [
        NeutralMessage(role="system", content="sys"),
        NeutralMessage(
            role="user",
            content=[
                TextPart(text="what's in this image?"),
                ImagePart(data=image_bytes, content_type="image/png"),
            ],
        ),
    ]
    raw = [_from_message(m) for m in msgs]
    # The real persist path: an actual JSON round trip, standing in for the
    # JSONB `context` commit/reload -- not just re-calling the helpers.
    persisted = json.loads(json.dumps(raw))
    back = _to_messages(persisted)

    assert back[0].role == "system"
    assert back[0].content == "sys"
    assert back[1].role == "user"
    assert back[1].content == [
        TextPart(text="what's in this image?"),
        ImagePart(data=image_bytes, content_type="image/png"),
    ]


def test_run_scope_is_the_exact_run() -> None:
    rid = uuid.uuid4()
    assert f"{RUN_SCOPE}{rid}" == f"run:{rid}"
    # A token scoped to another run must not match this one.
    assert f"{RUN_SCOPE}{uuid.uuid4()}" != f"{RUN_SCOPE}{rid}"


@pytest.mark.asyncio
async def test_endpoint_refuses_a_non_agent_token(app_session: object) -> None:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.auth import get_identity_provider
    from oc8.main import create_app

    tenant = uuid.uuid4()
    rid = uuid.uuid4()
    # An operator token (kind=operator) must be refused by the internal API even
    # with the right run scope — only kind=agent shells may drive a run.
    op = get_identity_provider().mint(
        tenant_id=tenant, subject="op", role="org_admin", scopes=[f"run:{rid}"]
    )
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{rid}/step",
                headers={"Authorization": f"Bearer {op}"},
            )
            assert r.status_code == 403


@pytest.mark.asyncio
async def test_a_step_is_metered(app_session: object, monkeypatch: pytest.MonkeyPatch) -> None:
    """An isolated run's model turns happen HERE, so they must be billed here --
    otherwise a deployment on OC8_AGENT_ISOLATION=true meters nothing and its
    budgets stay empty forever."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import func, select

    from oc8 import models as m
    from oc8.auth import get_identity_provider
    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage
    from oc8.runtime.states import RunState

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={},
        )
        db.add(agent)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state=RunState.RUNNING.value,
            context={"task": "verkauf etwas"},
        )
        db.add(run)
        await db.flush()
        run_id, dept_id = run.id, dept.id

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(tokens_in=120, tokens_out=30),
            stop_reason="stop",
            provider="openai_compatible",
            model="opaas_ai:odoo-gpt",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    token = get_identity_provider().mint(
        tenant_id=tenant,
        subject=f"agent:{agent.id}",
        role="agent_default",
        kind="agent",
        scopes=[f"run:{run_id}"],
    )
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text

    async with app_session(tenant) as db:  # type: ignore[operator]
        total = (
            await db.execute(
                select(
                    func.count(),
                    func.coalesce(
                        func.sum(m.TokenUsageRecord.tokens_in + m.TokenUsageRecord.tokens_out), 0
                    ),
                ).where(m.TokenUsageRecord.tenant_id == tenant)
            )
        ).one()
        assert total[0] == 1
        assert total[1] == 150
        row = (
            await db.execute(
                select(m.TokenUsageRecord).where(m.TokenUsageRecord.tenant_id == tenant)
            )
        ).scalar_one()
        # Attributed to the agent AND its department, so a department budget sees it.
        assert row.agent_id == agent.id and row.department_id == dept_id


# ------------------------------------------------------- parity with in-process


def _agent_token(tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID) -> str:
    from oc8.auth import get_identity_provider

    return get_identity_provider().mint(
        tenant_id=tenant,
        subject=f"agent:{agent_id}",
        role="agent_default",
        kind="agent",
        scopes=[f"run:{run_id}"],
    )


async def _seed_lead_with_mate_and_skill(db: Any, tenant: uuid.UUID) -> tuple[Any, Any, Any]:
    from oc8 import models as m
    from oc8.runtime.states import RunState

    dept = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
    db.add(dept)
    await db.flush()
    lead = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        role_title="Lead",
        status="running",
        narrowing={},
        definition={},
        presentation={},
        is_team_lead=True,
    )
    mate = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Rico",
        status="idle",
        narrowing={},
        definition={},
        presentation={},
    )
    skill = m.Skill(
        tenant_id=tenant,
        name="Angebots-Check",
        description="Pruft Angebote.",
        author="oc8 core",
    )
    db.add_all([lead, mate, skill])
    await db.flush()
    version = m.SkillVersion(
        tenant_id=tenant,
        skill_id=skill.id,
        semver="1.0.0",
        artifact_hash=b"\x00" * 32,
        definition={
            "oc8_skill": 1,
            "id": "sk-angebot",
            "version": "1.0.0",
            "instruction": "Prufe das Angebot.",
            "requires": {"tools": [{"tool": "read_record", "rights": ["read"]}], "kbs": []},
            "guardrails": [],
        },
    )
    db.add(version)
    await db.flush()
    skill.current_version_id = version.id
    db.add(
        m.SkillAssignment(
            tenant_id=tenant, agent_id=lead.id, skill_version_id=version.id, enabled=True
        )
    )
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=lead.id,
        state=RunState.RUNNING.value,
        context={"task": "Erstelle ein Angebot fuer Kunde X"},
    )
    db.add(run)
    await db.flush()
    return lead, mate, run


@pytest.mark.asyncio
async def test_step_offers_the_same_tools_as_the_in_process_engine(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE regression guard for this slice. The isolated path had drifted to
    offering only MCP tools -- no memory_write, no ask_user, no delegate_task, no
    skills. If the two lists ever diverge again, this test says so."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8 import models as m
    from oc8.agent.control_tools import offered_tools
    from oc8.agent.harness.caps import ModelCaps
    from oc8.agent.preamble import build_run_preamble
    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        lead, _mate, run = await _seed_lead_with_mate_and_skill(db, tenant)
        lead_id, run_id = lead.id, run.id

    seen: dict[str, Any] = {}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen["tools"] = kw["tools"]
        seen["messages"] = kw["messages"]
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    token = _agent_token(tenant, lead_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text

    offered_isolated = sorted(t.name for t in seen["tools"])

    async with app_session(tenant) as db:  # type: ignore[operator]
        agent = await db.get(m.Agent, lead_id)
        assert agent is not None
        pre = await build_run_preamble(
            db,
            agent=agent,
            tenant_id=tenant,
            task_text="Erstelle ein Angebot fuer Kunde X",
            frame={},
            model_locality="eu",
            caps=ModelCaps(),
            max_steps=40,
        )
        offered_in_process = sorted(
            t.name
            for t in offered_tools(
                agent,
                assigned_skills=pre.assigned_skills,
                active_skills=[],
                mcp_tools=[],
                # The in-process engine always passes this (it has no workspace
                # mount); this agent has no runtime_ref set either, so it falls
                # back to the builtin isolated shell -- also with no local
                # filesystem -- and must offer the same tool for parity.
                offer_write_output_file=True,
                # Deliberately NOT offer_run_shell=True here: engine.py's
                # loop()._offered() never passes it either. Only the
                # isolated runtime's isolated_shell.py can pre-execute a
                # command locally and hand back a local_result -- the
                # in-process engine has no equivalent, so real production
                # in-process runs correctly never offer run_shell. That
                # asymmetry is asserted explicitly below instead of being
                # papered over by a synthetic match.
            )
        )

    # run_shell is the one intentional asymmetry between the two runtimes
    # (see the comment above) -- assert it directly rather than forcing the
    # two lists to artificially match.
    assert "run_shell" in offered_isolated
    assert "run_shell" not in offered_in_process
    assert [n for n in offered_isolated if n != "run_shell"] == offered_in_process
    assert "memory_write" in offered_isolated
    assert "ask_user" in offered_isolated
    assert "delegate_task" in offered_isolated, "a team lead must be able to delegate"
    assert any(n.startswith("skill_") for n in offered_isolated), "skills must be invocable"
    assert "write_output_file" in offered_isolated
    # Components are on by default: no ComponentGrant row was seeded.
    assert "render_component" in offered_isolated
    assert "render_component" in offered_in_process


@pytest.mark.asyncio
async def test_step_withholds_delegate_task_from_a_batch_row(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The isolated runtime offers a batch row what the in-process engine
    does: submit_result, and no delegate_task even for a team lead -- a
    sub-task's outcome would end in another run, not the row's. A row that
    tries to finish without its result is reminded once."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8 import models as m
    from oc8.batches.context import batch_context
    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        lead, _mate, run = await _seed_lead_with_mate_and_skill(db, tenant)
        batch = m.AgentBatch(
            id=uuid.uuid4(),
            tenant_id=tenant,
            agent_id=lead.id,
            name="Leads",
            instruction="Rate {{Company}}",
            result_columns=[{"name": "Score", "description": "1 to 5", "type": "number"}],
        )
        row = m.AgentBatchRow(
            id=uuid.uuid4(), tenant_id=tenant, batch_id=batch.id, row_index=0,
            input={"Company": "Acme"}, rehearsal=False,
        )  # fmt: skip
        run.source = "batch"
        run.context = batch_context(batch=batch, row=row)
        await db.flush()
        lead_id, run_id = lead.id, run.id

    seen: dict[str, Any] = {"calls": 0}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen["tools"] = kw["tools"]
        seen["calls"] += 1
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    token = _agent_token(tenant, lead_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text

    offered = {t.name for t in seen["tools"]}
    assert "submit_result" in offered
    assert "delegate_task" not in offered
    # Finishing without a result: reminded once, then it may end.
    assert seen["calls"] == 2


@pytest.mark.asyncio
async def test_a_step_outside_a_batch_never_rereads_the_run_to_finish(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fresh read before finishing looks for a submitted result: only a
    batch row has one to look for, so no other step pays for it."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        lead, _mate, run = await _seed_lead_with_mate_and_skill(db, tenant)
        lead_id, run_id = lead.id, run.id

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    rereads: list[Any] = []
    real_refresh = AsyncSession.refresh

    async def spying_refresh(self: AsyncSession, instance: Any, *args: Any, **kw: Any) -> None:
        names = args[0] if args else kw.get("attribute_names")
        if names == ["context"]:
            rereads.append(instance)
        await real_refresh(self, instance, *args, **kw)

    monkeypatch.setattr(AsyncSession, "refresh", spying_refresh)
    token = _agent_token(tenant, lead_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["done"] is True, r.text
    assert rereads == []


@pytest.mark.asyncio
async def test_step_withholds_write_output_file_from_a_real_runtime_plugin(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real runtime plugin (e.g. claude_code_runtime) has its own local file
    tools inside its container -- offering write_output_file too would be
    redundant. Only the builtin isolated shell (or an unset runtime_ref, which
    falls back to it) has no filesystem of its own and needs the tool."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        lead, _mate, run = await _seed_lead_with_mate_and_skill(db, tenant)
        lead.runtime_ref = str(uuid.uuid4())
        lead_id, run_id = lead.id, run.id

    seen: dict[str, Any] = {}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen["tools"] = kw["tools"]
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    token = _agent_token(tenant, lead_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            # A plugin runtime's sandbox never drives /step at all (its run
            # token is for the tool gateway), so it is never offered
            # write_output_file here either.
            assert r.status_code == 403, r.text

    assert "tools" not in seen


@pytest.mark.asyncio
async def test_step_seeds_the_roster_so_delegation_can_name_a_real_agent(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offering delegate_task without telling the agent who its colleagues are
    would mean every delegation is denied as an invalid agent_id."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        lead, mate, run = await _seed_lead_with_mate_and_skill(db, tenant)
        lead_id, mate_id, run_id = lead.id, mate.id, run.id

    seen: dict[str, Any] = {}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen["messages"] = kw["messages"]
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    token = _agent_token(tenant, lead_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text

    seeded = "\n".join(msg.content for msg in seen["messages"])
    assert str(mate_id) in seeded, "the roster must be seeded"
    assert "Angebots-Check" in seeded, "the skills catalog must be seeded"
    assert "Erstelle ein Angebot fuer Kunde X" in seeded


# ------------------------------------------------- control tools under isolation


async def _post_tool(
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    name: str,
    arguments: dict[str, Any],
    local_result: dict[str, Any] | None = None,
    call_id: str = "c1",
) -> tuple[int, dict[str, Any]]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, run_id)
    body: dict[str, Any] = {"id": call_id, "name": name, "arguments": arguments}
    if local_result is not None:
        body["local_result"] = local_result
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/tool",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
            return r.status_code, (r.json() if r.content else {})


_STEP_STAMP = re.compile(r"^\[step \d+/\d+ · [^\]]+\] ")


def _unstamped(output: str) -> str:
    """A tool result without the "[step N/max · HH:MM tz]" stamp the harness
    puts in front of every result the model (and the live log) sees."""
    stamp = _STEP_STAMP.match(output)
    assert stamp is not None, output
    return output[stamp.end() :]


async def _plain_agent_run(db: Any, tenant: uuid.UUID, **run_ctx: Any) -> tuple[Any, Any, Any]:
    """An agent and a RUNNING run with a task already open, and NO MCP
    connection bound -- a control tool must work without one."""
    from oc8 import models as m
    from oc8.runtime.states import RunState

    dept = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        status="running",
        narrowing={},
        definition={},
        presentation={},
    )
    db.add(agent)
    await db.flush()
    task = m.Task(
        tenant_id=tenant,
        department_id=dept.id,
        assigned_agent_id=agent.id,
        title="Erstelle ein Angebot",
        state="in_progress",
    )
    db.add(task)
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state=RunState.RUNNING.value,
        context={**NOBODY_ASKED, "task": "Erstelle ein Angebot", **run_ctx},
    )
    db.add(run)
    await db.flush()
    return agent, task, run


@pytest.mark.asyncio
async def test_memory_write_needs_no_mcp_connection(app_session: object) -> None:
    """The endpoint used to 409 when no connection was bound, which made every
    core-owned tool unusable on a run without one."""
    from sqlalchemy import func, select

    from oc8 import models as m

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "memory_write",
        {"tier": "agent", "content": "Kunde zahlt per Rechnung."},
    )
    assert code == 200, body
    assert body["status"] == "ok"

    async with app_session(tenant) as db:  # type: ignore[operator]
        count = (
            await db.execute(
                select(func.count())
                .select_from(m.MemoryRecord)
                .where(m.MemoryRecord.tenant_id == tenant)
            )
        ).scalar_one()
        assert count == 1


@pytest.mark.asyncio
async def test_ask_user_suspends_the_run_for_a_clarification(app_session: object) -> None:
    """The shell already stops on waiting_for_input and isolated.py already maps
    it -- nothing ever produced it, so an isolated agent could never ask."""
    from oc8 import models as m

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    code, body = await _post_tool(
        tenant, agent_id, run_id, "ask_user", {"question": "Welches Konto soll ich nehmen?"}
    )
    assert code == 200, body
    assert body["status"] == "waiting_for_input"
    # The model's copy carries the harness's "[step N/max ...]" stamp ...
    assert body["output"].endswith("Welches Konto soll ich nehmen?")

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        # The verdict the runtime reads after the container exits.
        assert run.context["isolated_result"]["status"] == "waiting_for_input"
        # ... the verdict a person reads as the question does not.
        assert run.context["isolated_result"]["output"] == "Welches Konto soll ich nehmen?"


@pytest.mark.asyncio
async def test_a_structured_ask_suspends_with_its_questions_beside_the_text(
    app_session: object,
) -> None:
    from oc8 import models as m

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    ask = {
        "questions": [
            {
                "id": "r",
                "prompt": "Region?",
                "kind": "single",
                "options": [{"key": "eu", "label": "EU"}],
            }
        ]
    }
    code, body = await _post_tool(tenant, agent_id, run_id, "ask_user", ask)
    assert code == 200, body
    assert body["status"] == "waiting_for_input"

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        verdict = run.context["isolated_result"]
        # Unstamped: this text becomes the Clarification a person reads.
        assert verdict["output"] == "Region?\n- EU"
        assert "[step" not in verdict["output"]
        assert verdict["questions"][0]["id"] == "r"


@pytest.mark.asyncio
async def test_an_empty_question_does_not_suspend_the_run(app_session: object) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    code, body = await _post_tool(tenant, agent_id, run_id, "ask_user", {"question": "  "})
    assert code == 200, body
    assert body["status"] == "ok"
    # Stamped for the model ("[step N/max ...] ERROR from oc8 (ask_user): ...").
    assert "ERROR" in body["output"] and "non-empty question" in body["output"]


@pytest.mark.asyncio
async def test_delegation_at_the_depth_cap_is_denied(app_session: object) -> None:
    """Proves delegation_depth now reaches _authorize. It used to default to 0 on
    this path, so the cap compared against 0 and a chain could run past it."""
    from oc8 import models as m
    from oc8.agent.control_tools import MAX_DELEGATION_DEPTH

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(
            db, tenant, delegation_depth=MAX_DELEGATION_DEPTH
        )
        agent.is_team_lead = True
        mate = m.Agent(
            tenant_id=tenant,
            department_id=agent.department_id,
            name="Rico",
            status="idle",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(mate)
        await db.flush()
        agent_id, mate_id, run_id = agent.id, mate.id, run.id

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "delegate_task",
        {"agent_id": str(mate_id), "task_text": "Ruf den Kunden an"},
    )
    assert code == 200, body
    assert body["status"] == "denied"
    assert "depth limit" in body["output"]

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.context.get("pending_runs", []) == [], "no sub-run may be created"


@pytest.mark.asyncio
async def test_a_delegated_sub_run_is_recorded_for_the_executor_to_publish(
    app_session: object,
) -> None:
    """run_agent must never publish a sub-run itself; the isolated path likewise
    records it and lets the executor publish after committing."""
    from oc8 import models as m

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.is_team_lead = True
        mate = m.Agent(
            tenant_id=tenant,
            department_id=agent.department_id,
            name="Rico",
            status="idle",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(mate)
        await db.flush()
        agent_id, mate_id, run_id = agent.id, mate.id, run.id

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "delegate_task",
        {"agent_id": str(mate_id), "task_text": "Ruf den Kunden an"},
    )
    assert code == 200, body
    assert body["status"] == "ok"

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        pending = run.context.get("pending_runs", [])
        assert len(pending) == 1
        sub = await db.get(m.AgentRun, uuid.UUID(pending[0]))
        assert sub is not None and sub.agent_id == mate_id


@pytest.mark.asyncio
async def test_invoking_an_assigned_skill_activates_it_across_steps(
    app_session: object,
) -> None:
    """Proves skill_tool_names now reaches _authorize (else the frame check would
    deny it), and that activation survives into the NEXT request -- there is no
    in-memory loop here to hold it."""
    from oc8 import models as m
    from oc8.skills.runtime import load_assigned_skills

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        lead, _mate, run = await _seed_lead_with_mate_and_skill(db, tenant)
        task = m.Task(
            tenant_id=tenant,
            department_id=lead.department_id,
            assigned_agent_id=lead.id,
            title="Erstelle ein Angebot",
            state="in_progress",
        )
        db.add(task)
        await db.flush()
        run.task_id = task.id
        lead_id, run_id = lead.id, run.id
        # Derived from the definition's slug, not the display name -- ask the
        # loader rather than hardcoding it.
        loaded = await load_assigned_skills(db, agent=lead, tenant_id=tenant)
        tool_name = loaded[0].tool_name

    code, body = await _post_tool(tenant, lead_id, run_id, tool_name, {})
    assert code == 200, body
    assert body["status"] == "ok", body
    assert "activated" in body["output"]

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.context.get("active_skill_ids"), "activation must survive the request"
        seeded = "\n".join(msg.get("content", "") for msg in run.context["transcript"])
        assert "Prufe das Angebot." in seeded, "the skill's procedure must reach the model"


@pytest.mark.asyncio
async def test_a_skill_instruction_never_splits_a_tool_call_from_its_result(
    app_session: object,
) -> None:
    """A tool result MUST immediately follow the assistant message that asked for
    it. Appending the activated skill's instruction before the result puts a
    system message between the two, which an OpenAI-compatible provider rejects
    with 400 -- the run dies on the very next step. Found live against
    ai.opaas.online, not in a unit test."""
    from oc8 import models as m
    from oc8.skills.runtime import load_assigned_skills

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        lead, _mate, run = await _seed_lead_with_mate_and_skill(db, tenant)
        task = m.Task(
            tenant_id=tenant,
            department_id=lead.department_id,
            assigned_agent_id=lead.id,
            title="Erstelle ein Angebot",
            state="in_progress",
        )
        db.add(task)
        await db.flush()
        run.task_id = task.id
        # The transcript as /step leaves it: the assistant asked for the skill.
        run.context = {
            **run.context,
            "transcript": [
                {"role": "system", "content": "you are nora"},
                {"role": "user", "content": "Erstelle ein Angebot"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "c1", "name": "skill_angebot", "arguments": {}}],
                },
            ],
        }
        loaded = await load_assigned_skills(db, agent=lead, tenant_id=tenant)
        tool_name = loaded[0].tool_name
        lead_id, run_id = lead.id, run.id

    code, body = await _post_tool(tenant, lead_id, run_id, tool_name, {})
    assert code == 200, body

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        roles = [msg["role"] for msg in run.context["transcript"]]

    # No message is inserted at all: the procedure IS the tool result. A strict
    # backend rejects a mid-conversation system message outright ("Unexpected role
    # 'system' after role 'tool'"), so there must be nothing to misplace.
    assert roles == ["system", "user", "assistant", "tool"], roles
    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert "Prufe das Angebot." in run.context["transcript"][-1]["content"], (
            "the skill's procedure must reach the model, in the tool result"
        )


@pytest.mark.asyncio
async def test_a_repeated_write_does_not_reach_the_tool_server_twice(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Idempotency on the real path (§8.7 R5): a restarted task replaying the same
    write must get the first result, not create a second record. Reads are exempt
    -- deduplicating a search would hide changes the agent is meant to see."""
    from oc8 import models as m

    calls: list[str] = []

    class _CountingSession:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            calls.append(name)
            return f"created id={len(calls)}"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _CountingSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(
            tenant_id=tenant,
            name="Vertrieb",
            frame={"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}},
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="odoo",
            transport="stdio",
            server_url="stdio://odoo",
            connected=True,
            config={"command": "x", "args": []},
            scopes={"read": ["search_records"], "write": ["create_record"]},
        )
        task = m.Task(
            tenant_id=tenant,
            department_id=dept.id,
            assigned_agent_id=agent.id,
            title="Angebot",
            state="in_progress",
        )
        db.add_all([conn, task])
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state="running",
            context={**NOBODY_ASKED, "task": "x", "mcp_connection_id": str(conn.id)},
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id

    args = {"model": "sale.order", "values": {"partner_id": 7}}
    first_code, first = await _post_tool(tenant, agent_id, run_id, "create_record", args)
    second_code, second = await _post_tool(tenant, agent_id, run_id, "create_record", args)

    assert first_code == 200 and second_code == 200, (first, second)
    assert len(calls) == 1, f"the write reached the tool server {len(calls)} times"
    assert "created id=1" in second["output"]
    assert "replay" in second["output"].lower(), "the agent must be told no second action ran"

    # A read is deliberately NOT deduplicated.
    await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "crm.lead"})
    await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "crm.lead"})
    assert calls.count("search_records") == 2, "reads must not be replayed from cache"


@pytest.mark.asyncio
async def test_blast_radius_refuses_a_second_distinct_write(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The isolated runtime claims successful writes before dispatching another."""
    from oc8 import models as m

    calls: list[dict[str, Any]] = []

    class _CountingSession:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            calls.append(arguments)
            return "updated"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _CountingSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(
            tenant_id=tenant,
            name="Operations",
            frame={
                "tools": {"records": {"enabled": True, "read": True, "modify": True}},
                "limits": {"records_per_run": 1},
            },
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Alex",
            status="running",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="records",
            transport="stdio",
            server_url="stdio://records",
            connected=True,
            config={
                "command": "x",
                "args": [],
                "read_before_write": False,
                "focus_spec": {
                    "entity_field": "kind",
                    "id_fields": ["record_id"],
                    "labels": {"case": "Case"},
                },
            },
            scopes={"read": [], "modify": ["update_record"]},
        )
        task = m.Task(
            tenant_id=tenant,
            department_id=dept.id,
            assigned_agent_id=agent.id,
            title="Update cases",
            state="in_progress",
        )
        db.add_all([conn, task])
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state="running",
            context={**NOBODY_ASKED, "task": "x", "mcp_connection_id": str(conn.id)},
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id

    first_code, first = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "update_record",
        {"kind": "case", "record_id": 1},
    )
    second_code, second = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "update_record",
        {"kind": "case", "record_id": 2},
    )

    assert first_code == 200 and second_code == 200, (first, second)
    assert len(calls) == 1
    assert "limit of 1" in second["output"]
    assert "ERROR from oc8" in second["output"]


# ------------------------------------------------- tool-call timing (KPIs)


async def _mcp_backed_run(
    db: Any,
    tenant: uuid.UUID,
    *,
    modify: bool = True,
    parallel_tool_calls: bool = False,
    destructive_tools: list[str] | None = None,
    approval_templates: dict[str, str] | None = None,
    focus_spec: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    create_tools: list[str] | None = None,
) -> tuple[Any, Any]:
    """An agent + RUNNING run with an `odoo` MCP connection bound, the fixture
    the two timing tests below (and the parallel-reads tier tests further
    down) share. Returns (agent_id, run_id).

    `parallel_tool_calls=True` binds a `ModelConfig` whose params declare the
    cap, the same mechanism `tests/agent/test_engine_parallel_reads.py` uses
    for the in-process engine's equivalent fixture -- so `/step`'s
    `resolve_caps(model_config.params)` reads it back as True."""
    from oc8 import models as m

    dept = m.Department(
        tenant_id=tenant,
        name="Vertrieb",
        frame={"tools": {"odoo": {"enabled": True, "read": True, "modify": modify}}},
    )
    db.add(dept)
    await db.flush()
    model_config_id = None
    if parallel_tool_calls:
        model_config = m.ModelConfig(
            tenant_id=tenant,
            provider="fake",
            model="fake",
            params={"parallel_tool_calls": True},
        )
        db.add(model_config)
        await db.flush()
        model_config_id = model_config.id
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        status="running",
        narrowing={},
        definition={},
        presentation={},
        model_config_id=model_config_id,
    )
    db.add(agent)
    await db.flush()
    conn_config: dict[str, Any] = {"command": "x", "args": []}
    if destructive_tools:
        conn_config["destructive_tools"] = destructive_tools
    if approval_templates:
        conn_config["approval_templates"] = approval_templates
    if focus_spec:
        conn_config["focus_spec"] = focus_spec
    if env:
        conn_config["env"] = env
    if create_tools:
        conn_config["create_tools"] = create_tools
    conn = m.McpConnection(
        tenant_id=tenant,
        department_id=dept.id,
        name="odoo",
        transport="stdio",
        server_url="stdio://odoo",
        connected=True,
        config=conn_config,
        scopes={"read": ["search_records"], "write": ["create_record"]},
    )
    task = m.Task(
        tenant_id=tenant,
        department_id=dept.id,
        assigned_agent_id=agent.id,
        title="Angebot",
        state="in_progress",
    )
    db.add_all([conn, task])
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state="running",
        # Listed, as a run is before it calls a tool: where its tools take a file is known.
        context={
            **NOBODY_ASKED,
            "task": "x",
            "mcp_connection_id": str(conn.id),
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
        },
    )
    db.add(run)
    await db.flush()
    return agent.id, run.id


@pytest.mark.asyncio
async def test_successful_isolated_read_records_ledger_access(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8 import models as m

    class _SuccessfulSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            return '{"id": 42, "name": "Acme"}'

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _SuccessfulSession)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(
            db,
            tenant,
            focus_spec={
                "entity_field": "model",
                "id_fields": ["id"],
                "labels": {"crm.lead": "Lead"},
            },
        )

    code, result = await _post_tool(
        tenant, agent_id, run_id, "search_records", {"model": "crm.lead", "id": 42}
    )
    assert code == 200, result

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        entity = run.context["harness"]["ledger"]["entities"]["odoo/crm.lead/42"]
        assert entity["last_read_step"] == 0


@pytest.mark.parametrize(
    ("verdict", "expected_status", "expected_calls"),
    [
        ("approve", "ok", 1),
        ("reject", "denied", 0),
    ],
)
@pytest.mark.asyncio
async def test_resolved_b5_ask_does_not_park_again_on_internal_tool(
    app_session: object,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
    expected_status: str,
    expected_calls: int,
) -> None:
    from oc8 import models as m
    from oc8.agent.harness.calls import call_sig

    calls: list[tuple[str, dict[str, Any]]] = []

    class _RecordingSession(_EmptySchemaSession):
        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            calls.append((name, arguments))
            return "deleted"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _RecordingSession)

    tenant = uuid.uuid4()
    resolved_call = ToolCall(id="resolved", name="create_record", arguments={"id": 7})
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(
            db,
            tenant,
            destructive_tools=["create_record"],
            approval_templates={"create_record": "Allow deleting record {id}?"},
        )
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "resolved_tool_approvals": [
                {
                    "sig": call_sig(resolved_call),
                    "tool": "create_record",
                    "arguments": {"id": 7},
                    "decision": verdict,
                }
            ],
        }

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "create_record",
        {"id": 7, "justification": "Duplicate record"},
    )

    assert code == 200, body
    assert body["status"] == expected_status
    assert body["status"] != "waiting_for_approval"
    assert len(calls) == expected_calls
    if verdict == "reject":
        assert "ERROR" in body["output"]
        assert "operator rejected this action" in body["output"]


@pytest.mark.asyncio
async def test_one_approval_runs_its_call_once_on_internal_tool(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security review of N1, isolated runtime: the approved call runs and
    uses its approval up; the identical call again is asked again, also when
    the run context was written back from a copy that predates the use (a
    leg redelivered after a crash) -- the approval's marker still stops it."""
    from oc8 import models as m
    from oc8.agent.harness.calls import call_sig

    calls: list[tuple[str, dict[str, Any]]] = []

    class _RecordingSession(_EmptySchemaSession):
        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            calls.append((name, arguments))
            return "deleted"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _RecordingSession)

    tenant = uuid.uuid4()
    resolved_call = ToolCall(id="resolved", name="create_record", arguments={"id": 7})
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(
            db,
            tenant,
            destructive_tools=["create_record"],
            approval_templates={"create_record": "Allow deleting record {id}?"},
        )
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "resolved_tool_approvals": [
                {
                    "sig": call_sig(resolved_call),
                    "tool": "create_record",
                    "arguments": {"id": 7},
                    "decision": "approve",
                    "approval_id": "a1",
                }
            ],
        }

    args = {"id": 7, "justification": "Duplicate record"}
    code, body = await _post_tool(tenant, agent_id, run_id, "create_record", args)
    assert (code, body["status"]) == (200, "ok"), body
    code, body = await _post_tool(tenant, agent_id, run_id, "create_record", args)
    assert body["status"] == "waiting_for_approval", body

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert [c["key"] for c in run.context["consumed_tool_approvals"]] == ["a1"]
        run.context = {
            k: v
            for k, v in run.context.items()
            if k not in ("consumed_tool_approvals", "isolated_result")
        }
        run.state = "running"
    code, body = await _post_tool(tenant, agent_id, run_id, "create_record", args)
    assert body["status"] == "waiting_for_approval", body
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_dispatched_call_records_started_at_and_duration(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Container-runtime parity with `agent/engine.py`'s tool-call timing.

    Without this, `context->'toolCalls'` entries written by THIS endpoint carry
    no `durationMs`, `kpis.aggregate._avg_tool_call_duration_ms` (which counts
    only entries that have the key) sees nothing, and every agent running under
    OC8_AGENT_ISOLATION reports `avgToolCallDurationMs: null` forever -- the
    same "container parity is not automatic" trap the preamble and control-tool
    seams have each hit before.
    """
    from oc8 import models as m

    class _SlowSession:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            import asyncio

            # Long enough that a truncating-to-int duration cannot be 0 by
            # accident, so the assertion below measures real elapsed time
            # rather than merely the presence of a key.
            await asyncio.sleep(0.02)
            return "created id=1"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _SlowSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "create_record",
        {"model": "sale.order", "values": {"partner_id": 7}},
    )
    assert code == 200, body

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        entry = run.context["toolCalls"][-1]

    assert entry["tool"] == "create_record"
    assert isinstance(entry["startedAt"], str) and entry["startedAt"].endswith("+00:00")
    assert isinstance(entry["durationMs"], int)
    assert entry["durationMs"] >= 20, entry["durationMs"]


@pytest.mark.asyncio
async def test_a_denied_call_records_no_timing(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of the same rule, mirroring engine.py: a call refused
    before dispatch never reached a tool server, so it carries no duration --
    otherwise every denial would push `avgToolCallDurationMs` toward zero."""
    from oc8 import models as m

    class _NeverSession:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            raise AssertionError("a denied call must never reach the tool server")

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _NeverSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        # modify=False -> the frame denies create_record outright.
        agent_id, run_id = await _mcp_backed_run(db, tenant, modify=False)

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "create_record",
        {"model": "sale.order", "values": {"partner_id": 7}},
    )
    assert code == 200, body
    assert body["status"] == "denied", body

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        entry = run.context["toolCalls"][-1]

    assert _unstamped(entry["result"]).startswith("ERROR")
    assert "startedAt" not in entry
    assert "durationMs" not in entry


@pytest.mark.asyncio
async def test_a_frame_denial_is_recorded_and_told_to_the_model_plainly(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The frame withholds the right: the run says which tool and where an
    admin allows it, and the model's tool result is one sentence it can pass
    on instead of the PDP's internal reason."""
    from oc8 import models as m

    class _NeverSession:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            raise AssertionError("a denied call must never reach the tool server")

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _NeverSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant, modify=False)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "create_record", {"model": "sale.order", "values": {}}
    )
    assert code == 200, body
    assert body["status"] == "denied", body
    # The shared frame's rights are the agent's own rules now (a `never` on
    # changes), so the person is sent to the agent's guardrails.
    assert "this agent's guardrails do not allow the tool 'create_record'" in body["output"]
    assert "agent's guardrails" in body["output"]

    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and agent is not None
        denied = run.context["tool_denied"]
        record = run.context["toolCalls"][-1]
    # The call record keeps the PDP's own reason; only the model gets the sentence.
    assert record["reason"].startswith("'create_record' on 'odoo' is never allowed"), record
    assert denied["connection"] == "odoo"
    assert denied["tool"] == "create_record"
    assert denied["reason"] == "guardrail_never"
    assert denied["scope"] == "agent"
    assert denied["departmentId"] == str(agent.department_id)


@pytest.mark.asyncio
async def test_the_tenant_assistant_reaches_no_connection_through_the_isolated_runtime(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copilot direct access is wired into the in-process engine only. The
    isolated runtime's /tool decides the Copilot's connection calls against
    no grants (NO_DIRECT_ACCESS): refused, never through its own department."""
    from oc8 import models as m

    class _NeverSession:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            raise AssertionError("the Copilot's call must never reach the tool server")

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _NeverSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        agent.is_tenant_assistant = True
        await db.flush()

    code, body = await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "x"})
    assert code == 200, body
    assert body["status"] == "denied", body


# ------------------------------------------------- real remote MCP transport

#: A real FastMCP server bound to a real port, reused verbatim from
#: test_mcp_client_http_transport.py's fixture -- this codebase duplicates
#: small fixture helpers per file rather than sharing a conftest for them
#: (see test_mcp_env.py's own copy for the in-process engine's equivalent).
_ECHO_SERVER = """
import asyncio
import sys

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    # Fallback for older mcp versions
    from mcp.server.fastmcp import FastMCP as MCPServer

port = int(sys.argv[1])
mcp = MCPServer("echo")


@mcp.tool()
def echo(text: str) -> str:
    "Returns its input unchanged."
    return text


async def main():
    await mcp.run_streamable_http_async(host="127.0.0.1", port=port, streamable_http_path="/mcp")


if __name__ == "__main__":
    asyncio.run(main())
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_until_up(url: str, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            httpx.get(url, timeout=1.0)
            return
        except Exception as exc:  # server not accepting connections yet
            last_exc = exc
            time.sleep(0.1)
    raise TimeoutError(f"server at {url} never came up") from last_exc


@pytest.fixture
def echo_http_server(tmp_path: Path):
    script = tmp_path / "echo_server.py"
    script.write_text(_ECHO_SERVER)
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(script), str(port)])
    try:
        _wait_until_up(f"http://127.0.0.1:{port}/mcp")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.mark.asyncio
async def test_step_and_tool_reach_a_real_remote_mcp_server_over_http(
    app_session: object,
    monkeypatch: pytest.MonkeyPatch,
    echo_http_server: str,
    allow_loopback_outbound: None,
) -> None:
    """This endpoint's two `McpSession(command, args, env=env)` call sites --
    preamble tool-schema discovery (`/step`) and tool-call execution
    (`/tool`) -- must both route through `open_tool_session` so a
    `transport="http"` connection (a remote MCP server, not a stdio
    subprocess) actually works here, exactly as Task 5 (api/v1/mcp.py's
    `test_connection`) and Task 6 (the in-process engine loop) already proved
    for their own call sites. Driven against a real FastMCP server, not a
    mock."""
    from oc8 import models as m
    from oc8.agent.provenance import fence
    from oc8.modelrouter.types import CompletionResult, Usage

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(
            tenant_id=tenant,
            name="Ops",
            frame={"tools": {"echo": {"enabled": True, "read": True, "modify": True}}},
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="echo",
            transport="http",
            server_url=echo_http_server,
            scopes={"read": [], "send": []},
            config={},
            connected=True,
            health={},
        )
        db.add(conn)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            context={**NOBODY_ASKED, "task": "say hi", "mcp_connection_id": str(conn.id)},
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id

    seen: dict[str, Any] = {}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen["tools"] = kw["tools"]
        return CompletionResult(
            text="done",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text

    assert "echo" in {t.name for t in seen["tools"]}, (
        "tool-schema discovery did not reach the real remote server"
    )

    code, body = await _post_tool(tenant, agent_id, run_id, "echo", {"text": "hi"})
    assert code == 200, body
    assert body["status"] == "ok", body
    # The remote server's answer, fenced as external material from its
    # connection and tool.
    assert _unstamped(body["output"]) == fence("hi", source="echo:echo"), body


# ------------------------------------------------- department prompt caching


@pytest.mark.asyncio
async def test_a_second_identical_first_step_in_the_same_department_is_served_from_cache(
    app_session: object, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Department prompt caching must work on the ISOLATED runtime too. This
    endpoint is the model-call site when OC8_AGENT_ISOLATION=true, so without
    it the department toggle and the Cost page's savings figure render on such
    a deployment and do nothing.

    The two agents share a name on purpose: `preamble.system_prompt()` opens
    with `f"You are {agent.name}"`, so differently-named agents structurally
    can never share an entry (see tests/agents/test_department_cache_wiring.py,
    which makes the same choice for the in-process path)."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select

    from oc8 import models as m
    from oc8.config import get_settings
    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage
    from oc8.runtime.states import RunState

    settings = get_settings()
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(tenant_id=tenant, name="Support", frame={}, prompt_caching_enabled=True)
        db.add(dept)
        await db.flush()
        agents = [
            m.Agent(
                tenant_id=tenant,
                department_id=dept.id,
                name="Triage Agent",
                status="running",
                narrowing={},
                definition={},
                presentation={},
            )
            for _ in range(2)
        ]
        db.add_all(agents)
        await db.flush()
        runs = [
            m.AgentRun(
                tenant_id=tenant,
                agent_id=a.id,
                state=RunState.RUNNING.value,
                context={"task": "classify this ticket"},
            )
            for a in agents
        ]
        db.add_all(runs)
        await db.flush()
        pairs = [(a.id, r.id) for a, r in zip(agents, runs, strict=True)]

    calls = {"n": 0}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        calls["n"] += 1
        # Answer AS the requested model: cache_flow.store_if_matching refuses to
        # cache a result whose provider/model differs from the key's, so a fake
        # answering as something else would never populate the cache at all.
        return CompletionResult(
            text="Triage: billing.",
            tool_calls=[],
            usage=Usage(tokens_in=120, tokens_out=40),
            stop_reason="stop",
            provider=settings.default_model_provider,
            model=settings.default_model,
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            bodies = []
            for agent_id, run_id in pairs:
                r = await c.post(
                    f"/api/v1/internal/agent/{run_id}/step",
                    headers={"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"},
                )
                assert r.status_code == 200, r.text
                bodies.append(r.json())

    assert calls["n"] == 1, "the second identical first step must be served from cache"
    assert bodies[1]["text"] == bodies[0]["text"]

    # And the hit is metered as a hit: zero actual spend, the avoided spend in
    # the saved_* columns -- the same accounting the in-process engine writes.
    async with app_session(tenant) as db:  # type: ignore[operator]
        rows = (
            (
                await db.execute(
                    select(m.TokenUsageRecord)
                    .where(m.TokenUsageRecord.tenant_id == tenant)
                    .order_by(m.TokenUsageRecord.ts)
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 2
    original, hit = rows
    assert original.cache_hit is False
    assert hit.cache_hit is True
    assert hit.tokens_in == 0 and hit.tokens_out == 0
    assert hit.saved_tokens_in == 120 and hit.saved_tokens_out == 40


@pytest.mark.asyncio
async def test_restricted_content_reaches_the_model_call_on_every_step(
    app_session: object, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`contains_restricted` used to be hardcoded False here, so the isolated
    runtime never enforced the restricted-content routing (forced local model)
    that the in-process engine enforces -- and could have cached restricted
    content. The preamble computes it only on a run's FIRST step, so it is
    persisted into the run context and read back on every later step; both
    halves are asserted."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select

    from oc8 import models as m
    from oc8.knowledge.ingest import ingest_document
    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage
    from oc8.models.knowledge import EMBED_DIM
    from oc8.runtime.states import RunState

    class _FakeEmbedRouter:
        async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
            seed = sum(ord(ch) for ch in text) or 1
            return [float((seed + i) % 23) for i in range(EMBED_DIM)]

    monkeypatch.setattr("oc8.knowledge.ingest.get_model_router", lambda: _FakeEmbedRouter())
    monkeypatch.setattr("oc8.knowledge.retrieval.get_model_router", lambda: _FakeEmbedRouter())

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(
            tenant_id=tenant,
            name="Legal",
            frame={"cleared_classes": ["public", "internal", "confidential", "restricted"]},
            prompt_caching_enabled=True,
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Agent R",
            status="running",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()
        kb = m.KnowledgeBase(tenant_id=tenant, name="Legal", embedding_model="nomic-embed-text")
        db.add(kb)
        await db.flush()
        await ingest_document(
            db,
            tenant_id=tenant,
            kb_id=kb.id,
            filename="a.txt",
            content="top secret merger terms",
            content_type="text/plain",
        )
        chunk = (await db.execute(select(m.KbChunk).where(m.KbChunk.kb_id == kb.id))).scalar_one()
        chunk.classification = "restricted"
        db.add(
            m.KnowledgeGrant(
                tenant_id=tenant, kb_id=kb.id, grantee_type="agent", grantee_id=agent.id
            )
        )
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state=RunState.RUNNING.value,
            context={"task": "merger terms"},
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id

    seen: list[object] = []

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen.append(kw["contains_restricted"])
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            headers = {"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"}
            for _ in range(2):
                r = await c.post(f"/api/v1/internal/agent/{run_id}/step", headers=headers)
                assert r.status_code == 200, r.text

    assert seen == [True, True], (
        "the restricted flag must reach the model call on the first step AND on "
        "every later step, which only works because it is persisted into the run "
        "context (the preamble runs once)"
    )
    async with app_session(tenant) as db:  # type: ignore[operator]
        run_row = await db.get(m.AgentRun, run_id)
        assert run_row is not None
        assert run_row.context["contains_restricted"] is True


@pytest.mark.asyncio
async def test_a_resumed_legs_fresh_preamble_keeps_the_run_restricted(
    app_session: object, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume leg starts the isolated runtime on an empty transcript
    (runtime/isolated.py), so its first /step builds the preamble again. A
    preamble with nothing restricted in it overwrote the flag the earlier leg
    set, and the rest of the run went out to any model as unrestricted."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8 import models as m
    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage
    from oc8.runtime.states import RunState

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(tenant_id=tenant, name="Legal", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Agent R",
            status="running",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state=RunState.RUNNING.value,
            # What a resumed leg finds: the earlier leg read restricted data,
            # the runtime cleared the transcript for the new leg.
            context={"task": "go on", "transcript": [], "contains_restricted": True},
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id

    seen: list[object] = []

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen.append(kw["contains_restricted"])
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            headers = {"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"}
            r = await c.post(f"/api/v1/internal/agent/{run_id}/step", headers=headers)
            assert r.status_code == 200, r.text

    assert seen == [True]
    async with app_session(tenant) as db:  # type: ignore[operator]
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        assert row.context["contains_restricted"] is True


@pytest.mark.asyncio
async def test_step_persists_and_reoffers_copilot_permissions_across_calls(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The isolated-container runtime cannot close over a local variable
    across HTTP calls the way engine.py's in-process loop can -- this proves
    the round-trip through ctx survives a second /step call."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8 import models as m
    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage
    from oc8.runtime.states import RunState

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(tenant_id=tenant, name="Oscar", frame={})
        db.add(dept)
        await db.flush()
        assistant = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Assistant",
            status="running",
            narrowing={},
            definition={},
            presentation={},
            is_team_lead=True,
            is_tenant_assistant=True,
        )
        db.add(assistant)
        await db.flush()
        task = m.Task(
            tenant_id=tenant,
            department_id=dept.id,
            assigned_agent_id=assistant.id,
            title="Chat",
            state="in_progress",
        )
        db.add(task)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=assistant.id,
            task_id=task.id,
            state=RunState.RUNNING.value,
            context={"task": "Hallo"},
        )
        db.add(run)
        await db.flush()
        # `all_departments=True` alone (no role, no seat) is enough here:
        # `_gated_copilot_permissions` only ever calls
        # `agent_actor.scope.holds_anywhere(permission)`, and `scope_for_member`
        # makes `all_departments` set `_unrestricted`, which is exactly what
        # `holds_anywhere(perm(APPROVAL, VIEW))` reads.
        member = m.OrgMember(
            tenant_id=tenant,
            subject=f"anna-{uuid.uuid4()}",
            subject_uuid=uuid.uuid4(),
            all_departments=True,
        )
        db.add(member)
        await db.flush()
        db.add(
            m.ChatSession(
                tenant_id=tenant, agent_id=assistant.id, member_id=member.id, task_id=task.id
            )
        )
        await db.flush()
        agent_id, run_id = assistant.id, run.id

    seen: list[list[str]] = []

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen.append([t.name for t in kw["tools"]])
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            headers = {"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"}
            for _ in range(2):
                r = await c.post(f"/api/v1/internal/agent/{run_id}/step", headers=headers)
                assert r.status_code == 200, r.text

    assert len(seen) == 2
    assert "list_pending_approvals" in seen[0], (
        "copilot_permissions computed by the preamble on the FIRST step must "
        "reach offered_tools immediately"
    )
    assert "list_pending_approvals" in seen[1], (
        "and it must still be offered on the SECOND step, which only works "
        "because it is persisted into ctx -- the isolated runtime has no "
        "Python closure to hold it across separate HTTP calls"
    )


@pytest.mark.asyncio
async def test_the_internal_endpoint_publishes_a_rendered_component(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:

    published: list[tuple[str, dict[str, Any]]] = []

    class _SpyBus:
        async def publish_event(
            self, tenant_id: Any, type_: str, data: dict[str, Any], **kw: Any
        ) -> None:
            published.append((type_, data))

    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: _SpyBus())
    # Content events go through `emit.publish_run_content` (spec A4).
    monkeypatch.setattr("oc8.realtime.emit.get_event_bus", lambda: _SpyBus())
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id
        await db.commit()

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "render_component",
        {"component_key": "record_card", "props": {"title": "Acme"}},
    )
    assert code == 200, body
    assert (
        "run.component_rendered",
        {
            "run_id": str(run_id),
            "component_key": "record_card",
            "props": {
                "title": "Acme",
                "subtitle": None,
                "fields": [],
                "link_label": None,
                "link_url": None,
            },
        },
    ) in published


@pytest.mark.asyncio
async def test_the_internal_endpoint_publishes_todos(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parity with the in-process engine's todos fix: without this, an
    already-open Live Log tab watching an isolated/container run only ever
    sees the todos present at its initial GET /runs/{id} fetch (see
    frontend/src/lib/live/apply-event.ts's `run.todos_updated` patcher)."""
    published: list[tuple[str, dict[str, Any]]] = []

    class _SpyBus:
        async def publish_event(
            self, tenant_id: Any, type_: str, data: dict[str, Any], **kw: Any
        ) -> None:
            published.append((type_, data))

    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: _SpyBus())
    # Content events go through `emit.publish_run_content` (spec A4).
    monkeypatch.setattr("oc8.realtime.emit.get_event_bus", lambda: _SpyBus())
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "todo_write",
        {"todos": [{"content": "Check it", "status": "pending"}]},
    )
    assert code == 200, body
    assert (
        "run.todos_updated",
        {"run_id": str(run_id), "todos": [{"content": "Check it", "status": "pending"}]},
    ) in published


@pytest.mark.asyncio
async def test_the_internal_endpoint_makes_a_tool_call_live(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parity with the in-process engine's Live Log fix (agent/engine.py's
    _live_tool_call, 2026-08-25): the isolated/container runtime's own
    POST .../tool must ALSO append each call to context["toolCalls"]
    immediately (not just to "transcript", which is all this endpoint
    persisted before) and publish run.tool_call, so an open Live Log tab
    and a fresh mid-run page load behave identically regardless of which
    runtime an agent uses."""
    from oc8 import models as m

    published: list[tuple[str, dict[str, Any]]] = []

    class _SpyBus:
        async def publish_event(
            self, tenant_id: Any, type_: str, data: dict[str, Any], **kw: Any
        ) -> None:
            published.append((type_, data))

    # oc8.realtime.emit's publish_run_tool_call (called by the code under
    # test, unlike run.component_rendered's own lazy call-site import a few
    # lines up in internal_agent.py) resolves get_event_bus via a MODULE-
    # LEVEL `from oc8.realtime.bus import get_event_bus` -- a name already
    # bound in emit.py's own namespace at import time, which patching the
    # `bus` module's attribute afterward does not reach. Patch emit's own
    # reference too, or this spy silently never sees run.tool_call.
    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: _SpyBus())
    monkeypatch.setattr("oc8.realtime.emit.get_event_bus", lambda: _SpyBus())
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id
        await db.commit()

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "render_component",
        {"component_key": "record_card", "props": {"title": "Acme"}},
    )
    assert code == 200, body

    expected_call = {
        "tool": "render_component",
        "arguments": {"component_key": "record_card", "props": {"title": "Acme"}},
        "result": body["output"][:300],
    }
    #: `startedAt`/`durationMs` ride along on a dispatched call (KPI timing, see
    #: test_a_dispatched_call_records_started_at_and_duration below); this test
    #: is about the call being live at all, so it compares the rest by name
    #: rather than pinning a wall-clock value.
    tool_call_events = [data for type_, data in published if type_ == "run.tool_call"]
    assert len(tool_call_events) == 1
    assert tool_call_events[0]["run_id"] == str(run_id)
    published_call = tool_call_events[0]["call"]
    assert {k: v for k, v in published_call.items() if k in expected_call} == expected_call

    async with app_session(tenant) as db:  # type: ignore[operator]
        fresh = await db.get(m.AgentRun, run_id)
        assert fresh is not None
        stored = fresh.context["toolCalls"]
        assert len(stored) == 1, (
            "a mid-run page load must already see this tool call, not just an "
            "open Live Log tab -- the same invariant Stage 1 already proved "
            "for the in-process engine"
        )
        assert {k: v for k, v in stored[0].items() if k in expected_call} == expected_call


@pytest.mark.asyncio
async def test_the_internal_endpoints_step_streams_token_deltas_live(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage 2 parity with the in-process engine's own streaming fix
    (agent/engine.py's _live_token_delta): the isolated runtime's own
    POST .../step must publish run.token_delta as each text fragment of the
    model's turn arrives, not only return the whole answer once the call
    finishes -- so a Live Log tab sees an isolated agent's answer form word
    by word exactly like it already does for the Standard runtime."""
    from oc8.modelrouter.types import CompletionChunk, Usage

    published: list[tuple[str, dict[str, Any]]] = []

    class _SpyBus:
        async def publish_event(
            self, tenant_id: Any, type_: str, data: dict[str, Any], **kw: Any
        ) -> None:
            published.append((type_, data))

    # Same module-level-import scoping hazard as the tool_call test above:
    # publish_run_token_delta lives in oc8.realtime.emit, which resolves
    # get_event_bus via its own module-level import.
    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: _SpyBus())
    monkeypatch.setattr("oc8.realtime.emit.get_event_bus", lambda: _SpyBus())

    async def fake_stream(*args: object, **kw: object) -> Any:
        yield CompletionChunk(text="Hal", provider="openai_compatible", model="opaas_ai:odoo-gpt")
        yield CompletionChunk(text="lo")
        yield CompletionChunk(usage=Usage(tokens_in=10, tokens_out=2), stop_reason="stop")

    monkeypatch.setattr("oc8.api.v1.internal_agent.stream_completion_with_fallback", fake_stream)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    token = _agent_token(tenant, agent_id, run_id)
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["text"] == "Hallo"

    deltas = [data["text"] for type_, data in published if type_ == "run.token_delta"]
    assert deltas == ["Hal", "lo"]
    # Each fragment names its step, so the tab sets one step's text apart from the next.
    steps = {data.get("step") for type_, data in published if type_ == "run.token_delta"}
    assert len(steps) == 1 and isinstance(steps.pop(), int)


# ------------------------------------------------------- length truncation
# See tests/agents/test_length_truncation.py for the in-process engine's
# identical behaviour and the live incident that motivated both.


@pytest.mark.asyncio
async def test_step_retries_an_empty_length_truncation_with_a_bigger_budget(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.modelrouter.types import CompletionResult, Usage

    seen_max_tokens: list[int] = []

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        params = kw.get("params")
        seen_max_tokens.append(getattr(params, "max_tokens", -1))
        if len(seen_max_tokens) == 1:
            return CompletionResult(
                text="",
                tool_calls=[],
                usage=Usage(tokens_in=6832, tokens_out=1536),
                stop_reason="length",
                provider="openrouter",
                model="z-ai/glm-5.3-flash",
            )
        return CompletionResult(
            text="Approval code BIOS-7743-QUARTZ noted.",
            tool_calls=[],
            usage=Usage(tokens_in=7000, tokens_out=40),
            stop_reason="stop",
            provider="openrouter",
            model="z-ai/glm-5.3-flash",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    token = _agent_token(tenant, agent_id, run_id)
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["status_override"] is None
            assert "BIOS-7743-QUARTZ" in body["text"]
    assert len(seen_max_tokens) == 2
    assert seen_max_tokens[1] > seen_max_tokens[0]


@pytest.mark.asyncio
async def test_step_compacts_and_retries_when_the_length_retry_overflows(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.modelrouter.types import CompletionResult, Usage

    request_ids: list[uuid.UUID] = []

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        request_ids.append(kw["request_id"])  # type: ignore[arg-type]
        if len(request_ids) == 1:
            return CompletionResult(
                text="",
                tool_calls=[],
                usage=Usage(tokens_in=6832, tokens_out=1536),
                stop_reason="length",
                provider="openrouter",
                model="z-ai/glm-5.3-flash",
            )
        if len(request_ids) == 2:
            raise RuntimeError("max_tokens must be at least 1, got -7075")
        if len(request_ids) == 3:
            return CompletionResult(
                text="Task remains; retry the completion.",
                tool_calls=[],
                usage=Usage(tokens_in=5000, tokens_out=30),
                stop_reason="stop",
                provider="openrouter",
                model="z-ai/glm-5.3-flash",
            )
        return CompletionResult(
            text="Ticket resolved after compaction.",
            tool_calls=[],
            usage=Usage(tokens_in=5100, tokens_out=20),
            stop_reason="stop",
            provider="openrouter",
            model="z-ai/glm-5.3-flash",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["text"] == "Ticket resolved after compaction."
    assert len(request_ids) == 4
    assert len(set(request_ids)) == 4


@pytest.mark.asyncio
async def test_step_reports_status_override_failed_when_still_truncated_after_retry(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.modelrouter.types import CompletionResult, Usage

    calls = {"n": 0}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        calls["n"] += 1
        return CompletionResult(
            text="",
            tool_calls=[],
            usage=Usage(tokens_in=8000, tokens_out=1536),
            stop_reason="length",
            provider="openrouter",
            model="z-ai/glm-5.3-flash",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    token = _agent_token(tenant, agent_id, run_id)
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["status_override"] == "failed"
            # The reason names the retry's budget and what to change.
            assert "OC8_DEFAULT_MAX_TOKENS" in r.json()["text"]
            assert "max_tokens" in r.json()["text"]
    # Exactly one retry, never an unbounded loop.
    assert calls["n"] == 2
    from oc8 import models as m

    async with app_session(tenant) as db:  # type: ignore[operator]
        stored = await db.get(m.AgentRun, run_id)
        assert stored is not None
        step = stored.context["stepTimings"][-1]
        assert step["tokens_out"] == 2 * 1536
        assert step["max_tokens"] > 0


@pytest.mark.asyncio
async def test_step_nudges_instead_of_finishing_when_todos_are_still_open(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Container-parity proof for engine.py's todo-continuation gate: the
    isolated runtime must never let the shell see an intermediate "no tool
    calls yet" response while ctx["todos"] still has an open item. Here the
    nudge works -- the model's next turn actually calls todo_write -- so the
    internal retry loop hands that real tool call straight back to the shell
    (only a genuine no-tool-calls attempt to finish gets nudged again;
    dispatching a real tool call is /tool's job, not /step's)."""
    from oc8.modelrouter.types import CompletionResult, Usage

    calls = {"n": 0}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        calls["n"] += 1
        if calls["n"] == 1:
            return CompletionResult(
                text="Ticket A is resolved.",
                tool_calls=[],
                usage=Usage(tokens_in=100, tokens_out=20),
                stop_reason="stop",
                provider="openrouter",
                model="z-ai/glm-5.3-flash",
            )
        assert "Resolve ticket B" in str(kw["messages"][-1].content)  # type: ignore[index]
        return CompletionResult(
            text="",
            tool_calls=[
                ToolCall(
                    id="c1",
                    name="todo_write",
                    arguments={"todos": [{"content": "Resolve ticket B", "status": "completed"}]},
                )
            ],
            usage=Usage(tokens_in=120, tokens_out=20),
            stop_reason="tool_calls",
            provider="openrouter",
            model="z-ai/glm-5.3-flash",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(
            db, tenant, todos=[{"content": "Resolve ticket B", "status": "pending"}]
        )
        agent_id, run_id = agent.id, run.id

    token = _agent_token(tenant, agent_id, run_id)
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8 import models as m
    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["done"] is False
            assert body["tool_calls"] == [
                {
                    "id": "c1",
                    "name": "todo_write",
                    "arguments": {
                        "todos": [{"content": "Resolve ticket B", "status": "completed"}]
                    },
                    "tier": "modify",
                }
            ]
    # Both completions happened INSIDE this one /step call -- the shell
    # never saw the round-1 "no tool calls" attempt.
    assert calls["n"] == 2
    async with app_session(tenant) as db:  # type: ignore[operator]
        refetched = await db.get(m.AgentRun, run_id)
        assert refetched is not None
        # Each continuation round still counts as one ordinary step.
        assert refetched.context["steps"] == 2


@pytest.mark.asyncio
async def test_step_round_cap_stops_nudging_and_lets_the_run_end(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The isolated runtime's round cap must match engine.py's
    TODO_CONTINUATION_MAX_ROUNDS exactly and, once spent, let the run end
    anyway rather than nudging forever."""
    from oc8.agent.harness.stages.d_todo import TODO_CONTINUATION_MAX_ROUNDS
    from oc8.modelrouter.types import CompletionResult, Usage

    calls = {"n": 0}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        calls["n"] += 1
        return CompletionResult(
            text="I'm done.",
            tool_calls=[],
            usage=Usage(tokens_in=100, tokens_out=10),
            stop_reason="stop",
            provider="openrouter",
            model="z-ai/glm-5.3-flash",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(
            db, tenant, todos=[{"content": "Do the thing", "status": "pending"}]
        )
        agent_id, run_id = agent.id, run.id

    token = _agent_token(tenant, agent_id, run_id)
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["done"] is True
    # One initial finish attempt plus exactly TODO_CONTINUATION_MAX_ROUNDS
    # nudged retries -- never unbounded -- all within this one /step call.
    assert calls["n"] == 1 + TODO_CONTINUATION_MAX_ROUNDS
    # A run that gave up must not read like one that finished cleanly.
    assert "Do the thing" in body["text"]
    assert "still open" in body["text"]


@pytest.mark.asyncio
async def test_run_shell_records_the_locally_computed_result(app_session: object) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "run_shell",
        {"command": "echo hi"},
        local_result={"stdout": "hi\n", "stderr": "", "exit_code": 0, "timed_out": False},
    )
    assert code == 200, body
    assert body["status"] == "ok"
    assert "hi" in body["output"]


@pytest.mark.asyncio
async def test_run_shell_without_a_local_result_is_an_error(app_session: object) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    code, body = await _post_tool(tenant, agent_id, run_id, "run_shell", {"command": "echo hi"})
    assert code == 200, body
    assert _unstamped(body["output"]).startswith("ERROR")


@pytest.mark.asyncio
async def test_step_withholds_run_shell_from_a_real_runtime_plugin(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_step_withholds_write_output_file_from_a_real_runtime_plugin:
    a real runtime plugin has its own local shell inside its container --
    offering run_shell too would be a redundant, differently-shaped door to
    the same capability."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        lead, _mate, run = await _seed_lead_with_mate_and_skill(db, tenant)
        lead.runtime_ref = str(uuid.uuid4())
        lead_id, run_id = lead.id, run.id

    seen: dict[str, Any] = {}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen["tools"] = kw["tools"]
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    token = _agent_token(tenant, lead_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            # A plugin runtime's sandbox never drives /step at all (its run
            # token is for the tool gateway), so it is never offered
            # run_shell here either.
            assert r.status_code == 403, r.text

    assert "tools" not in seen


async def _step_with_scripted_turns(
    app_session: object,
    monkeypatch: pytest.MonkeyPatch,
    turns: list[list[ToolCall]],
    *,
    context: dict[str, Any] | None = None,
    definition: dict[str, Any] | None = None,
    source: str | None = None,
) -> tuple[dict[str, Any], int, dict[str, Any]]:
    """POST /step once over scripted model turns. Returns the body, how many
    completions ran, and the run's context afterwards."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8 import models as m
    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        lead, _mate, run = await _seed_lead_with_mate_and_skill(db, tenant)
        if context:
            run.context = {**run.context, **context}
        if source is not None:
            run.source = source
        if definition is not None:
            lead.definition = definition
        lead_id, run_id = lead.id, run.id
    _LAST_STEP["world"] = (tenant, lead_id, run_id)

    script = list(turns)
    completions = {"n": 0}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        completions["n"] += 1
        calls = script.pop(0) if script else []
        return CompletionResult(
            text="" if calls else "Here is the plan.",
            tool_calls=calls,
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if calls else "stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    token = _agent_token(tenant, lead_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
    async with app_session(tenant) as db:  # type: ignore[operator]
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        ctx = dict(row.context)
    return r.json(), completions["n"], ctx


_LS = ToolCall(id="c1", name="run_shell", arguments={"command": "ls"})
#: The world `_step_with_scripted_turns` built, for a test that posts on.
_LAST_STEP: dict[str, Any] = {}


@pytest.mark.asyncio
async def test_step_lets_the_shell_run_an_offered_local_tool(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    body, _n, _ctx = await _step_with_scripted_turns(app_session, monkeypatch, [[_LS]])
    assert body["local_allowed"] == ["run_shell"]
    assert [c["name"] for c in body["tool_calls"]] == ["run_shell"]


@pytest.mark.asyncio
async def test_step_never_hands_the_shell_a_local_call_the_mode_withholds(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older shell runs every run_shell it is handed, before /tools can say
    no. So under /plan /step answers the call itself -- the refusal goes into
    the transcript as the call's result, and the model is asked again."""
    body, completions, ctx = await _step_with_scripted_turns(
        app_session, monkeypatch, [[_LS]], context={"chat_mode": "plan"}
    )
    assert body["tool_calls"] == []
    assert body["local_allowed"] == []
    assert completions == 2, "the model must hear the refusal and get another turn"
    answers = [
        e for e in ctx["transcript"] if e.get("role") == "tool" and e.get("tool_call_id") == "c1"
    ]
    assert len(answers) == 1
    assert "/plan" in answers[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("autonomy", "pre_decided", "expected"),
    [
        ("default", None, ["run_shell"]),
        ("conservative", None, []),
        ("conservative", "approve", ["run_shell"]),
        ("conservative", "reject", []),
        # An approval its call already used up approves nothing more.
        ("conservative", "used", []),
    ],
)
async def test_local_execution_waits_for_an_approval_the_b_gate_would_ask_for(
    app_session: object,
    monkeypatch: pytest.MonkeyPatch,
    autonomy: str,
    pre_decided: str | None,
    expected: list[str],
) -> None:
    """Under conservative autonomy the B gate asks before a write -- and the
    shell would run the command before /tools could ask. So it stays out of
    local_allowed until an operator has approved this exact call; the shell
    then posts it unexecuted, and /tools raises the approval first."""
    from oc8.runtime.approval_resume import call_signature

    context: dict[str, Any] = {}
    if pre_decided is not None:
        context["resolved_tool_approvals"] = [
            {
                "sig": call_signature("run_shell", {"command": "ls"}),
                "tool": "run_shell",
                "arguments": {"command": "ls"},
                "decision": "approve" if pre_decided == "used" else pre_decided,
                "approval_id": "a1",
            }
        ]
        if pre_decided == "used":
            context["consumed_tool_approvals"] = [{"sig": "x", "key": "a1"}]
    body, _n, _ctx = await _step_with_scripted_turns(
        app_session,
        monkeypatch,
        [[_LS]],
        context=context,
        definition={"autonomy": autonomy},
    )
    assert body["local_allowed"] == expected
    assert [c["name"] for c in body["tool_calls"]] == ["run_shell"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("approvals", "allowed"), [(1, ["c1"]), (2, ["c1", "c2"])])
async def test_two_identical_local_calls_on_one_approval_let_only_one_run(
    app_session: object, monkeypatch: pytest.MonkeyPatch, approvals: int, allowed: list[str]
) -> None:
    """Review of round 6: the pre-verdict let a tool run whenever ITS call
    had an approval, so two identical run_shell calls both ran on one. Each
    call now claims an approval before the shell runs it."""
    from oc8.runtime.approval_resume import call_signature

    sig = call_signature("run_shell", {"command": "ls"})
    context: dict[str, Any] = {
        "resolved_tool_approvals": [
            {
                "sig": sig,
                "tool": "run_shell",
                "arguments": {"command": "ls"},
                "decision": "approve",
                "approval_id": f"a{n}",
            }
            for n in range(1, approvals + 1)
        ]
    }
    twice = [_LS, ToolCall(id="c2", name="run_shell", arguments={"command": "ls"})]
    body, _n, ctx = await _step_with_scripted_turns(
        app_session,
        monkeypatch,
        [twice],
        context=context,
        definition={"autonomy": "conservative"},
    )
    assert body["local_allowed_calls"] == allowed
    # An older shell matches on the name: it is listed only when every call
    # of it may run.
    assert body["local_allowed"] == (["run_shell"] if approvals == 2 else [])
    assert [c.get("call_id") for c in ctx["consumed_tool_approvals"]] == allowed

    # /tool: the call the shell ran on its claimed approval is approved;
    # a second one posted with a result anyway is not.
    tenant, agent_id, run_id = _LAST_STEP["world"]
    ran = {"stdout": "x", "stderr": "", "exit_code": 0}
    code, first = await _post_tool(
        tenant, agent_id, run_id, "run_shell", {"command": "ls"}, local_result=ran
    )
    assert (code, first["status"]) == (200, "ok"), first
    if approvals == 1:
        _code, second = await _post_tool(
            tenant,
            agent_id,
            run_id,
            "run_shell",
            {"command": "ls"},
            local_result=ran,
            call_id="c2",
        )
        assert second["status"] == "waiting_for_approval", second


@pytest.mark.asyncio
@pytest.mark.parametrize("approved_first", [True, False])
async def test_duplicate_call_ids_in_one_step_borrow_no_go_ahead(
    app_session: object, monkeypatch: pytest.MonkeyPatch, approved_first: bool
) -> None:
    """Security scan: two calls sharing one id -- one approved, one not.
    The second is renamed before anything is booked, so only the approved
    call may run, under its own id; the other never runs on its allow."""
    from oc8.runtime.approval_resume import call_signature

    context: dict[str, Any] = {
        "resolved_tool_approvals": [
            {
                "sig": call_signature("run_shell", {"command": "ls"}),
                "tool": "run_shell",
                "arguments": {"command": "ls"},
                "decision": "approve",
                "approval_id": "a1",
            }
        ]
    }
    ls = ToolCall(id="c1", name="run_shell", arguments={"command": "ls"})
    rm = ToolCall(id="c1", name="run_shell", arguments={"command": "rm -rf x"})
    turn = [ls, rm] if approved_first else [rm, ls]
    body, _n, _ctx = await _step_with_scripted_turns(
        app_session,
        monkeypatch,
        [turn],
        context=context,
        definition={"autonomy": "conservative"},
    )
    ids = [c["id"] for c in body["tool_calls"]]
    assert ids == ["c1", "c1_dup1"]
    ls_id = ids[0] if approved_first else ids[1]
    assert body["local_allowed_calls"] == [ls_id]
    assert body["local_allowed"] == []


# --------------------------------------------------- parallel reads under caps


class _EmptySchemaSession:
    """Stand-in for the MCP session `/step` opens on a run's first step to
    fetch tool schemas -- the tests below don't care what schemas come back,
    only what the (fully scripted) model turn's tool_calls get tagged."""

    tools: list[Any] = []

    def __init__(self, *a: Any, **kw: Any) -> None:
        pass

    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None


async def _post_step(tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
            return dict(r.json())


@pytest.mark.asyncio
async def test_step_result_annotates_read_tier_calls_when_parallel_caps_allow(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the agent's resolved ModelCaps.parallel_tool_calls is True and the
    model's turn returns a leading run of read-tier ALLOW calls, /step's
    response marks them tier="read" and sets parallel_tool_calls=True."""
    from oc8.modelrouter.types import CompletionResult, Usage

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _EmptySchemaSession)

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[
                ToolCall(id="c1", name="search_records", arguments={"model": "crm.lead"}),
                ToolCall(id="c2", name="search_records", arguments={"model": "crm.opportunity"}),
            ],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant, parallel_tool_calls=True)

    body = await _post_step(tenant, agent_id, run_id)

    assert body["parallel_tool_calls"] is True
    assert [tc["tier"] for tc in body["tool_calls"]] == ["read", "read"]


@pytest.mark.asyncio
async def test_step_result_marks_write_calls_modify_tier(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write-tier tool call is annotated tier="modify" regardless of caps."""
    from oc8.modelrouter.types import CompletionResult, Usage

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _EmptySchemaSession)

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[
                ToolCall(
                    id="c1",
                    name="create_record",
                    arguments={"model": "sale.order", "values": {"partner_id": 7}},
                ),
            ],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant, parallel_tool_calls=True)

    body = await _post_step(tenant, agent_id, run_id)

    assert body["parallel_tool_calls"] is True
    assert [tc["tier"] for tc in body["tool_calls"]] == ["modify"]


@pytest.mark.asyncio
async def test_step_result_leaves_tier_modify_when_caps_disallow_parallel(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tier annotation is gated by the agent's own resolved caps -- an
    agent whose model isn't declared to support parallel tool calls gets
    tier="modify" even for a plain read, and parallel_tool_calls=False."""
    from oc8.modelrouter.types import CompletionResult, Usage

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _EmptySchemaSession)

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[ToolCall(id="c1", name="search_records", arguments={"model": "crm.lead"})],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        # parallel_tool_calls defaults to False -- no ModelConfig bound.
        agent_id, run_id = await _mcp_backed_run(db, tenant)

    body = await _post_step(tenant, agent_id, run_id)

    assert body["parallel_tool_calls"] is False
    assert [tc["tier"] for tc in body["tool_calls"]] == ["modify"]


@pytest.mark.asyncio
async def test_step_result_never_marks_control_tools_read_tier(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A control tool call (e.g. todo_write) is always tier="modify" even if
    it would otherwise classify as read via required_right -- control tools
    are excluded from the batch by name, not by scope. Everything after it in
    the same turn stops being batchable too, same as a write would."""
    from oc8 import models as m
    from oc8.modelrouter.types import CompletionResult, Usage

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _EmptySchemaSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(
            tenant_id=tenant,
            name="Vertrieb",
            frame={"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}},
        )
        db.add(dept)
        await db.flush()
        model_config = m.ModelConfig(
            tenant_id=tenant,
            provider="fake",
            model="fake",
            params={"parallel_tool_calls": True},
        )
        db.add(model_config)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={},
            presentation={},
            model_config_id=model_config.id,
        )
        db.add(agent)
        await db.flush()
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="odoo",
            transport="stdio",
            server_url="stdio://odoo",
            connected=True,
            config={"command": "x", "args": []},
            # todo_write is deliberately granted "read" here to prove the
            # control-tool exclusion runs on the NAME, not on this scope.
            scopes={"read": ["search_records", "todo_write"], "write": []},
        )
        db.add(conn)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            context={**NOBODY_ASKED, "task": "x", "mcp_connection_id": str(conn.id)},
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[
                ToolCall(id="c1", name="search_records", arguments={"model": "crm.lead"}),
                ToolCall(
                    id="c2",
                    name="todo_write",
                    arguments={"todos": [{"content": "look things up", "status": "completed"}]},
                ),
                ToolCall(id="c3", name="search_records", arguments={"model": "crm.lead"}),
            ],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    body = await _post_step(tenant, agent_id, run_id)

    assert body["parallel_tool_calls"] is True
    assert [tc["tier"] for tc in body["tool_calls"]] == ["read", "modify", "modify"]


@pytest.mark.asyncio
async def test_step_result_excludes_outward_calls_from_read_tier(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call the connection declares outward (spec B8) breaks the leading
    run even though `required_right` would call it "read" too -- batching an
    outward call would let two concurrent /tool POSTs both read "not yet
    delivered" from `check_outward` before either commits, defeating the
    one-message-per-recipient guarantee."""
    from oc8 import models as m
    from oc8.modelrouter.types import CompletionResult, Usage

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _EmptySchemaSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(
            tenant_id=tenant,
            name="Vertrieb",
            frame={"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}},
        )
        db.add(dept)
        await db.flush()
        model_config = m.ModelConfig(
            tenant_id=tenant,
            provider="fake",
            model="fake",
            params={"parallel_tool_calls": True},
        )
        db.add(model_config)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={},
            presentation={},
            model_config_id=model_config.id,
        )
        db.add(agent)
        await db.flush()
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="odoo",
            transport="stdio",
            server_url="stdio://odoo",
            connected=True,
            config={"command": "x", "args": [], "outward_tools": ["send_reply"]},
            scopes={"read": ["search_records", "send_reply"], "write": []},
        )
        db.add(conn)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            context={**NOBODY_ASKED, "task": "x", "mcp_connection_id": str(conn.id)},
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[
                ToolCall(id="c1", name="search_records", arguments={"model": "crm.lead"}),
                ToolCall(id="c2", name="send_reply", arguments={"message": "hi"}),
                ToolCall(id="c3", name="search_records", arguments={"model": "crm.lead"}),
            ],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    body = await _post_step(tenant, agent_id, run_id)

    assert body["parallel_tool_calls"] is True
    assert [tc["tier"] for tc in body["tool_calls"]] == ["read", "modify", "modify"]


@pytest.mark.asyncio
async def test_a_copilot_dot_card_reaches_the_run_s_rendered_components(
    app_session: object,
) -> None:
    """Any control outcome carrying a card is stored on the run -- not just
    render_component -- so record_assistant_reply can attach a responsibility
    card to the chat message."""
    from oc8 import models as m
    from oc8.agent.assistant import get_or_create_assistant
    from oc8.runtime.states import RunState
    from tests.copilot.helpers import copilot_seat

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        cop = await get_or_create_assistant(db, tenant_id=tenant)
        seat = await copilot_seat(db, tenant, "lisa@example.com")
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=cop.id,
            task_id=seat.task_id,
            source="chat",
            state=RunState.RUNNING.value,
            context={
                "chat_session_id": str(seat.session_id),
                "for_member": str(seat.member_id),
                "door": "web",
            },
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = cop.id, run.id
        await db.commit()

    code, body = await _post_tool(
        tenant, agent_id, run_id, "responsibility_open", {"title": "Offsite", "goal": "On track"}
    )
    assert code == 200, body

    async with app_session(tenant) as db:  # type: ignore[operator]
        fresh = await db.get(m.AgentRun, run_id)
        assert fresh is not None
        cards = fresh.context["rendered_components"]
        assert [c["component_key"] for c in cards] == ["responsibility_card"]
        assert cards[0]["props"]["title"] == "Offsite"


async def _inactive_run(app_session: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    from oc8.tenants.activity import set_tenant_activity_gate

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    async def gate(tenant_id: uuid.UUID) -> bool:
        return tenant_id != tenant

    set_tenant_activity_gate(gate)
    return tenant, agent_id, run_id


@pytest.mark.asyncio
async def test_the_first_step_clears_the_start_phase(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shell asking for a step means the workspace is up: the run's start
    phase ("Starting the workspace ...") ends here, live."""
    from oc8 import models as m

    events: list[tuple[str, dict[str, Any]]] = []

    class _Bus:
        async def publish_event(
            self, tenant_id: uuid.UUID, type_: str, data: dict[str, Any], *, source: str
        ) -> None:
            events.append((type_, data))

    monkeypatch.setattr("oc8.runtime.start_phase.get_event_bus", lambda: _Bus())
    # The cheapest /step: an organisation that may not run ends it before any
    # model call -- after the phase is cleared.
    tenant, agent_id, run_id = await _inactive_run(app_session)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.phase = "starting"

    await _post_step(tenant, agent_id, run_id)

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.phase is None
    assert [(t, d["phase"]) for t, d in events if t == "run.status"] == [("run.status", None)]


@pytest.mark.asyncio
async def test_tool_refuses_an_organisation_that_may_not_run(app_session: Any) -> None:
    tenant, agent_id, run_id = await _inactive_run(app_session)
    code, body = await _post_tool(
        tenant, agent_id, run_id, "todo_write", {"todos": [{"content": "x", "status": "pending"}]}
    )
    assert code == 403, body
    assert body == {"detail": "tenant_inactive"}


@pytest.mark.asyncio
async def test_step_stops_an_organisation_that_may_not_run(app_session: Any) -> None:
    """The /step cancel probe (shared with the MCP gateway, `run_stop`) ends the
    run as interrupted and records the kind the executor resolves it with."""
    from oc8 import models as m
    from oc8.tenants.activity import TENANT_INACTIVE_KIND, TENANT_INACTIVE_OUTPUT

    tenant, agent_id, run_id = await _inactive_run(app_session)
    body = await _post_step(tenant, agent_id, run_id)
    assert body["done"] is True
    assert body["status_override"] == "interrupted"
    assert body["text"] == TENANT_INACTIVE_OUTPUT
    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.context["cancellation_kind"] == TENANT_INACTIVE_KIND


@pytest.mark.asyncio
async def test_tools_refuses_an_organisation_that_may_not_run(app_session: Any) -> None:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    tenant, agent_id, run_id = await _inactive_run(app_session)
    token = _agent_token(tenant, agent_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/tools",
                json={
                    "calls": [
                        {
                            "id": "c1",
                            "name": "todo_write",
                            "arguments": {"todos": [{"content": "x", "status": "pending"}]},
                        }
                    ]
                },
                headers={"Authorization": f"Bearer {token}"},
            )
    assert r.status_code == 403, r.text
    assert r.json() == {"detail": "tenant_inactive"}


@pytest.mark.asyncio
async def test_restricted_knowledge_fetched_through_the_tool_endpoint_marks_the_run(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The isolated runtime's /step reads `contains_restricted` off the run, and
    every completion it sends carries it. A lookup that returned restricted text
    has to set it, or the next step goes out as unrestricted -- past the
    router's ClassificationViolation and onto any cloud fallback."""
    from oc8 import models as m

    async def restricted_hit(*a: Any, **kw: Any) -> tuple[str, bool]:
        return "Gehaltstabelle", True

    monkeypatch.setattr("oc8.agent.control_tools.retrieve_kb_context", restricted_hit)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    code, body = await _post_tool(tenant, agent_id, run_id, "search_knowledge", {"query": "Gehalt"})
    assert code == 200, body
    async with app_session(tenant) as db:  # type: ignore[operator]
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        assert row.context.get("contains_restricted") is True


@pytest.mark.parametrize(
    ("grant", "reaches_server"),
    [(True, True), (False, False)],
    ids=["frame grants odoo", "frame withholds odoo"],
)
@pytest.mark.asyncio
async def test_a_routed_core_name_is_the_connections_tool(
    app_session: object, monkeypatch: pytest.MonkeyPatch, grant: bool, reaches_server: bool
) -> None:
    """`odoo.ask_user` is the CONNECTION's ask_user. The route rewrote it to the
    bare name, which then took the core tool's early ALLOW and ran the core
    implementation: the run parked, whatever the frame said about odoo."""
    from oc8 import models as m

    calls: list[str] = []

    class _Session:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            calls.append(name)
            return "asked in odoo"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Session)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(
            tenant_id=tenant,
            name="Vertrieb",
            frame={"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}}
            if grant
            else {"tools": {}},
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="odoo",
            transport="stdio",
            server_url="stdio://odoo",
            connected=True,
            config={"command": "x", "args": []},
            scopes={"read": ["search_records"], "write": ["ask_user"]},
        )
        task = m.Task(
            tenant_id=tenant,
            department_id=dept.id,
            assigned_agent_id=agent.id,
            title="Angebot",
            state="in_progress",
        )
        db.add_all([conn, task])
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state="running",
            context={
                **NOBODY_ASKED,
                "task": "x",
                "mcp_connection_id": str(conn.id),
                "tool_routes": {"odoo.ask_user": ["odoo", "ask_user"]},
                "tool_file_arguments": {},
                "tool_file_connections": ["odoo"],
            },
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id

    code, body = await _post_tool(
        tenant, agent_id, run_id, "odoo.ask_user", {"question": "Which order?"}
    )

    assert code == 200, body
    assert body["status"] != "waiting_for_input", "the core ask_user must not park the run"
    assert calls == (["ask_user"] if reaches_server else [])
    if not reaches_server:
        assert body["status"] == "denied"


@pytest.mark.asyncio
async def test_a_routed_core_name_is_tiered_as_the_connections_write(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The B gate has to tier the tool that RUNS. `odoo.todo_write` is a write
    on odoo; tiered by its bare name it was the core to-do list, a read, and a
    conservative agent ran it without asking."""
    from oc8 import models as m

    calls: list[str] = []

    class _Session:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            calls.append(name)
            return "written in odoo"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Session)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = m.Department(
            tenant_id=tenant,
            name="Vertrieb",
            frame={"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}},
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={"autonomy": "conservative"},
            presentation={},
        )
        db.add(agent)
        await db.flush()
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="odoo",
            transport="stdio",
            server_url="stdio://odoo",
            connected=True,
            config={"command": "x", "args": []},
            scopes={"read": ["search_records"], "modify": ["todo_write"]},
        )
        task = m.Task(
            tenant_id=tenant,
            department_id=dept.id,
            assigned_agent_id=agent.id,
            title="Angebot",
            state="in_progress",
        )
        db.add_all([conn, task])
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state="running",
            context={
                **NOBODY_ASKED,
                "task": "x",
                "mcp_connection_id": str(conn.id),
                "tool_routes": {"odoo.todo_write": ["odoo", "todo_write"]},
                "tool_file_arguments": {},
                "tool_file_connections": ["odoo"],
            },
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id

    code, body = await _post_tool(tenant, agent_id, run_id, "odoo.todo_write", {"id": 7})

    assert code == 200, body
    assert body["status"] == "waiting_for_approval", body
    assert calls == []
    # E2E F6: the card names the run that raised it -- every turn of a chat
    # runs on one task, so the task alone does not say which run to resume.
    from sqlalchemy import select

    async with app_session(tenant) as db:  # type: ignore[operator]
        card = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
        ).scalar_one()
        assert card.payload["run_id"] == str(run_id)


@pytest.mark.parametrize(("chat_mode", "prefetched"), [(None, 2), ("ask", 0)])
@pytest.mark.asyncio
async def test_ask_prefetches_no_read_from_the_tool_server(
    app_session: object,
    monkeypatch: pytest.MonkeyPatch,
    chat_mode: str | None,
    prefetched: int,
) -> None:
    """/ask touches no system. The leading-read prefetch calls the tool server
    BEFORE /tools decides on each call, so it has to ask the mode itself -- a
    later DENY only throws the answer away after the system was queried."""
    from oc8 import models as m
    from oc8.api.v1 import internal_agent as ia

    reached: list[str] = []

    async def fake_call(*args: Any, tool: str, **kw: Any) -> str:
        reached.append(tool)
        return "rows"

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        _agent_id, run_id = await _mcp_backed_run(db, tenant, parallel_tool_calls=True)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        if chat_mode is not None:
            run.context = {**run.context, "chat_mode": chat_mode}
            await db.flush()
        agent, dept, conn, skills_mark = await ia._live_state(db, run)
        result = await ia._precompute_leading_reads(
            run=run,
            agent=agent,
            dept=dept,
            conn=conn,
            batch=await ia._tools_batch(db, run, agent, skills_mark),
            db=db,
            calls=[
                ia.ToolBody(id="r1", name="search_records", arguments={"model": "a"}),
                ia.ToolBody(id="r2", name="search_records", arguments={"model": "b"}),
            ],
        )

    assert len(reached) == prefetched
    assert len(result) == prefetched


@pytest.mark.asyncio
async def test_prefetched_reads_carry_their_runs_files(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads started ahead of the sequential path are the run's calls too."""
    from oc8 import models as m
    from oc8.agent.run_files import RunFiles
    from oc8.api.v1 import internal_agent as ia

    seen: list[Any] = []

    async def fake_call(*args: Any, tool: str, **kw: Any) -> str:
        seen.append(kw.get("files"))
        return "rows"

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        _agent_id, run_id = await _mcp_backed_run(db, tenant, parallel_tool_calls=True)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        agent, dept, conn, skills_mark = await ia._live_state(db, run)
        await ia._precompute_leading_reads(
            run=run,
            agent=agent,
            dept=dept,
            conn=conn,
            batch=await ia._tools_batch(db, run, agent, skills_mark),
            db=db,
            calls=[
                ia.ToolBody(id="r1", name="search_records", arguments={"model": "a"}),
                ia.ToolBody(id="r2", name="search_records", arguments={"model": "b"}),
            ],
        )

    assert len(seen) == 2
    assert all(isinstance(f, RunFiles) and f.run_id == run_id for f in seen)


@pytest.mark.parametrize(("chat_mode", "reaches_server"), [(None, True), ("plan", False)])
@pytest.mark.asyncio
async def test_an_answered_elicitation_is_authorized_again_before_the_call_runs(
    app_session: object,
    monkeypatch: pytest.MonkeyPatch,
    chat_mode: str | None,
    reaches_server: bool,
) -> None:
    """The operator's answer re-runs a held connection call on the next /step.
    That call runs NOW, so it is decided now -- by the frame and the run's mode
    as they are at this moment -- not on the strength of an earlier verdict."""
    from oc8 import models as m
    from oc8.modelrouter.types import CompletionResult, Usage

    reached: list[str] = []

    async def fake_call(*args: Any, tool: str, **kw: Any) -> str:
        reached.append(tool)
        return "created"

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            **({"chat_mode": chat_mode} if chat_mode else {}),
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            "pending_elicitation": {
                "connection": "odoo",
                "tool": "create_record",
                "arguments": {"model": "sale.order"},
                "question": "Which customer?",
            },
            "clarifications": [{"question": "Which customer?", "answer": "ACME"}],
        }
        await db.flush()

    await _post_step(tenant, agent_id, run_id)

    assert reached == (["create_record"] if reaches_server else [])
    if not reaches_server:
        async with app_session(tenant) as db:  # type: ignore[operator]
            row = await db.get(m.AgentRun, run_id)
            assert row is not None
            assert "pending_elicitation" not in row.context
            assert any("/plan" in str(e.get("content", "")) for e in row.context["transcript"]), (
                "the model must hear why the held call did not run"
            )


@pytest.mark.asyncio
async def test_an_answered_elicitation_is_decided_on_the_arguments_that_run(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer is merged into the held call's arguments. It is that merged
    call that runs, so it is the one the PEP decides: an answer that lifts the
    order over the approval threshold must not run on the earlier verdict."""
    from sqlalchemy import select

    from oc8 import models as m
    from oc8.modelrouter.types import CompletionResult, Usage

    reached: list[dict[str, Any]] = []

    async def fake_call(*args: Any, tool: str, arguments: dict[str, Any], **kw: Any) -> str:
        reached.append(arguments)
        return "created"

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = {
            "tools": {"odoo": {"enabled": True, "read": True, "modify": True, "approval_eur": 3000}}
        }
        conn = (
            await db.execute(
                select(m.McpConnection).where(m.McpConnection.department_id == dept.id)
            )
        ).scalar_one()
        conn.config = {**conn.config, "value_spec": {"direct_fields": ["amount_total"]}}
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            "pending_elicitation": {
                "connection": "odoo",
                "tool": "create_record",
                "arguments": {"model": "sale.order"},
                "question": "How much?",
            },
            "clarifications": [{"question": "How much?", "answer": '{"amount_total": 9000}'}],
        }
        await db.flush()

    await _post_step(tenant, agent_id, run_id)

    assert reached == [], "the merged call is over the threshold and was not approved"


@pytest.mark.asyncio
async def test_local_allowed_uses_the_gate_the_call_will_meet(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/tools tiers run_shell with the bound connection's config, so a
    connection that marks it destructive makes the B gate ask even under
    default autonomy. /step must reach the same verdict before the shell runs
    the command -- not a looser one computed without that config."""
    from oc8 import models as m
    from oc8.modelrouter.types import CompletionResult, Usage

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[ToolCall(id="c1", name="run_shell", arguments={"command": "ls"})],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant, destructive_tools=["run_shell"])
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "tool_schemas": [{"name": "search_records", "description": "", "parameters": {}}],
        }
        await db.flush()

    body = await _post_step(tenant, agent_id, run_id)

    assert [c["name"] for c in body["tool_calls"]] == ["run_shell"]
    assert body["local_allowed"] == []


@pytest.mark.asyncio
async def test_a_renamed_call_is_prefetched_under_the_name_dispatch_sends(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A routed name is rewritten before it runs. The prefetch decides and
    sends it under the rewritten name, as its dispatch would -- never one
    call decided and another sent under the advertised name."""
    from oc8 import models as m
    from oc8.api.v1 import internal_agent as ia

    reached: list[str] = []

    async def fake_call(*args: Any, tool: str, **kw: Any) -> str:
        reached.append(tool)
        return "rows"

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        _agent_id, run_id = await _mcp_backed_run(db, tenant, parallel_tool_calls=True)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "tool_routes": {"odoo.search_records": ["odoo", "search_records"]},
        }
        await db.flush()
        agent, dept, conn, skills_mark = await ia._live_state(db, run)
        assert conn is not None
        conn.scopes = {"read": ["odoo.search_records", "search_records"], "write": []}
        result = await ia._precompute_leading_reads(
            run=run,
            agent=agent,
            dept=dept,
            conn=conn,
            batch=await ia._tools_batch(db, run, agent, skills_mark),
            db=db,
            calls=[
                ia.ToolBody(id="r1", name="odoo.search_records", arguments={"model": "a"}),
                ia.ToolBody(id="r2", name="odoo.search_records", arguments={"model": "b"}),
            ],
        )

    assert reached == ["search_records", "search_records"]
    assert sorted(result) == ["r1", "r2"]


# ------------------------------------------- held elicitation: decided as it runs


async def _with_guarded_skill(db: Any, tenant: uuid.UUID, agent: Any, run: Any, gt: float) -> None:
    """Assign and activate a skill whose guardrail holds amount_total > gt."""
    from oc8 import models as m

    skill = m.Skill(tenant_id=tenant, name="Guarded", description="", author="oc8 core")
    db.add(skill)
    await db.flush()
    version = m.SkillVersion(
        tenant_id=tenant,
        skill_id=skill.id,
        semver="1.0.0",
        artifact_hash=b"\x00" * 32,
        definition={
            "oc8_skill": 1,
            "id": "sk-guarded",
            "version": "1.0.0",
            "instruction": "Be careful.",
            "requires": {"tools": [], "kbs": []},
            "guardrails": [
                {
                    "type": "value_threshold",
                    "action": "send_action",
                    "metric": "amount_total",
                    "gt": gt,
                    "then": "require_approval",
                }
            ],
        },
    )
    db.add(version)
    await db.flush()
    skill.current_version_id = version.id
    db.add(
        m.SkillAssignment(
            tenant_id=tenant, agent_id=agent.id, skill_version_id=version.id, enabled=True
        )
    )
    run.context = {**run.context, "active_skill_ids": [str(version.id)]}
    await db.flush()


async def _resume_held_call(
    app_session: object,
    monkeypatch: pytest.MonkeyPatch,
    *,
    answer: str,
    held_arguments: dict[str, Any] | None = None,
    autonomy: str = "default",
    approved_original: bool = False,
    skill_gt: float | None = None,
    annotations: dict[str, Any] | None = None,
    files_seen: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any], list[Any]]:
    """A run parked on an elicitation for odoo's create_record, answered, then
    one /step. Returns what reached the server, the /step body, the run's
    context after it, and the approval requests raised. `files_seen`, when
    given, gets the run's id and the `files` each pool call carried."""
    from sqlalchemy import select

    from oc8 import models as m
    from oc8.modelrouter.types import CompletionResult, Usage
    from oc8.runtime.approval_resume import call_signature

    reached: list[dict[str, Any]] = []

    async def fake_call(*args: Any, tool: str, arguments: dict[str, Any], **kw: Any) -> str:
        reached.append(arguments)
        if files_seen is not None:
            files_seen.setdefault("files", []).append(kw.get("files"))
        return "created"

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    held = held_arguments if held_arguments is not None else {"model": "sale.order"}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        if files_seen is not None:
            files_seen["run_id"] = run_id
        agent = await db.get(m.Agent, agent_id)
        run = await db.get(m.AgentRun, run_id)
        assert agent is not None and run is not None
        agent.definition = {"autonomy": autonomy}
        conn = (
            await db.execute(
                select(m.McpConnection).where(m.McpConnection.department_id == agent.department_id)
            )
        ).scalar_one()
        conn.scopes = {"read": ["search_records"], "write": ["create_record"]}
        context: dict[str, Any] = {
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            "pending_elicitation": {
                "connection": "odoo",
                "tool": "create_record",
                "advertised": "create_record",
                "arguments": held,
                "question": "Which?",
            },
            "clarifications": [{"question": "Which?", "answer": answer}],
        }
        if annotations is not None:
            context["tool_schemas"] = [
                {
                    "name": "create_record",
                    "description": "",
                    "parameters": {},
                    "annotations": annotations,
                }
            ]
        if approved_original:
            context["resolved_tool_approvals"] = [
                {
                    "sig": call_signature("create_record", held),
                    "tool": "create_record",
                    "arguments": held,
                    "decision": "approve",
                }
            ]
        run.context = {**run.context, **context}
        await db.flush()
        if skill_gt is not None:
            await _with_guarded_skill(db, tenant, agent, run, skill_gt)

    body = await _post_step(tenant, agent_id, run_id)
    async with app_session(tenant) as db:  # type: ignore[operator]
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        held_for = select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant)
        approvals = (await db.execute(held_for)).scalars().all()
        return reached, body, dict(row.context), list(approvals)


@pytest.mark.asyncio
async def test_a_held_call_answer_over_a_skill_threshold_is_parked_for_approval(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An active skill's guardrail measures amount_total. The answer lifts it
    over the skill's threshold, so the merged call waits for a human."""
    reached, body, _ctx, approvals = await _resume_held_call(
        app_session, monkeypatch, answer='{"amount_total": 5000}', skill_gt=1000
    )
    assert reached == []
    assert body.get("status_override") == "waiting_for_approval"
    assert [a.payload["arguments"] for a in approvals] == [
        {"model": "sale.order", "amount_total": 5000}
    ]


@pytest.mark.asyncio
async def test_a_held_call_is_tiered_with_the_annotations_tools_saw(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/tools tiers create_record by its advertised annotations: destructive,
    so the gate asks under default autonomy. The re-run must do the same."""
    reached, body, _ctx, approvals = await _resume_held_call(
        app_session, monkeypatch, answer="ACME", annotations={"destructiveHint": True}
    )
    assert reached == []
    assert body.get("status_override") == "waiting_for_approval"
    assert len(approvals) == 1


@pytest.mark.asyncio
async def test_an_approval_of_the_original_call_does_not_cover_the_answered_one(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conservative autonomy: the operator approved the call before it asked
    its question. The answer changed the arguments, so the merged call gets
    its own approval -- it parks rather than looping on "call it again"."""
    reached, body, ctx, approvals = await _resume_held_call(
        app_session, monkeypatch, answer="ACME", autonomy="conservative", approved_original=True
    )
    assert reached == []
    assert body.get("status_override") == "waiting_for_approval"
    merged = {"model": "sale.order", "elicitation_answer": "ACME"}
    assert [a.payload["arguments"] for a in approvals] == [merged]
    assert ctx["pending_elicitation"]["arguments"] == merged


@pytest.mark.asyncio
async def test_an_approval_stands_when_the_answer_leaves_the_call_unchanged(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    reached, _body, ctx, approvals = await _resume_held_call(
        app_session,
        monkeypatch,
        answer='{"model": "sale.order"}',
        autonomy="conservative",
        approved_original=True,
    )
    assert reached == [{"model": "sale.order"}]
    assert approvals == []
    assert "pending_elicitation" not in ctx


@pytest.mark.asyncio
async def test_an_answered_held_call_carries_its_runs_files(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-run call is the run's like any other: a file it names resolves
    among the run's files, a file it returns is kept for the run."""
    from oc8.agent.run_files import RunFiles

    seen: dict[str, Any] = {}
    reached, _body, _ctx, _approvals = await _resume_held_call(
        app_session,
        monkeypatch,
        answer='{"model": "sale.order"}',
        autonomy="conservative",
        approved_original=True,
        files_seen=seen,
    )
    assert reached == [{"model": "sale.order"}]
    [files] = seen["files"]
    assert isinstance(files, RunFiles) and files.run_id == seen["run_id"]


@pytest.mark.asyncio
async def test_tools_measures_an_active_skills_metric(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The skill's guardrail names the argument it measures (`metric`); /tools
    has to read it, as the in-process engine does, or the threshold never bites."""
    from oc8 import models as m

    calls: list[str] = []

    async def fake_call(*args: Any, tool: str, **kw: Any) -> str:
        calls.append(tool)
        return "created"

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        agent = await db.get(m.Agent, agent_id)
        run = await db.get(m.AgentRun, run_id)
        assert agent is not None and run is not None
        await _with_guarded_skill(db, tenant, agent, run, 1000)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "create_record", {"model": "sale.order", "amount_total": 5000}
    )
    assert code == 200, body
    assert body["status"] == "waiting_for_approval", body
    assert calls == []


@pytest.mark.asyncio
async def test_a_held_call_keeps_the_guardrail_it_was_made_under(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The skill that was active when the call asked its question holds the
    re-run too, whatever is active now: its guardrail is stored with the call."""
    from oc8 import models as m

    reached: list[dict[str, Any]] = []

    async def fake_call(*args: Any, tool: str, arguments: dict[str, Any], **kw: Any) -> str:
        reached.append(arguments)
        return "created"

    from oc8.modelrouter.types import CompletionResult, Usage

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            "pending_elicitation": {
                "connection": "odoo",
                "tool": "create_record",
                "advertised": "create_record",
                "arguments": {"model": "sale.order"},
                "question": "How much?",
                "skill_guards": [{"gt": 1000, "metric": "amount_total"}],
                "skill_tool_names": ["skill_guarded"],
            },
            "clarifications": [{"question": "How much?", "answer": '{"amount_total": 5000}'}],
        }
        await db.flush()

    body = await _post_step(tenant, agent_id, run_id)
    assert reached == []
    assert body.get("status_override") == "waiting_for_approval"


@pytest.mark.asyncio
async def test_a_parked_held_call_runs_exactly_once_after_its_approval(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: the answered call parks, the operator approves the merged
    call (as approval_resume records it), and the next legs run it once."""
    from sqlalchemy import select

    from oc8 import models as m
    from oc8.runtime.approval_resume import resolve_tool_approval

    reached, body, _ctx, approvals = await _resume_held_call(
        app_session, monkeypatch, answer="ACME", autonomy="conservative"
    )
    assert reached == []
    assert body.get("status_override") == "waiting_for_approval"
    assert len(approvals) == 1
    tenant = approvals[0].tenant_id
    async with app_session(tenant) as db:  # type: ignore[operator]
        approval = await db.get(m.ApprovalRequest, approvals[0].id)
        assert approval is not None
        run = (
            await db.execute(select(m.AgentRun).where(m.AgentRun.tenant_id == tenant))
        ).scalar_one()
        # E2E F6: the held call's card names the run that raised it.
        assert approval.payload["run_id"] == str(run.id)
        run.state = "waiting_for_approval"
        await db.flush()
        await resolve_tool_approval(db, approval=approval, decision="approve")
        run = await db.get(m.AgentRun, run.id)
        assert run is not None
        run.state = "running"
        agent_id, run_id = run.agent_id, run.id

    await _post_step(tenant, agent_id, run_id)
    await _post_step(tenant, agent_id, run_id)
    merged = {"model": "sale.order", "elicitation_answer": "ACME"}
    assert reached == [merged]

    # The approval covered that one run of the call (security review of N1):
    # the model repeating the merged call is asked again, not let through.
    code, repeated = await _post_tool(tenant, agent_id, run_id, "create_record", merged)
    assert code == 200, repeated
    assert reached == [merged], "asked again, not executed again"
    assert repeated["status"] == "waiting_for_approval", repeated
    async with app_session(tenant) as db:  # type: ignore[operator]
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        held_rows = [c for c in row.context.get("toolCalls", []) if c.get("arguments") == merged]
        assert held_rows and held_rows[0]["state"] == "done", "the re-run is on the timeline"
        audited = (
            (
                await db.execute(
                    select(m.AuditEvent).where(
                        m.AuditEvent.tenant_id == tenant,
                        m.AuditEvent.action == "tool.call:create_record",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert any((e.resource or {}).get("arguments") == merged for e in audited)


@pytest.mark.asyncio
async def test_a_held_call_that_asks_again_suspends_for_the_operator(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-run asks a second question: /step ends waiting for input, as the
    engine does -- the model is not asked to carry on around it."""
    from oc8.agent.elicitation import ElicitationNeeded

    completions = {"n": 0}

    async def asks(*args: Any, **kw: Any) -> str:
        raise ElicitationNeeded("And which warehouse?")

    from oc8 import models as m
    from oc8.modelrouter.types import CompletionResult, Usage

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        completions["n"] += 1
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr("oc8.agent.mcp_pool.call", asks)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            "pending_elicitation": {
                "connection": "odoo",
                "tool": "search_records",
                "arguments": {"model": "sale.order"},
                "question": "Which customer?",
            },
            "clarifications": [{"question": "Which customer?", "answer": "ACME"}],
        }
        await db.flush()

    body = await _post_step(tenant, agent_id, run_id)
    assert body.get("status_override") == "waiting_for_input"
    assert completions["n"] == 0
    async with app_session(tenant) as db:  # type: ignore[operator]
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        assert row.context["pending_elicitation"]["question"] == "And which warehouse?"


@pytest.mark.asyncio
async def test_step_persists_and_reoffers_board_write_across_calls(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """produces_board is decided by the first step's preamble and must survive
    through run.context into every later step of the isolated runtime."""
    import copy

    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8 import models as m
    from oc8.main import create_app
    from oc8.modelrouter.types import CompletionResult, Usage
    from tests.boards.test_mission import SPEC

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        db.add(
            m.DataBoard(
                tenant_id=tenant,
                department_id=agent.department_id,
                agent_id=agent.id,
                title="Revenue",
                spec=copy.deepcopy(SPEC),
            )
        )
        await db.flush()
        agent_id, run_id = agent.id, run.id

    seen: list[list[str]] = []

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        seen.append([t.name for t in kw["tools"]])
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            headers = {"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"}
            for _ in range(2):
                r = await c.post(f"/api/v1/internal/agent/{run_id}/step", headers=headers)
                assert r.status_code == 200, r.text

    assert len(seen) == 2
    assert "board_write" in seen[0]
    assert "board_write" in seen[1]
    async with app_session(tenant) as db:  # type: ignore[operator]
        row = await db.get(m.AgentRun, run_id)
        assert row is not None and row.context["produces_board"] is True


async def test_step_reports_failed_when_the_model_declines_the_request(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`stop_reason == "refusal"` is HTTP 200 with nothing to show; the shell
    must not read it as a finished answer."""
    from oc8.modelrouter.sampling import refusal_message
    from oc8.modelrouter.types import CompletionResult, Usage

    calls = {"n": 0}

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        calls["n"] += 1
        return CompletionResult(
            text="Here is the first half of",
            tool_calls=[],
            usage=Usage(tokens_in=900),
            stop_reason="refusal",
            provider="anthropic",
            model="claude-opus-5-5",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    token = _agent_token(tenant, agent_id, run_id)
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["status_override"] == "failed"
            assert r.json()["text"] == refusal_message()
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_an_answered_elicitation_over_the_usage_limit_is_refused(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The held re-run is a new call: counted, and refused when the limit is full."""
    from oc8 import models as m
    from oc8.modelrouter.types import CompletionResult, Usage

    reached: list[str] = []

    async def fake_call(*args: Any, tool: str, **kw: Any) -> str:
        reached.append(tool)
        return "created"

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = {
            "tools": {
                "odoo": {
                    "enabled": True,
                    "read": True,
                    "modify": True,
                    "limits": [{"tools": ["create_record"], "max": 0}],
                }
            }
        }
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            "pending_elicitation": {
                "connection": "odoo",
                "tool": "create_record",
                "arguments": {"model": "sale.order"},
                "question": "Which customer?",
            },
            "clarifications": [{"question": "Which customer?", "answer": "ACME"}],
        }
        await db.flush()

    await _post_step(tenant, agent_id, run_id)

    assert reached == []
    async with app_session(tenant) as db:  # type: ignore[operator]
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        assert "pending_elicitation" not in row.context
        assert any(
            "Daily limit of 0 reached for create_record" in str(e.get("content", ""))
            for e in row.context["transcript"]
        )


@pytest.mark.asyncio
async def test_an_answered_elicitation_refused_by_the_usage_limit_is_not_audited_as_run(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The usage limit refused the held re-run before it went out: no
    `tool.result` event, and the timeline says denied, not failed."""
    from oc8 import models as m
    from oc8.modelrouter.types import CompletionResult, Usage

    reached: list[str] = []

    async def fake_call(*args: Any, tool: str, **kw: Any) -> str:
        reached.append(tool)
        return "created"

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = {
            "tools": {
                "odoo": {
                    "enabled": True,
                    "read": True,
                    "modify": True,
                    "limits": [{"tools": ["create_record"], "max": 0}],
                }
            }
        }
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            "pending_elicitation": {
                "connection": "odoo",
                "tool": "create_record",
                "arguments": {"model": "sale.order"},
                "question": "Which customer?",
            },
            "clarifications": [{"question": "Which customer?", "answer": "ACME"}],
        }
        await db.flush()

    await _post_step(tenant, agent_id, run_id)

    assert reached == []
    async with app_session(tenant) as db:  # type: ignore[operator]
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        (entry,) = [c for c in row.context["toolCalls"] if c["tool"] == "create_record"]
        assert entry["state"] == "denied"
        from sqlalchemy import select

        results = (
            (
                await db.execute(
                    select(m.AuditEvent).where(
                        m.AuditEvent.tenant_id == tenant,
                        m.AuditEvent.action == "tool.result:create_record",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert list(results) == []
