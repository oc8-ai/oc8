"""The files of the conversation an isolated run answers land in its
`/workspace/input/` on the run's first leg (`oc8.runtime.input_files`): the
original bytes, under safe and unique names, within a cap -- and never a file
of another chat, of another branch or one not sent yet."""

from __future__ import annotations

import io
import tarfile
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.config import get_settings
from oc8.runtime.input_files import InputFiles, input_note, run_input_files
from oc8.runtime.isolated import DockerIsolatedRuntime
from oc8.storage.attachments import store_attachment_bytes
from tests.chat.test_edit_and_switch import _client, _new_chat, _post, _seed_agent, _token
from tests.conftest import AppSessionFactory
from tests.runtime.test_isolated_runtime_workspace import _SpyDriver

pytestmark = pytest.mark.asyncio

PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


async def _upload(c: Any, tenant: uuid.UUID, sid: str, name: str, body: bytes, ctype: str) -> str:
    r = await c.post(
        f"/api/v1/chat/sessions/{sid}/attachments",
        files={"file": (name, io.BytesIO(body), ctype)},
        headers=_token(tenant),
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _run(app_session: AppSessionFactory, tenant: uuid.UUID, run_id: str) -> m.AgentRun:
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, uuid.UUID(run_id))
        assert run is not None
        return run


async def _inputs(app_session: AppSessionFactory, tenant: uuid.UUID, run_id: str) -> Any:
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, uuid.UUID(run_id))
        assert run is not None
        return await run_input_files(db, run=run)


async def _execute(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
    task_text: str = "mach eine Präsentation",
) -> _SpyDriver:
    driver = _SpyDriver()
    monkeypatch.setattr("oc8.runtime.isolated.get_sandbox_driver", lambda: driver)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, uuid.UUID(run_id))
        assert run is not None
        agent = await db.get(m.Agent, run.agent_id)
        assert agent is not None
        await DockerIsolatedRuntime().execute(
            db, agent=agent, task_text=task_text, tenant_id=tenant, run_id=run.id
        )
    return driver


def _seeded(seed: bytes | None) -> dict[str, bytes]:
    if seed is None:
        return {}
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(seed)) as tar:
        for member in tar.getmembers():
            if member.isfile():
                fh = tar.extractfile(member)
                assert fh is not None
                out[member.name] = fh.read()
    return out


async def _instruction_file(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID, name: str, raw: bytes
) -> None:
    async with app_session(tenant) as db:
        await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_instructions",
            owner_id=agent_id,
            filename=name,
            raw=raw,
            content_type="text/plain",
        )


