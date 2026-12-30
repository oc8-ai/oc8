"""Conversations with Oscar are not part of the company backup: an archive is
readable, and an admin must not read a colleague's (`oc8.backup.oscar`)."""

from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Integer,
    Numeric,
    Uuid,
    delete,
    event,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.backup import oscar
from oc8.backup.archive import current_alembic_revision, export_archive
from oc8.backup.serialization import serialize_row
from oc8.backup.service import restore_from_archive
from oc8.backup.tables import exported_tables, table_by_name
from oc8.chat.context.base import viewer_for_member
from oc8.chat.context.manifest import build_manifest
from oc8.chat.context.registry import RESOLVERS
from oc8.chat.projects import authorise_pins
from oc8.metering.budget import trigger_budget_hard_stop
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

OSCAR = "OSCARMARK7f3a"
PLAIN = "PLAINMARK91bc"
_NOW = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)


@dataclass
class World:
    tenant: uuid.UUID
    #: Every row seeded, by table and whether it is Oscar's.
    oscars: dict[str, list[uuid.UUID]]
    plain: dict[str, list[uuid.UUID]]
    assistant: uuid.UUID
    nora: uuid.UUID


async def _add(
    db: AsyncSession, seeded: dict[str, list[uuid.UUID]], table: str, mark: str, **given: Any
) -> uuid.UUID:
    """One row of `table`: what is not given is filled where the column needs
    it, and every free text and JSON column without a value rule says `mark`."""
    t = table_by_name(table)
    row: dict[str, Any] = {"id": uuid.uuid4(), **given}
    for col in t.columns:
        if col.name in row or col.computed is not None or col.identity is not None:
            continue
        if col.name in _MARKED.get(table, ()):
            row[col.name] = (
                {"text": mark} if isinstance(col.type, JSONB) else f"{mark} {uuid.uuid4()}"
            )
        elif col.nullable or col.server_default is not None:
            continue
        elif col.default is not None and not callable(getattr(col.default, "arg", None)):
            row[col.name] = col.default.arg
        elif isinstance(col.type, Uuid):
            row[col.name] = uuid.uuid4()
        elif isinstance(col.type, JSONB):
            row[col.name] = {}
        elif isinstance(col.type, DateTime):
            row[col.name] = _NOW
        elif isinstance(col.type, Boolean):
            row[col.name] = False
        elif isinstance(col.type, Integer | Numeric):
            row[col.name] = 1
        else:
            row[col.name] = mark
    await db.execute(insert(t).values(**row))
    seeded.setdefault(table, []).append(row["id"])
    return uuid.UUID(str(row["id"]))


#: The columns that carry somebody's words, per table.
_MARKED: dict[str, tuple[str, ...]] = {
    "activity_event": ("message", "detail"),
    "agent_batch": ("name", "instruction", "error"),
    "agent_batch_row": ("input", "result", "error"),
    "agent_rule_signal": ("recipient_domains",),
    "agent_rule_suggestion": ("evidence",),
    "agent_run": ("cursor", "messages"),
    "agent_test_case": ("title", "input", "expectation"),
    "agent_test_result": ("reason",),
    "approval_request": ("title", "detail", "reason", "reason_context", "record_url"),
    "chat_checkpoint": ("summary",),
    "chat_message": ("content", "rendered_components", "parts", "work_digest"),
    "chat_session": ("title",),
    "clarification": ("question", "answer"),
    "conversation_messages": ("text",),
    "copilot_operation": ("configuration",),
    "copilot_proposal": ("result",),
    "data_board_batch": ("note",),
    "data_board_record": ("values",),
    "data_source": ("name",),
    "file_attachment": ("filename", "extracted_text", "bucket_key"),
    "handoff": ("payload",),
    "ingestion_job": ("stats",),
    "kb_chunk": ("content", "source_uri", "metadata"),
    "kb_document_access": ("source_uri",),
    "knowledge_base": ("name", "description"),
    "memory_record": ("content", "reason", "title"),
    "record_claim": ("entity", "record_ref"),
    "record_link": ("url",),
    "responsibility": ("title", "goal", "next_step", "close_reason"),
    "run_input": ("text",),
    "run_message": ("body",),
    "run_outcome": ("detail",),
    "task": ("title", "payload", "meta_label"),
    "tool_allow_rule": ("scope",),
    "tool_invocation": ("result",),
    "trigger": ("task_text", "name"),
    "world_note": ("text",),
}


