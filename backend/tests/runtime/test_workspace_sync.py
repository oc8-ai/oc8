"""sync_run_output, the host walk: turning a run's
`/workspace/output/` into durable `FileAttachment` rows. Covers the dedup
rule (same filename+size is assumed unchanged and skipped), the
newest-wins rule (a changed size gets a new row), that a rejected file
(oversized/unsupported type) is logged and skipped rather than raised."""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.runtime.workspace import output_dir, sync_run_output
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _use_tmp_session_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("OC8_RUNTIME_SESSION_ROOT", str(tmp_path))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _dept_agent_run(db: Any, tenant: uuid.UUID) -> m.AgentRun:
    dept = m.Department(tenant_id=tenant, name="Compliance", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        status="running",
        definition={},
        presentation={},
        narrowing={},
    )
    db.add(agent)
    await db.flush()
    run = m.AgentRun(tenant_id=tenant, agent_id=agent.id, state="running")
    db.add(run)
    await db.flush()
    return run


def _write_output_file(run_id: uuid.UUID, name: str, content: bytes) -> None:
    root = output_dir(run_id)
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, name), "wb") as fh:
        fh.write(content)


async def test_uploads_a_new_output_file(app_session: AppSessionFactory, minio_url: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _dept_agent_run(db, tenant)
        _write_output_file(run.id, "report.txt", b"Q3 numbers look good.")

        synced = await sync_run_output(db, tenant_id=tenant, run_id=run.id)
        assert [f.filename for f in synced] == ["report.txt"]

        row = (
            await db.execute(
                select(m.FileAttachment).where(m.FileAttachment.owner_id == run.id)
            )
        ).scalar_one()
        assert row.owner_type == "agent_run"
        assert row.tenant_id == tenant
        assert row.size_bytes == len(b"Q3 numbers look good.")
        assert row.extracted_text == "Q3 numbers look good."


async def test_a_second_pass_skips_an_unchanged_file(
    app_session: AppSessionFactory, minio_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _dept_agent_run(db, tenant)
        _write_output_file(run.id, "report.txt", b"draft one")

        first = await sync_run_output(db, tenant_id=tenant, run_id=run.id)
        assert len(first) == 1

        second = await sync_run_output(db, tenant_id=tenant, run_id=run.id)
        assert second == []

        rows = (
            (
                await db.execute(
                    select(m.FileAttachment).where(m.FileAttachment.owner_id == run.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


async def test_a_changed_size_produces_a_new_row(
    app_session: AppSessionFactory, minio_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _dept_agent_run(db, tenant)
        _write_output_file(run.id, "report.txt", b"draft one")
        await sync_run_output(db, tenant_id=tenant, run_id=run.id)

        _write_output_file(run.id, "report.txt", b"the final, longer draft")
        second = await sync_run_output(db, tenant_id=tenant, run_id=run.id)
        assert len(second) == 1

        rows = (
            (
                await db.execute(
                    select(m.FileAttachment)
                    .where(m.FileAttachment.owner_id == run.id)
                    .order_by(m.FileAttachment.created_at)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 2
        assert rows[-1].extracted_text == "the final, longer draft"


async def test_an_unsupported_content_type_is_skipped_not_raised(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _dept_agent_run(db, tenant)
        # No recognizable extension -- mimetypes.guess_type falls back to
        # application/octet-stream, which is not in ALLOWED_CONTENT_TYPES.
        _write_output_file(run.id, "data.bin", b"\x00\x01\x02")

        synced = await sync_run_output(db, tenant_id=tenant, run_id=run.id)
        assert synced == []

        rows = (
            (
                await db.execute(
                    select(m.FileAttachment).where(m.FileAttachment.owner_id == run.id)
                )
            )
            .scalars()
            .all()
        )
        assert rows == []


async def test_an_empty_or_missing_output_dir_yields_nothing(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _dept_agent_run(db, tenant)
        synced = await sync_run_output(db, tenant_id=tenant, run_id=run.id)
        assert synced == []


async def test_only_files_of_the_run_itself_are_read(
    app_session: AppSessionFactory, minio_url: str, tmp_path: Path
) -> None:
    """The sandbox writes this folder: a link in it leads through the worker's files."""
    secret = tmp_path / "elsewhere"
    secret.mkdir()
    (secret / "secret.txt").write_text("GEHEIM")
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _dept_agent_run(db, tenant)
        _write_output_file(run.id, "report.txt", b"ours")
        root = Path(output_dir(run.id))
        (root / "sub").mkdir()
        (root / "sub" / "more.txt").write_text("ours too")
        (root / "file.txt").symlink_to(secret / "secret.txt")
        (root / "folder").symlink_to(secret)
        os.mkfifo(root / "pipe.txt")

        synced = await asyncio.wait_for(
            sync_run_output(db, tenant_id=tenant, run_id=run.id), timeout=20
        )
        assert sorted(f.filename for f in synced) == ["report.txt", "sub/more.txt"]

        other = await _dept_agent_run(db, tenant)
        os.mkdir(os.path.dirname(output_dir(other.id)))
        os.symlink(secret, output_dir(other.id))
        assert await sync_run_output(db, tenant_id=tenant, run_id=other.id) == []


async def test_what_can_not_be_read_costs_only_itself(
    app_session: AppSessionFactory, minio_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _dept_agent_run(db, tenant)
        root = Path(output_dir(run.id))
        for name in ("a.txt", "shut/b.txt", "open/c.txt", "file.txt"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(name)
        (root / "file.txt").chmod(0)
        (root / "shut").chmod(0)
        try:
            synced = await sync_run_output(db, tenant_id=tenant, run_id=run.id)
        finally:
            (root / "shut").chmod(0o700)
        assert sorted(f.filename for f in synced) == ["a.txt", "open/c.txt"]
        assert "output/shut" in caplog.text and "output/file.txt" in caplog.text


async def test_a_file_that_lies_too_deep_is_left_out_and_said(
    app_session: AppSessionFactory, minio_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        run = await _dept_agent_run(db, tenant)
        for depth in (7, 8):
            folder = Path(output_dir(run.id), *"abcdefgh"[:depth])
            os.makedirs(folder, exist_ok=True)
            (folder / "f.txt").write_text("x" * depth)
        synced = await sync_run_output(db, tenant_id=tenant, run_id=run.id)
        assert [f.filename for f in synced] == ["a/b/c/d/e/f/g/f.txt"]
        assert "lie too deep" in caplog.text


async def test_no_more_is_read_than_a_pass_may_read(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("oc8.runtime.workspace.MAX_ATTACHMENT_BYTES", 100)
    monkeypatch.setattr(get_settings(), "run_output_pass_max_bytes", 250)
    monkeypatch.setattr(get_settings(), "run_output_max_files", 3)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        for sizes, kept in (([101, 5], [5]), ([90] * 3, [90] * 2), ([1] * 5, [1] * 3)):
            run = await _dept_agent_run(db, tenant)
            for number, size in enumerate(sizes):
                _write_output_file(run.id, f"{number}.txt", b"x" * size)
            caplog.clear()
            synced = await sync_run_output(db, tenant_id=tenant, run_id=run.id)
            assert [f.size_bytes for f in synced] == kept
            assert "too large or too many" in caplog.text