async def test_the_conversations_attachments_land_in_workspace_input(
    app_session: AppSessionFactory,
    redis_url: str,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.uuid4()
    agent_id = await _seed_agent(app_session, tenant)
    deck = b"PK\x03\x04 not really a deck, but its own bytes"
    logo = b"\x89PNG\r\n\x1a\n logo"
    await _instruction_file(app_session, tenant, agent_id, "styleguide.txt", b"use blue")
    async with _client() as c:
        sid = await _new_chat(c, tenant, agent_id)
        first = await _upload(c, tenant, sid, "Q3.pptx", deck, PPTX)
        turn1 = await _post(c, tenant, sid, "hier die alte", attachmentIds=[first])
        from tests.chat.test_edit_and_switch import _answer

        await _answer(app_session, tenant, turn1["runId"], "ok")
        second = await _upload(c, tenant, sid, "logo.png", logo, "image/png")
        turn = await _post(c, tenant, sid, "mach eine neue", attachmentIds=[second])

    driver = await _execute(app_session, tenant, turn["runId"], monkeypatch)

    files = _seeded(driver.spec.seed)
    assert files["workspace/input/Q3.pptx"] == deck
    assert files["workspace/input/logo.png"] == logo
    assert files["workspace/input/styleguide.txt"] == b"use blue"
    run = await _run(app_session, tenant, turn["runId"])
    # The agent is told what is there.
    assert "/workspace/input/" in run.context["task"]
    assert "Q3.pptx" in run.context["task"]


async def test_another_sessions_files_are_never_seeded(
    app_session: AppSessionFactory, redis_url: str, minio_url: str
) -> None:
    tenant = uuid.uuid4()
    agent_id = await _seed_agent(app_session, tenant)
    async with _client() as c:
        other = await _new_chat(c, tenant, agent_id)
        other_file = await _upload(c, tenant, other, "other.docx", b"other", "text/plain")
        await _post(c, tenant, other, "see", attachmentIds=[other_file])
        mine = await _new_chat(c, tenant, agent_id)
        mine_file = await _upload(c, tenant, mine, "mine.txt", b"mine", "text/plain")
        turn = await _post(c, tenant, mine, "see", attachmentIds=[mine_file])
        # Uploaded to this chat, but not sent with any turn yet.
        await _upload(c, tenant, mine, "draft.txt", b"draft", "text/plain")

    inputs = await _inputs(app_session, tenant, turn["runId"])

    assert inputs.files == {"mine.txt": b"mine"}
    assert inputs.skipped == []


async def test_a_run_of_no_chat_gets_only_the_instruction_files(
    app_session: AppSessionFactory, minio_url: str
) -> None:
    tenant = uuid.uuid4()
    agent_id = await _seed_agent(app_session, tenant)
    await _instruction_file(app_session, tenant, agent_id, "faq.txt", b"faq")
    async with app_session(tenant) as db:
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent_id,
            state="running",
            # Names a chat, but is no chat turn of its owner.
            context={"task": "x", "chat_session_id": str(uuid.uuid4())},
        )
        db.add(run)
        await db.flush()
        inputs = await run_input_files(db, run=run)
    assert inputs.files == {"faq.txt": b"faq"}


async def test_names_are_made_safe_and_unique(
    app_session: AppSessionFactory, redis_url: str, minio_url: str
) -> None:
    tenant = uuid.uuid4()
    agent_id = await _seed_agent(app_session, tenant)
    async with _client() as c:
        sid = await _new_chat(c, tenant, agent_id)
        turn = await _post(c, tenant, sid, "see")
    run = await _run(app_session, tenant, turn["runId"])
    message_id = uuid.UUID(str(run.context["reply_to_message_id"]))
    async with app_session(tenant) as db:
        for name, raw in [
            ("../x.docx", b"x"),
            ("a/b.xlsx", b"b"),
            ("report.pptx", b"r1"),
            ("report.pptx", b"r2"),
            ("..", b"dots"),
        ]:
            await store_attachment_bytes(
                db,
                tenant_id=tenant,
                owner_type="chat_message",
                owner_id=message_id,
                filename=name,
                raw=raw,
                content_type="text/plain",
            )

    inputs = await _inputs(app_session, tenant, turn["runId"])

    assert set(inputs.files) == {"x.docx", "b.xlsx", "report.pptx", "report (2).pptx", "file"}
    assert {inputs.files["report.pptx"], inputs.files["report (2).pptx"]} == {b"r1", b"r2"}
    assert all("/" not in name and name not in (".", "..") for name in inputs.files)