async def _conversation(
    db: AsyncSession,
    seeded: dict[str, list[uuid.UUID]],
    *,
    tenant: uuid.UUID,
    agent: uuid.UUID,
    department: uuid.UUID,
    member: uuid.UUID,
    mark: str,
    chat_exists: bool = True,
) -> dict[str, uuid.UUID]:
    """A chat with `agent` and everything that can hang on it. Without
    `chat_exists` the chat was deleted and its run, task and card remain."""

    async def add(table: str, **given: Any) -> uuid.UUID:
        return await _add(db, seeded, table, mark, tenant_id=tenant, **given)

    task = await add(
        "task", department_id=department, assigned_agent_id=agent, state="done", delegation_depth=0
    )
    session = uuid.uuid4()
    run = await add(
        "agent_run",
        agent_id=agent,
        task_id=task,
        state="done",
        source="chat",
        context={"task": mark, "chat_session_id": str(session)},
    )
    card = await add(
        "approval_request",
        agent_id=agent,
        department_id=department,
        task_id=task,
        action_type="tool_send",
        payload={"run_id": str(run), "arguments": {"body": mark}},
        status="pending",
        related_links=[],
    )
    await add("activity_event", agent_id=agent, status="info", i18n={}, cache_hit=False)
    await add("tool_invocation", task_id=task, tool="send", args_hash="x")
    # Links stay when a chat is deleted, and its files' index as tombstones that
    # still name the files.
    await add("record_link", scope=f"chat:{session}", host="x.example")
    await add("record_link", scope=f"task:{task}", host="x.example")
    kb = await add(
        "knowledge_base",
        chat_session_id=session,
        source_ids=[],
        embedding_model="x",
        kind="chat",
        status="ready",
        classification="internal",
        index_type="hnsw",
    )
    source = await add(
        "data_source",
        connector_type="upload",
        config={"chat_session_id": str(session)},
        classification="internal",
        connected=True,
    )
    await add("kb_chunk", kb_id=kb, data_source_id=source, classification="internal")
    await add("kb_document_access", kb_id=kb, data_source_id=source, principals=[], complete=True)
    await add("knowledge_grant", kb_id=kb, grantee_type="agent", grantee_id=agent, scope={})
    await add("ingestion_job", data_source_id=source, kb_id=kb, status="succeeded")
    ids = {"task": task, "run": run, "card": card, "session": session}
    if not chat_exists:
        return ids

    await add(
        "chat_session", id=session, agent_id=agent, member_id=member, task_id=task, kind="chat"
    )
    message = await add("chat_message", session_id=session, role="user", context_refs=[])
    answer = await add(
        "chat_message", session_id=session, role="assistant", run_id=run, context_refs=[]
    )
    await add(
        "chat_checkpoint", session_id=session, upto_message_id=answer, token_estimate=1, model="x"
    )
    for owner_type, owner in (
        ("chat_message", session),
        ("chat_message", message),
        ("agent_run", run),
    ):
        await add(
            "file_attachment",
            owner_type=owner_type,
            owner_id=owner,
            content_type="text/plain",
            size_bytes=3,
            is_image=False,
        )
    await add("clarification", run_id=run, agent_id=agent, status="open")
    await add("run_input", run_id=run, author_member_id=member, delivery="next_turn", web=False)
    await add("run_message", run_id=run, author="user", delivered=True)
    await add("run_state_transition", run_id=run, to_state="done", at=_NOW)
    await add("run_cancellation", run_id=run, cancellation_kind="stop", force=False)
    await add("record_claim", run_id=run, agent_id=agent)
    await add(
        "world_note",
        system_key="odoo",
        target="t",
        entity="res.partner",
        record_id="7",
        by_agent=True,
        agent_id=agent,
        run_id=run,
    )
    store = await db.scalar(select(m.MemoryStore.id).where(m.MemoryStore.owner_id == agent))
    if store is None:
        store = await _add(
            db, {}, "memory_store", mark, tenant_id=tenant, tier="agent", owner_id=agent
        )
    record = await add(
        "memory_record",
        store_id=store,
        written_by=agent,
        metadata={"member_id": str(member)},
        origin="learned",
        status="approved",
        source_run_id=run,
    )
    await add(
        "run_outcome",
        run_id=run,
        agent_id=agent,
        kind="feedback_down",
        verdict="good",
        lesson_record_id=record,
    )
    await add(
        "direct_access_grant",
        chat_session_id=session,
        member_id=member,
        tool_key="mail",
        approval_id=card,
        granted_at=_NOW,
        actions=0,
    )
    await add(
        "tool_allow_rule",
        member_id=member,
        agent_id=agent,
        tool_key="web_fetch",
        created_from_approval_id=card,
    )
    case = await add(
        "agent_test_case",
        agent_id=agent,
        source="feedback",
        source_message_id=message,
        input_by=member,
        expectation_by=member,
    )
    suite = await add(
        "agent_test_suite_run",
        agent_id=agent,
        payload={},
        payload_hash=b"x",
        trigger="manual",
        state="done",
        started_at=_NOW,
    )
    await add(
        "agent_test_result", suite_run_id=suite, case_id=case, agent_run_id=run, verdict="pass"
    )
    batch = await add(
        "agent_batch",
        agent_id=agent,
        created_by=member,
        status="draft",
        columns=[],
        result_columns=[],
        token_cap=1,
        row_count=1,
    )
    await add("agent_batch_row", batch_id=batch, row_index=0, status="queued", agent_run_id=run)
    await add(
        "agent_rule_signal",
        agent_id=agent,
        approval_id=card,
        connection="mail",
        tool="send",
        own_action="",
        tier="outward",
        decision="approved",
        hold="plain",
        decided_by=member,
        marker="m",
        decided_at=_NOW,
    )
    await add(
        "agent_rule_suggestion",
        agent_id=agent,
        connection="mail",
        tool="send",
        own_action="",
        tier="outward",
        pattern="always",
        state="accepted",
        marker="m",
    )
    await add(
        "handoff",
        handoff_type_id=uuid.uuid4(),
        source_department_id=department,
        target_department_id=department,
        source_task_id=task,
        status="pending",
        gate="auto",
        attachments=[],
        created_by=agent,
    )
    login = await _add(
        db, {}, "credential", "login", tenant_id=tenant, name=f"login {uuid.uuid4()}"
    )
    await add(
        "conversation_messages",
        source="whatsapp",
        login_id=login,
        conversation_key="1",
        direction="in",
        kind="text",
        run_id=run,
    )
    board = await _add(
        db, {}, "data_board", "Sales", tenant_id=tenant, department_id=department, spec={}
    )
    rows = await add(
        "data_board_batch", board_id=board, dataset="d", as_of=_NOW, run_id=run, row_count=1
    )
    await add(
        "data_board_record",
        board_id=board,
        batch_id=rows,
        dataset="d",
        as_of=_NOW,
        recorded_at=_NOW,
        run_id=run,
    )
    responsibility = await add(
        "responsibility",
        member_id=member,
        chat_session_id=session,
        state="active",
        notify_rule="risks_and_decisions",
        created_by_run_id=run,
    )
    await add(
        "trigger",
        agent_id=agent,
        kind="cron",
        enabled=False,
        chat_session_id=session,
        responsibility_id=responsibility,
        cron_expression="0 9 * * *",
        timezone="Europe/Berlin",
        ends_at=_NOW,
        event_config={},
    )
    proposal = await add(
        "copilot_proposal",
        status="draft",
        created_by="mona",
        revision=1,
        kind="agent_builder",
        session_id=session,
    )
    await add("copilot_operation", proposal_id=proposal, ordinal=0, operation_type="create_agent")
    return ids | {"message": message, "responsibility": responsibility}


#: What only a chat with Oscar has: an ordinary one's rows of these are his too.
_ONLY_OSCAR = ("responsibility", "trigger", "copilot_proposal", "copilot_operation")


@pytest.fixture
async def world(app_session: AppSessionFactory) -> World:
    tenant = uuid.uuid4()
    oscars: dict[str, list[uuid.UUID]] = {}
    plain: dict[str, list[uuid.UUID]] = {}
    async with app_session(tenant) as db:
        db.add(
            m.Organization(id=tenant, slug=f"acme-{tenant.hex[:8]}", name="Acme GmbH", region="eu")
        )
        await db.flush()
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        dept = m.Department(tenant_id=tenant, name="Sales", frame={})
        db.add(dept)
        await db.flush()
        nora = m.Agent(tenant_id=tenant, department_id=dept.id, name="Nora")
        db.add(nora)
        members = [
            m.OrgMember(tenant_id=tenant, subject=s, subject_uuid=uuid.uuid4())
            for s in ("mona", "ben")
        ]
        db.add_all(members)
        await db.flush()
        mona, ben = members
        for member in members:
            hers = await _conversation(
                db,
                oscars,
                tenant=tenant,
                agent=assistant.id,
                department=assistant.department_id,
                member=member.id,
                mark=OSCAR,
            )
        await _conversation(
            db,
            oscars,
            tenant=tenant,
            agent=assistant.id,
            department=assistant.department_id,
            member=ben.id,
            mark=OSCAR,
            chat_exists=False,
        )
        ordinary = await _conversation(
            db,
            plain,
            tenant=tenant,
            agent=nora.id,
            department=dept.id,
            member=mona.id,
            mark=PLAIN,
        )
        for table in _ONLY_OSCAR:
            for row_id in plain.pop(table):
                t = table_by_name(table)
                await db.execute(t.delete().where(t.c.id == row_id))

        async def add(table: str, **given: Any) -> uuid.UUID:
            return await _add(db, plain, table, PLAIN, tenant_id=tenant, **given)

        # What Oscar handed to Nora: an ordinary run that names his chat.
        child = await add(
            "task",
            department_id=dept.id,
            assigned_agent_id=nora.id,
            parent_task_id=hers["task"],
            state="done",
            delegation_depth=1,
        )
        await add(
            "agent_run",
            agent_id=nora.id,
            task_id=child,
            state="done",
            source="delegation",
            context={
                "task": PLAIN,
                "door": "followup",
                "chat_session_id": str(hers["session"]),
                "parent_run_id": str(hers["run"]),
                "parent_task_id": str(hers["task"]),
                "followup": {"responsibility_id": str(hers["responsibility"])},
            },
        )
        # A member pinned their run with Oscar into an ordinary chat.
        pin = {"kind": "run", "id": str(hers["run"]), "label": OSCAR}
        kept = {"kind": "agent", "id": str(nora.id), "label": PLAIN}
        await db.execute(
            update(m.ChatSession)
            .where(m.ChatSession.id == ordinary["session"])
            .values(pinned_refs=[pin, kept])
        )
    return World(tenant, oscars, plain, assistant.id, nora.id)


async def _export(app_session: AppSessionFactory, tenant: uuid.UUID) -> bytes:
    async with app_session(tenant) as db:
        _, data = await export_archive(db, tenant_id=tenant, passphrase=None)
    return data


def _read(data: bytes) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = {i.name: tar.extractfile(i) for i in tar.getmembers()}
        raw = {name: fh.read() for name, fh in members.items() if fh is not None}
    manifest = json.loads(raw["manifest.json"])
    tables: dict[str, list[dict[str, Any]]] = {}
    for name, meta in manifest["tables"].items():
        blob = raw[f"tables/{name}.ndjson"]
        assert hashlib.sha256(blob).hexdigest() == meta["sha256"]
        tables[name] = [json.loads(line) for line in blob.splitlines()]
        assert len(tables[name]) == meta["rows"]
    return manifest, tables


async def test_no_word_of_an_oscar_chat_is_in_the_archive(
    app_session: AppSessionFactory, world: World
) -> None:
    # He is no stage of a flow: `test_own_work_stays_out` has one that stays out.
    assert set(world.oscars) | {"flow_run"} == set(oscar.RULES), "seed the new table above"
    data = await _export(app_session, world.tenant)
    manifest, tables = _read(data)
    left = {name for name, rows in tables.items() if OSCAR in json.dumps(rows)}
    assert left == set()
    raw = gzip.decompress(data)
    assert OSCAR.encode() not in raw
    # Nor the bare fact: no row of Oscar's, and nothing that names one.
    for name, ids in world.oscars.items():
        assert not {str(i) for i in ids} & {r["id"] for r in tables[name]}, name
        for row_id in ids:
            assert str(row_id).encode() not in raw, name
    assert "oscar_chats" in manifest["excluded"]


async def test_the_rest_of_the_company_is_in_the_archive(
    app_session: AppSessionFactory, world: World
) -> None:
    _, tables = _read(await _export(app_session, world.tenant))
    for name, ids in world.plain.items():
        assert {str(i) for i in ids} <= {r["id"] for r in tables[name]}, name
        if name in _MARKED:
            assert PLAIN in json.dumps(tables[name]), name
    assert str(world.assistant) in {r["id"] for r in tables["agent"]}
    assert [a["is_tenant_assistant"] for a in tables["agent"]].count(True) == 1
    chat = next(r for r in tables["chat_session"])
    assert [p["label"] for p in chat["pinned_refs"]] == [PLAIN]


async def test_a_run_oscar_handed_on_keeps_what_binds_it(
    app_session: AppSessionFactory, world: World
) -> None:
    """The ids go, the keys stay: without `chat_session_id` the run would count
    as the agent's own and show to more people, without `followup` it may do
    more."""
    _, tables = _read(await _export(app_session, world.tenant))
    run = next(r for r in tables["agent_run"] if r["source"] == "delegation")
    none = str(uuid.UUID(int=0))
    assert run["context"] == {
        "task": PLAIN,
        "door": "followup",
        "chat_session_id": none,
        "parent_run_id": none,
        "parent_task_id": none,
        "followup": {"responsibility_id": none},
    }
    task = next(r for r in tables["task"] if r["id"] == run["task_id"])
    assert task["parent_task_id"] is None


async def _ids(db: AsyncSession, tenant: uuid.UUID) -> dict[str, set[uuid.UUID]]:
    out: dict[str, set[uuid.UUID]] = {}
    for name in exported_tables():
        t = table_by_name(name)
        rows = await db.scalars(select(t.c.id).where(t.c.tenant_id == tenant))
        out[name] = set(rows.all())
    return out