async def test_files_over_the_cap_are_skipped_and_named(
    app_session: AppSessionFactory,
    redis_url: str,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.uuid4()
    agent_id = await _seed_agent(app_session, tenant)
    async with _client() as c:
        sid = await _new_chat(c, tenant, agent_id)
        old = await _upload(c, tenant, sid, "old.txt", b"o" * 60, "text/plain")
        t1 = await _post(c, tenant, sid, "one", attachmentIds=[old])
        from tests.chat.test_edit_and_switch import _answer

        await _answer(app_session, tenant, t1["runId"], "ok")
        big = await _upload(c, tenant, sid, "big.txt", b"b" * 60, "text/plain")
        small = await _upload(c, tenant, sid, "small.txt", b"s" * 30, "text/plain")
        tiny = await _upload(c, tenant, sid, "tiny.txt", b"t", "text/plain")
        turn = await _post(c, tenant, sid, "two", attachmentIds=[big, small, tiny])

    monkeypatch.setattr(get_settings(), "run_input_max_bytes", 100)
    inputs = await _inputs(app_session, tenant, turn["runId"])
    # Newest first: the latest turn's files fit (91 bytes), the older one not.
    assert set(inputs.files) == {"big.txt", "small.txt", "tiny.txt"}
    assert len(inputs.skipped) == 1 and inputs.skipped[0].startswith("old.txt (")

    monkeypatch.setattr(get_settings(), "run_input_max_bytes", 10_000)
    monkeypatch.setattr(get_settings(), "run_input_max_files", 2)
    inputs = await _inputs(app_session, tenant, turn["runId"])
    assert len(inputs.files) == 2
    assert len(inputs.skipped) == 2

    # The run's first prompt names what was left out, and why.
    driver = await _execute(app_session, tenant, turn["runId"], monkeypatch)
    seeded = _seeded(driver.spec.seed)
    assert len([n for n in seeded if n.startswith("workspace/input/")]) == 2
    run = await _run(app_session, tenant, turn["runId"])
    note = run.context["task"]
    assert all(entry in note for entry in inputs.skipped)
    assert "not put into /workspace/input/" in note


async def test_a_resumed_leg_does_not_seed_again(
    app_session: AppSessionFactory,
    redis_url: str,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leg 1 seeds the input (and, like here, may save no workspace at all);
    leg 2 must not put the files back nor repeat the note."""
    tenant = uuid.uuid4()
    agent_id = await _seed_agent(app_session, tenant)
    async with _client() as c:
        sid = await _new_chat(c, tenant, agent_id)
        fid = await _upload(c, tenant, sid, "brief.txt", b"brief", "text/plain")
        turn = await _post(c, tenant, sid, "see", attachmentIds=[fid])

    leg1 = await _execute(app_session, tenant, turn["runId"], monkeypatch)
    assert "workspace/input/brief.txt" in _seeded(leg1.spec.seed)

    leg2 = await _execute(app_session, tenant, turn["runId"], monkeypatch, task_text="weiter")
    assert not any(n.startswith("workspace/input") for n in _seeded(leg2.spec.seed))
    run = await _run(app_session, tenant, turn["runId"])
    assert run.context["task"] == "weiter"


async def test_the_note_names_at_most_twenty_left_out_files_each_on_one_line() -> None:
    long = "x" * 300 + ".pptx"
    inputs = InputFiles(
        files={long: b"d", "a\u2028b.txt": b"t"},
        skipped=[f"f{i}.txt (could not be read)" for i in range(25)],
    )

    note = input_note(inputs)

    assert note is not None
    lines = note.split("\n")
    assert len(lines) == 2
    # Each name bounded and on one line.
    assert long not in note and "x" * 119 + "…" in lines[0]
    assert "a b.txt" in lines[0]
    # Twenty named, the rest counted.
    assert "f19.txt" in lines[1] and "f20.txt" not in lines[1]
    assert lines[1].endswith("; and 5 more.")


def test_a_unique_name_stays_within_the_name_cap() -> None:
    """The " (2)" suffix shortens the stem rather than going over the cap,
    and keeps the extension."""
    from oc8.runtime.input_files import unique_input_name
    from oc8.runtime.workspace import MAX_OUTPUT_SEGMENT_BYTES

    long_name = "ä" * 400 + ".pptx"
    first = unique_input_name(long_name, set())
    assert len(first.encode()) <= MAX_OUTPUT_SEGMENT_BYTES
    taken = {first}
    for _ in range(12):
        name = unique_input_name(long_name, taken)
        assert name not in taken
        assert name.endswith(".pptx")
        assert len(name.encode()) <= MAX_OUTPUT_SEGMENT_BYTES
        taken.add(name)
    assert unique_input_name("report.pdf", {"report.pdf"}) == "report (2).pdf"