async def test_a_restore_is_complete_and_nothing_dangles(
    app_session: AppSessionFactory, world: World
) -> None:
    data = await _export(app_session, world.tenant)
    async with app_session(world.tenant) as db:
        result = await restore_from_archive(
            db,
            tenant_id=world.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
        assert "oscar_chats" in result.excluded
    async with app_session(world.tenant) as db:
        after = await _ids(db, world.tenant)
        for name, ids in world.plain.items():
            assert set(ids) <= after[name], name
        await _nothing_dangles(db, world.tenant)


async def _nothing_dangles(db: AsyncSession, tenant: uuid.UUID) -> None:
    after = await _ids(db, tenant)
    for name, rule in oscar.RULES.items():
        t = table_by_name(name)
        for col, target in (rule.omit | rule.clear).items():
            known = after["agent" if target is oscar.OSCAR else str(target)]
            refs = await db.scalars(select(t.c[col]).where(t.c.tenant_id == tenant))
            assert {r for r in refs if r is not None} <= known, (name, col)


async def test_a_restore_replaces_the_oscar_chats_the_organisation_has(
    app_session: AppSessionFactory, world: World
) -> None:
    """The owner's expectation: whatever was said to Oscar is gone afterwards,
    his own row is not."""
    data = await _export(app_session, world.tenant)
    async with app_session(world.tenant) as db:
        before = await _ids(db, world.tenant)
        for name, ids in world.oscars.items():
            assert set(ids) <= before[name], name
        await restore_from_archive(
            db,
            tenant_id=world.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
    async with app_session(world.tenant) as db:
        after = await _ids(db, world.tenant)
        for name, ids in world.oscars.items():
            assert not set(ids) & after[name], name
        assert world.assistant in after["agent"]


async def test_queued_messages_keep_their_order_over_a_restore(
    app_session: AppSessionFactory, world: World
) -> None:
    """`run_input.seq` is the database's to give: the archive's cannot be set."""
    run_id = world.plain["agent_run"][0]
    async with app_session(world.tenant) as db:
        for word in ("second", "third"):
            db.add(
                m.RunInput(
                    tenant_id=world.tenant, run_id=run_id, author_member_id=uuid.uuid4(), text=word
                )
            )
            await db.flush()
    data = await _export(app_session, world.tenant)
    async with app_session(world.tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=world.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
        texts = await db.scalars(
            select(m.RunInput.text).where(m.RunInput.run_id == run_id).order_by(m.RunInput.seq)
        )
        assert texts.all()[1:] == ["second", "third"]


async def test_an_archive_from_before_still_restores_with_its_oscar_chats(
    app_session: AppSessionFactory, world: World
) -> None:
    data = await _old_archive(app_session, world.tenant)
    async with app_session(world.tenant) as db:
        before = await _ids(db, world.tenant)
        result = await restore_from_archive(
            db,
            tenant_id=world.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
        assert "oscar_chats" not in result.excluded
    async with app_session(world.tenant) as db:
        assert await _ids(db, world.tenant) == before
        titles = await db.scalars(
            select(m.ChatSession.title).where(m.ChatSession.agent_id == world.assistant)
        )
        assert all(OSCAR in t for t in titles.all())


async def _old_archive(app_session: AppSessionFactory, tenant: uuid.UUID) -> bytes:
    """An archive as they were written before, built by hand: every row."""
    async with app_session(tenant) as db:
        blobs: dict[str, bytes] = {}
        counts: dict[str, int] = {}
        for name in exported_tables():
            t = table_by_name(name)
            rows = (await db.execute(select(t).where(t.c.tenant_id == tenant))).mappings().all()
            lines = [json.dumps(serialize_row(t, dict(r))) + "\n" for r in rows]
            blobs[name], counts[name] = "".join(lines).encode(), len(rows)
        manifest = {
            "format_version": 1,
            "created_at": _NOW.isoformat(),
            "alembic_revision": await current_alembic_revision(db),
            "source": {"tenant_id": str(tenant), "slug": "acme", "name": "Acme", "region": "eu"},
            "tables": {
                name: {"rows": counts[name], "sha256": hashlib.sha256(blob).hexdigest()}
                for name, blob in blobs.items()
            },
            "secrets": None,
            "excluded": ["audit_event", "blobs"],
        }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, blob in {
            "manifest.json": json.dumps(manifest).encode(),
            **{f"tables/{name}.ndjson": blob for name, blob in blobs.items()},
        }.items():
            info = tarfile.TarInfo(path)
            info.size = len(blob)
            tar.addfile(info, io.BytesIO(blob))
    return buf.getvalue()


async def test_usage_figures_are_not_in_the_archive(
    app_session: AppSessionFactory, world: World
) -> None:
    manifest, tables = _read(await _export(app_session, world.tenant))
    assert "token_usage_record" in manifest["excluded"]
    assert "token_usage_record" not in tables


# ---- What a member pinned from Oscar into a chat with another agent ----

#: What `chat.context` copies of each kind, and the table it comes from.
_PINNED = {
    "chat_session": "chat_session",
    "run": "agent_run",
    "approval": "approval_request",
    "responsibility": "responsibility",
    "file": "file_attachment",
}


@dataclass
class Turn:
    """One turn of an ordinary chat, as `chat.service` writes it."""

    session: uuid.UUID
    project: uuid.UUID
    question: uuid.UUID
    answer: uuid.UUID
    run: uuid.UUID
    task: uuid.UUID
    card: uuid.UUID
    file: uuid.UUID
    context: dict[str, Any]


async def _oscar_target(db: AsyncSession, world: World, kind: str) -> uuid.UUID:
    """A row of Oscar's that mona may pin, saying `OSCAR` where it is copied."""
    mona = await _mona(db)
    chat = (
        await db.execute(
            select(m.ChatSession).where(
                m.ChatSession.agent_id == world.assistant, m.ChatSession.member_id == mona.id
            )
        )
    ).scalar_one()
    if kind == "chat_session":
        return chat.id
    if kind == "responsibility":
        found = select(m.Responsibility.id).where(m.Responsibility.chat_session_id == chat.id)
    elif kind == "file":
        found = select(m.FileAttachment.id).where(m.FileAttachment.owner_id == chat.id)
    else:
        run = (
            await db.execute(
                select(m.AgentRun).where(
                    m.AgentRun.context["chat_session_id"].astext == str(chat.id),
                    m.AgentRun.agent_id == world.assistant,
                )
            )
        ).scalar_one()
        run.context = {**run.context, "output": OSCAR}
        if kind == "run":
            return run.id
        # Oscar's department has no approver but the admin-kept kinds': the
        # card is filed where mona may see it, as a direct-access one is.
        card = (
            await db.execute(
                select(m.ApprovalRequest).where(m.ApprovalRequest.task_id == run.task_id)
            )
        ).scalar_one()
        nora = await db.get(m.Agent, world.nora)
        assert nora is not None
        card.department_id = nora.department_id
        return card.id
    return (await db.execute(found)).scalar_one()


async def _mona(db: AsyncSession) -> m.OrgMember:
    member = (
        await db.execute(select(m.OrgMember).where(m.OrgMember.subject == "mona"))
    ).scalar_one()
    member.all_departments = True
    await db.flush()
    return member


async def _turn(
    db: AsyncSession, world: World, *, kind: str, target: uuid.UUID, scope: str, mark: str = PLAIN
) -> Turn:
    """Mona asks Nora something with `target` pinned: the pin, the manifest and
    the run's context come from the code a real turn runs through."""
    from oc8.agent.engine import open_run_task
    from oc8.chat.service import _build_turn_context, _message_refs

    mona = await _mona(db)
    viewer = await viewer_for_member(db, mona, token_role="org_admin")
    refs = await authorise_pins(db, viewer=viewer, refs=[{"kind": kind, "id": str(target)}])
    project = m.ChatProject(
        tenant_id=world.tenant,
        owner_member_id=mona.id,
        name="Trade fair",
        instructions="",
        pinned_refs=refs if scope == "project" else [],
        shared_with=[],
    )
    db.add(project)
    await db.flush()
    session = m.ChatSession(
        tenant_id=world.tenant,
        agent_id=world.nora,
        member_id=mona.id,
        title=mark,
        kind="chat",
        project_id=project.id,
        pinned_refs=refs if scope == "session" else [],
    )
    db.add(session)
    await db.flush()
    manifest = await build_manifest(
        db, viewer=viewer, message_refs=refs if scope == "message" else [], session=session
    )
    assert [e["kind"] for e in manifest.entries] == [kind]
    question = m.ChatMessage(
        tenant_id=world.tenant,
        session_id=session.id,
        role="user",
        content="hi",
        context_refs=_message_refs(manifest),
        author_member_id=mona.id,
    )
    db.add(question)
    await db.flush()
    context = _build_turn_context(
        session=session,
        turn_message="hi",
        turn_text="hi",
        turn_role="user",
        transcript_until=None,
        reply_to_message_id=question.id,
        image_attachments=[],
        originating_operator="mona",
        operator_role="org_admin",
        chat_channel=None,
        chat_channel_external_id=None,
        role="user",
        mode=None,
        resolved_refs=[],
        extra_context=None,
        manifest=manifest,
    )
    nora = await db.get(m.Agent, world.nora)
    assert nora is not None
    task = await open_run_task(
        db, agent=nora, task_text=str(context["task"]), tenant_id=world.tenant
    )
    session.task_id = task.id
    run = m.AgentRun(
        tenant_id=world.tenant,
        agent_id=world.nora,
        task_id=task.id,
        state="done",
        source="chat",
        context=context,
        messages=[{"role": "user", "content": context["turn_text"]}],
        cursor={"prompt": context["turn_text"]},
    )
    db.add(run)
    await db.flush()
    said = str(context["turn_text"])
    seeded: dict[str, list[uuid.UUID]] = {}
    await _add(
        db,
        seeded,
        "tool_invocation",
        said,
        tenant_id=world.tenant,
        task_id=task.id,
        tool="t",
        args_hash="x",
    )
    await _add(db, seeded, "run_message", said, tenant_id=world.tenant, run_id=run.id)
    await _add(
        db,
        seeded,
        "activity_event",
        said,
        tenant_id=world.tenant,
        agent_id=nora.id,
        run_id=run.id,
        status="info",
        i18n={},
        cache_hit=False,
    )
    card = await _add(
        db,
        seeded,
        "approval_request",
        said,
        tenant_id=world.tenant,
        agent_id=nora.id,
        department_id=nora.department_id,
        action_type="tool_send",
        payload={"run_id": str(run.id), "arguments": {"body": said}},
        status="pending",
        related_links=[],
    )
    file = await _add(
        db,
        seeded,
        "file_attachment",
        said,
        tenant_id=world.tenant,
        owner_type="agent_run",
        owner_id=run.id,
        content_type="text/plain",
        size_bytes=1,
        is_image=False,
    )
    answer = m.ChatMessage(
        tenant_id=world.tenant,
        session_id=session.id,
        role="assistant",
        content=f"{mark} the answer",
        run_id=run.id,
        parent_id=question.id,
        reply_to_id=question.id,
        # `chat.digest` copies tool output into it.
        work_digest=f"read_context {{}} -> ok: {said}",
    )
    db.add(answer)
    await db.flush()
    session.current_leaf_id = answer.id
    await _add(
        db,
        seeded,
        "chat_checkpoint",
        said,
        tenant_id=world.tenant,
        session_id=session.id,
        upto_message_id=question.id,
        token_estimate=1,
        model="x",
    )
    await db.flush()
    return Turn(
        session.id, project.id, question.id, answer.id, run.id, task.id, card, file, context
    )


def _by_id(tables: dict[str, list[dict[str, Any]]], name: str) -> dict[str, dict[str, Any]]:
    return {r["id"]: r for r in tables[name]}


@pytest.mark.parametrize("deleted", [False, True], ids=["there", "deleted"])
@pytest.mark.parametrize("scope", ["message", "session", "project"])
@pytest.mark.parametrize("kind", list(_PINNED))
async def test_what_was_pinned_from_oscar_is_not_in_the_archive(
    app_session: AppSessionFactory, world: World, kind: str, scope: str, deleted: bool
) -> None:
    async with app_session(world.tenant) as db:
        target = await _oscar_target(db, world, kind)
        turn = await _turn(db, world, kind=kind, target=target, scope=scope)
        if kind == "run":
            # Its label is no quote, so the text itself is what counts.
            assert OSCAR in str(turn.context["turn_text"])
        assert OSCAR in json.dumps(turn.context) and str(target) in json.dumps(turn.context)
        if deleted:
            table = table_by_name(_PINNED[kind])
            await db.execute(delete(table).where(table.c.id == target))
    data = await _export(app_session, world.tenant)
    raw = gzip.decompress(data)
    _, tables = _read(data)
    assert {name for name, rows in tables.items() if OSCAR in json.dumps(rows)} == set()
    assert OSCAR.encode() not in raw
    for gone in (target, turn.run, turn.card, turn.file):
        assert str(gone).encode() not in raw
    # The conversation itself stays, whole.
    session = _by_id(tables, "chat_session")[str(turn.session)]
    assert session["pinned_refs"] == [] and session["task_id"] == str(turn.task)
    assert session["current_leaf_id"] == str(turn.answer)
    assert str(turn.task) in _by_id(tables, "task")
    assert _by_id(tables, "chat_project")[str(turn.project)]["pinned_refs"] == []
    question = _by_id(tables, "chat_message")[str(turn.question)]
    assert (question["content"], question["context_refs"]) == ("hi", [])
    answer = _by_id(tables, "chat_message")[str(turn.answer)]
    assert answer["content"] == f"{PLAIN} the answer"
    assert answer["run_id"] is None and answer["work_digest"] is None
    assert answer["parent_id"] == answer["reply_to_id"] == str(turn.question)


@pytest.mark.parametrize("kind", ["agent", "chat_session", "run", "approval", "file"])
async def test_a_turn_with_an_ordinary_pin_stays_complete(
    app_session: AppSessionFactory, world: World, kind: str
) -> None:
    async with app_session(world.tenant) as db:
        if kind == "agent":
            target = world.nora
        elif kind == "file":
            chat = world.plain["chat_session"][0]
            target = (
                await db.execute(
                    select(m.FileAttachment.id).where(m.FileAttachment.owner_id == chat)
                )
            ).scalar_one()
        else:
            target = world.plain[_PINNED[kind]][0]
        turn = await _turn(db, world, kind=kind, target=target, scope="session")
        # As it was stored: the scrub must not touch it.
        stored = json.loads(json.dumps(turn.context, default=str))
    _, tables = _read(await _export(app_session, world.tenant))
    run = _by_id(tables, "agent_run")[str(turn.run)]
    assert run["context"] == stored and run["task_id"] == str(turn.task)
    assert run["messages"][0]["content"] == stored["turn_text"]
    assert str(turn.task) in _by_id(tables, "task")
    assert str(turn.card) in _by_id(tables, "approval_request")
    assert str(turn.file) in _by_id(tables, "file_attachment")
    assert str(turn.session) in {r["session_id"] for r in tables["chat_checkpoint"]}
    assert str(turn.task) in {r["task_id"] for r in tables["tool_invocation"]}
    assert str(turn.run) in {r["run_id"] for r in tables["activity_event"]}
    [pin] = _by_id(tables, "chat_session")[str(turn.session)]["pinned_refs"]
    assert (pin["kind"], pin["id"]) == (kind, str(target))
    answer = _by_id(tables, "chat_message")[str(turn.answer)]
    assert answer["run_id"] == str(turn.run) and answer["work_digest"]


@pytest.mark.parametrize("kind", ["run", "approval", "file"])
async def test_a_pin_of_a_turn_that_stays_out_is_left_out_too(
    app_session: AppSessionFactory, world: World, kind: str
) -> None:
    """Pinned on: the second turn copies what the first one's run, card or file
    copied from Oscar."""
    async with app_session(world.tenant) as db:
        chat = await _oscar_target(db, world, "chat_session")
        first = await _turn(db, world, kind="chat_session", target=chat, scope="message")
        run = await db.get(m.AgentRun, first.run)
        assert run is not None
        run.context = {**run.context, "output": OSCAR}
        target = {"run": first.run, "approval": first.card, "file": first.file}[kind]
        await db.execute(
            update(m.ApprovalRequest)
            .where(m.ApprovalRequest.id == first.card)
            .values(title=OSCAR, detail=OSCAR)
        )
        await db.execute(
            update(m.FileAttachment).where(m.FileAttachment.id == first.file).values(filename=OSCAR)
        )
        await db.flush()
        db.expire_all()
        second = await _turn(db, world, kind=kind, target=target, scope="session")
        assert OSCAR in str(second.context["turn_text"])
    data = await _export(app_session, world.tenant)
    raw = gzip.decompress(data)
    assert OSCAR.encode() not in raw
    assert str(first.run).encode() not in raw and str(second.run).encode() not in raw


async def test_the_other_turns_of_that_chat_stay(
    app_session: AppSessionFactory, world: World
) -> None:
    """All turns of a chat share one task. What names its run is told apart, a
    tool call names the task only and goes for all of them."""
    async with app_session(world.tenant) as db:
        chat = await _oscar_target(db, world, "chat_session")
        turn = await _turn(db, world, kind="chat_session", target=chat, scope="message")
        seeded: dict[str, list[uuid.UUID]] = {}
        nora = await db.get(m.Agent, world.nora)
        assert nora is not None

        async def add(table: str, **given: Any) -> uuid.UUID:
            return await _add(db, seeded, table, PLAIN, tenant_id=world.tenant, **given)

        run = await add(
            "agent_run",
            agent_id=nora.id,
            task_id=turn.task,
            state="done",
            source="chat",
            context={"task": PLAIN, "chat_session_id": str(turn.session)},
        )

        async def card(payload: dict[str, Any]) -> uuid.UUID:
            return await add(
                "approval_request",
                agent_id=nora.id,
                department_id=nora.department_id,
                task_id=turn.task,
                action_type="tool_send",
                payload=payload,
                status="pending",
                related_links=[],
            )

        hers, nobodys = await card({"run_id": str(run)}), await card({})
        # One that says a run's words and goes on with none (`replies.class_of_run`).
        says = await card({"said_by_run": str(run)})
        oscars = await card({"said_by_run": str(turn.run)})
        await add("tool_invocation", task_id=turn.task, tool="t", args_hash="y")
    _, tables = _read(await _export(app_session, world.tenant))
    assert _by_id(tables, "agent_run")[str(run)]["task_id"] == str(turn.task)
    cards = _by_id(tables, "approval_request")
    assert str(hers) in cards and str(nobodys) not in cards
    assert str(says) in cards and str(oscars) not in cards
    assert str(turn.task) not in {r["task_id"] for r in tables["tool_invocation"]}


async def test_what_is_cut_from_a_turn_ends_before_the_pinned_text(
    app_session: AppSessionFactory, world: World
) -> None:
    """Two rows keep the start of a turn and name no run they could be left out
    with: an activity line (80 characters, `completed: ...`) and the title of
    the chat's task (200, `open_run_task`). oc8's own header is longer, even
    under an empty message."""
    async with app_session(world.tenant) as db:
        for kind in _PINNED:
            target = await _oscar_target(db, world, kind)
            turn = await _turn(db, world, kind=kind, target=target, scope="message")
            shortest = str(turn.context["task"]).replace("User: hi", "User: ", 1)
            assert OSCAR in shortest
            assert str(target) not in shortest[:200] and OSCAR not in shortest[:200], kind
            assert "[" not in shortest[:200], kind


async def test_a_restore_after_a_pinned_turn_leaves_nothing_dangling(
    app_session: AppSessionFactory, world: World
) -> None:
    async with app_session(world.tenant) as db:
        chat = await _oscar_target(db, world, "chat_session")
        turn = await _turn(db, world, kind="chat_session", target=chat, scope="session")
    data = await _export(app_session, world.tenant)
    async with app_session(world.tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=world.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
    async with app_session(world.tenant) as db:
        session = await db.get(m.ChatSession, turn.session)
        assert session is not None and session.current_leaf_id == turn.answer
        await _nothing_dangles(db, world.tenant)


async def test_a_run_whose_pin_names_no_id_stays_out(
    app_session: AppSessionFactory, world: World
) -> None:
    """Whose it was cannot be told, and a damaged pin must not end the export."""
    odd: list[Any] = [None, "", "nope", str(world.plain["agent_run"][0]).upper(), 7]
    kinds = ("run", "approval", "file", "chat_session")
    async with app_session(world.tenant) as db:
        runs = [
            m.AgentRun(
                tenant_id=world.tenant,
                agent_id=world.nora,
                state="done",
                source="chat",
                context={"context_manifest": [{"kind": kind, "id": raw}]},
            )
            for kind in kinds
            for raw in odd
        ]
        whole = m.AgentRun(
            tenant_id=world.tenant,
            agent_id=world.nora,
            state="done",
            source="chat",
            context={"context_manifest": "broken"},
        )
        db.add_all([*runs, whole])
        await db.flush()
        out, stays = {str(r.id) for r in runs}, str(whole.id)
    _, tables = _read(await _export(app_session, world.tenant))
    kept = set(_by_id(tables, "agent_run"))
    assert kept & out == set() and stays in kept


async def test_the_export_reads_without_jit_and_only_the_export(
    world: World, settings_env: None
) -> None:
    """The nested conditions look so expensive to Postgres that it compiles each
    statement first, for longer than all of them run: a minute and a half for
    300 runs with a pin. On a pooled connection the setting must end with the
    transaction."""
    now = text("SELECT current_setting('jit'), current_setting('jit_above_cost'), pg_backend_pid()")
    may_compile = (
        "SELECT current_setting('jit')::bool AND current_setting('jit_above_cost')::float >= 0"
    )
    seen: list[tuple[bool, str]] = []

    def ask(_conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        if not exporting or "set_config" in statement:
            return
        cursor.execute(may_compile)
        seen.append((cursor.fetchone()[0], statement))

    exporting = False
    engine = create_async_engine(os.environ["OC8_DATABASE_URL"], poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            event.listen(conn.sync_connection, "before_cursor_execute", ask)
            before = (await conn.execute(now)).one()
            assert before[0] == "on" and float(before[1]) >= 0, (
                "the server's default; else this shows nothing"
            )
            await conn.commit()
            for end in (conn.commit, conn.rollback):
                async with AsyncSession(conn, expire_on_commit=False) as db:
                    await db.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(world.tenant)},
                    )
                    exporting = True
                    await export_archive(db, tenant_id=world.tenant, passphrase=None)
                    exporting = False
                    await end()
                assert (await conn.execute(now)).one() == before
                await conn.rollback()
    finally:
        await engine.dispose()
    assert len(seen) > len(exported_tables())
    assert [statement[:80] for compiles, statement in seen if compiles] == []


async def test_the_card_that_lifts_a_budget_pause_stays(
    app_session: AppSessionFactory, world: World
) -> None:
    """Raised under the agent that hit the limit, which may be Oscar: figures
    only, and without it nobody can lift the pause (Ruling R51)."""
    async with app_session(world.tenant) as db:
        oscar_row = await db.get(m.Agent, world.assistant)
        assert oscar_row is not None
        for department in (None, oscar_row.department_id):
            db.add(m.Budget(tenant_id=world.tenant, department_id=department, hard_limit_tokens=0))
        await db.flush()
        await trigger_budget_hard_stop(db, tenant_id=world.tenant, breaching_agent=oscar_row)
        card = (
            await db.execute(
                select(m.ApprovalRequest).where(m.ApprovalRequest.action_type == "budget_incident")
            )
        ).scalar_one()
        card_id, department_id = card.id, card.department_id
        assert card.agent_id == world.assistant
    data = await _export(app_session, world.tenant)
    _, tables = _read(data)
    kept = _by_id(tables, "approval_request")[str(card_id)]
    # Which messengers were told: none, and every card says so.
    assert kept["payload"].pop("channel_handles") == {}
    assert kept["payload"].pop("classification") == "internal"
    assert set(kept["payload"]) == {"scope", "department_id", "usage_tokens", "hard_limit_tokens"}
    assert kept["task_id"] is None and kept["reason_context"] is None
    assert kept["related_links"] == [] and kept["record_url"] is None
    assert kept["agent_id"] in _by_id(tables, "agent")
    assert department_id is None or str(department_id) in _by_id(tables, "department")
    assert OSCAR.encode() not in gzip.decompress(data)


async def test_only_a_bare_budget_card_of_oscars_stays(
    app_session: AppSessionFactory, world: World
) -> None:
    async with app_session(world.tenant) as db:
        await db.execute(
            update(m.ApprovalRequest)
            .where(m.ApprovalRequest.agent_id == world.assistant)
            .values(action_type="budget_incident")
        )
    assert OSCAR.encode() not in gzip.decompress(await _export(app_session, world.tenant))


# ---- The guard: a new table needs a decision ----


async def test_every_exported_table_is_decided() -> None:
    """A table that joins the export is read here first: can a row of it hold
    what was said to Oscar? Then a rule in `oscar.RULES`, else the reason in
    `oscar.KEPT`."""
    decided = set(oscar.RULES) | set(oscar.KEPT)
    assert set(oscar.RULES).isdisjoint(oscar.KEPT)
    assert exported_tables() - decided == set(), "add these to backup/oscar.py"
    assert decided - exported_tables() == set(), "no longer exported"
    assert all(reason.strip() for reason in oscar.KEPT.values())


#: UUID columns that name something no chat with Oscar can be: a person, an
#: agent, a system, a setting.
_NAMES_NO_CHAT = frozenset(
    "account_id actor_member_id agent_version_id approved_by author_member_id board_id "
    "cancelled_by capa_id connection_id created_by created_by_member_id created_by_user_id "
    "credential_id current_version_id decided_by department_id event_target_credential_id "
    "event_target_oauth_connection_id expectation_by flow_id flow_run_id flow_version_id "
    "granted_by grantee_id handoff_type_id idempotency_key input_by installed_on_connect_by "
    "login_id member_id model_config_id model_override_id oauth_connection_id "
    "owner_member_id owner_user_id project_id published_by released_by resource_id role_id "
    "row_id set_by_member_id shipped_version_id skill_id skill_version_id source_department_id "
    "started_by started_by_trigger_id subject_uuid target_department_id team_lead_agent_id "
    "user_id version_id".split()
)


async def test_every_reference_to_a_filtered_table_is_decided() -> None:
    undecided = []
    for name in sorted(exported_tables()):
        rule = oscar.RULES.get(name)
        known = set(rule.omit) | set(rule.clear) | set(rule.within) if rule else set()
        for col in table_by_name(name).columns:
            if col.name in {"id", "tenant_id"} | _NAMES_NO_CHAT | known:
                continue
            if name in oscar.KEPT and col.name in ("agent_id", "owner_id"):
                continue
            if isinstance(col.type, Uuid):
                undecided.append(f"{name}.{col.name}")
    assert undecided == []


async def test_a_cleared_reference_can_be_empty() -> None:
    for name, rule in oscar.RULES.items():
        for col in rule.clear:
            assert table_by_name(name).c[col].nullable, f"{name}.{col}"


async def test_every_kind_of_pin_is_decided() -> None:
    """oc8 copies what a pin names into the turn (`chat.context`). A new kind is
    read here first: can one be Oscar's? Then `oscar.PINNED`."""
    company = {
        "agent",
        "department",
        "skill",
        "flow",
        # Never a chat's own index or its source (`chat.context.sources`).
        "knowledge_base",
        "data_source",
        "source_file",
        # A record of a connected system, whose name is not kept with the pin.
        "thing",
    }
    assert set(oscar.PINNED).isdisjoint(company)
    assert set(RESOLVERS) == set(oscar.PINNED) | company


async def test_only_a_chats_turn_has_a_manifest() -> None:
    """`oscar._quoting` reads the runs with source "chat" only. A new writer of
    the key, or a new kind of run that carries it on, has to be added there."""
    src = Path(oscar.__file__).parents[1]
    writes = re.compile(r"""["']context_manifest["']\]\s*=|["']context_manifest["']\s*:""")
    assert [
        str(f.relative_to(src)) for f in sorted(src.rglob("*.py")) if writes.search(f.read_text())
    ] == ["chat/service.py"]


_IDS = "ids of a chat, run or task are replaced (`without_oscars_ids`)"
_WITH_ROW = "words of a chat: goes with the row, whose rule finds every one of Oscar's"
_PIN = "pins with their labels: only those whose target is in the archive"
_SETTING = "settings a person or an app gave; no conversation is written here"
_FIGURE = "states, counts and names of settings; no text of a conversation"

#: Every JSON column of an exported table and why it is safe. A UUID column
#: shows what it names, a JSON one hides it: read who writes a new one first.
_JSON_COLUMNS: dict[str, dict[str, str]] = {
    "activity_event": {"i18n": _WITH_ROW},
    "agent": dict.fromkeys(
        (
            "definition",
            "narrowing",
            "narrowing_overridden_keys",
            "guardrails",
            "presentation",
            "confirmed_skills",
        ),
        _SETTING,
    ),
    "agent_batch": dict.fromkeys(("columns", "result_columns"), _WITH_ROW),
    "agent_batch_row": dict.fromkeys(("input", "result"), _WITH_ROW),
    "agent_guardrail_legacy": dict.fromkeys(
        ("narrowing", "definition", "stripped_narrowing", "stripped_definition"), _SETTING
    ),
    "agent_guardrail_rule_status": dict.fromkeys(
        ("interpretation", "detail", "check_path"), _SETTING
    ),
    "agent_rule_signal": dict.fromkeys(("value_field", "recipient_domains"), _WITH_ROW),
    "agent_rule_suggestion": dict.fromkeys(("proposal", "evidence"), _WITH_ROW),
    "agent_run": {
        "cursor": _WITH_ROW,
        "messages": _WITH_ROW,
        "context": f"{_WITH_ROW}, pinned text included; {_IDS}",
        "data_mark": f"a few keys of `context` without its texts (migration 0189); {_IDS}",
    },
    "agent_test_suite_run": {"payload": _WITH_ROW},
    "agent_tool_access": {"binding_split": _SETTING},
    "agent_version": {"payload": _SETTING},
    "api_key": {"allowed_origins": _SETTING},
    "approval_request": {
        "payload": f"{_WITH_ROW}; {_IDS}",
        "reason_context": _WITH_ROW,
        "related_links": _WITH_ROW,
    },
    "capa_installation": dict.fromkeys(("granted_permissions", "config"), _SETTING),
    "capa_version": dict.fromkeys(
        ("manifest", "permissions", "capabilities", "entry_points"), _SETTING
    ),
    "chat_message": {
        "rendered_components": f"an answer's cards, as its text; {_IDS}",
        "context_refs": _PIN,
        "parts": f"an answer's parts, as its text; {_IDS}",
    },
    "chat_project": {"pinned_refs": _PIN, "shared_with": _SETTING},
    "chat_session": {"pinned_refs": _PIN},
    "contract_binding": {"payload_map": _SETTING},
    "copilot_operation": {"configuration": _WITH_ROW},
    "copilot_profile": {"avatar": _SETTING},
    "copilot_proposal": {"result": _WITH_ROW},
    "credential": dict.fromkeys(("field_values", "secret_refs", "consolidated_from"), _SETTING),
    "dashboard_preset": {"widgets": _SETTING},
    "data_board": {"spec": _SETTING},
    "data_board_batch": {"data_rights": _WITH_ROW},
    "data_board_record": {"values": _WITH_ROW},
    "data_board_spec_version": {"spec": _SETTING},
    "data_source": {"config": f"{_SETTING}; a chat's own source goes whole", "cursor": _FIGURE},
    "department": dict.fromkeys(
        ("frame", "frame_capa_defaults", "presentation", "pending_frame_tools"), _SETTING
    ),
    "file_attachment": {"data_rights": _WITH_ROW},
    "world_note": {"data_rights": _WITH_ROW},
    "flow": {"layout": _SETTING},
    "flow_run": {
        "current_stages": _FIGURE,
        "context": f"a flow's own data; Oscar is no stage of one; {_WITH_ROW}; {_IDS}",
    },
    "flow_version": {"spec": _SETTING},
    "guardrail_modify_legacy": dict.fromkeys(("before", "after"), _SETTING),
    "handoff": dict.fromkeys(("payload", "attachments"), _WITH_ROW),
    "handoff_type": {"payload_schema": _SETTING},
    "ingestion_job": {"stats": _FIGURE},
    "integration": {"used_by": _SETTING},
    "kb_chunk": {"metadata": _WITH_ROW},
    "knowledge_base": {
        "chunking_config": _SETTING,
        "freshness": _FIGURE,
        "source_ids": _IDS,
        "index_config": _SETTING,
    },
    "knowledge_grant": {"scope": _SETTING},
    "mcp_connection": {"scopes": _SETTING, "config": _SETTING, "health": _FIGURE},
    "member_dashboard_layout": {"widgets": _SETTING},
    "memory_record": {"metadata": _WITH_ROW},
    "lost_system_name": {"target": _SETTING, "declared": _SETTING},
    "model_config": {
        "params": _SETTING,
        "fallbacks": _SETTING,
        "cost_meta": _FIGURE,
        "health": _FIGURE,
    },
    "oauth_connection": {"provider_metadata": _SETTING},
    "permission": {"constraint_expr": _SETTING},
    "second_factor": {"data": _SETTING},
    "skill_assignment": {"overrides": _SETTING},
    "skill_version": {"definition": _SETTING},
    "task": {"payload": f"{_WITH_ROW}; {_IDS}"},
    "totp_credential": {"backup_codes": _SETTING},
    "trigger": {"access_split": _SETTING, "event_config": _SETTING},
}


async def test_every_json_column_is_decided() -> None:
    found = {
        (name, col.name): col.type
        for name in exported_tables()
        for col in table_by_name(name).columns
        if isinstance(col.type, JSON)
    }
    decided = {(name, col) for name, cols in _JSON_COLUMNS.items() for col in cols}
    assert set(found) - decided == set(), "who writes it, and can it quote a chat with Oscar?"
    assert decided - set(found) == set(), "no longer exported"
    # `without_oscars_ids` looks into this type only.
    assert {k for k, type_ in found.items() if not isinstance(type_, JSONB)} == set()
    pins = {(name, col) for name, col in decided if _JSON_COLUMNS[name][col] is _PIN}
    assert pins == set(oscar.PINS.items())
    # What goes with its row needs a rule that lets rows go.
    for name, cols in _JSON_COLUMNS.items():
        if name in oscar.KEPT:
            assert not any(_WITH_ROW in why for why in cols.values()), name


async def test_when_a_member_was_last_here_is_not_in_the_archive(
    app_session: AppSessionFactory,
) -> None:
    """Otherwise a restore would bring a role from sign-in back to life."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        db.add(
            m.OrgMember(
                tenant_id=tenant,
                subject="pat",
                subject_uuid=uuid.uuid4(),
                last_token_role="member",
                last_seen_at=dt.datetime.now(dt.UTC),
            )
        )
    _manifest, tables = _read(await _export(app_session, tenant))
    (pat,) = tables["org_member"]
    assert (pat["last_token_role"], pat["last_seen_at"]) == ("member", None)
    for name, columns in oscar.EMPTIED.items():
        assert all(table_by_name(name).c[col].nullable for col in columns)


async def test_a_chosen_messenger_and_zone_are_kept_when_a_link_was_used_is_not(
    app_session: AppSessionFactory,
) -> None:
    tenant, member = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", settings={}))
        db.add(
            m.CopilotProfile(
                tenant_id=tenant, member_id=member, channel="zz_unknown", timezone="Europe/Lisbon"
            )
        )
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=tenant,
                channel="zz_unknown",
                user_id=uuid.uuid4(),
                member_id=member,
                external_id="phone",
                last_used_at=dt.datetime.now(dt.UTC),
            )
        )
    _manifest, tables = _read(await _export(app_session, tenant))
    (profile,) = tables["copilot_profile"]
    assert (profile["channel"], profile["timezone"]) == ("zz_unknown", "Europe/Lisbon")
    (link,) = tables["approval_channel_binding"]
    assert (link["external_id"], link["last_used_at"]) == ("phone", None)
