"""The batch API: upload, edit, controls, rows, audited downloads."""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from oc8 import config
from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.auth import get_identity_provider
from oc8.authz.scope import subject_uuid_for
from oc8.main import create_app
from oc8.storage import s3
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url", "minio_url")]

_CSV = "Company,Country\n" + "\n".join(f"Co {i},DE" for i in range(7)) + "\n"


@dataclass(frozen=True)
class _World:
    tenant: uuid.UUID
    agent: uuid.UUID
    anna: uuid.UUID  # member id of the operator who creates batches
    private_agent: uuid.UUID  # an agent of anna's personal department


_ROLES = {"anna": "operator", "ben": "operator", "vera": "auditor", "root": "org_admin"}


def _h(world: _World, subject: str) -> dict[str, str]:
    token = get_identity_provider().mint(
        tenant_id=world.tenant, subject=subject, role=_ROLES[subject]
    )
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _world(app_session: AppSessionFactory, **agent: object) -> _World:
    """A published agent. `anna` and `ben` are operators (run:view, start and
    control), `vera` an auditor (run:view only), `root` an org admin. Anna also
    owns a personal department with one agent, which nobody else reaches."""
    built = await _make_agent(app_session, status="idle", **agent)
    tenant = built.tenant_id
    async with app_session(tenant) as db:
        ids: dict[str, uuid.UUID] = {}
        for subject in ("anna", "ben", "vera", "root"):
            member = m.OrgMember(
                tenant_id=tenant,
                subject=subject,
                subject_uuid=subject_uuid_for(subject),
                display_name=subject.title(),
            )
            db.add(member)
            await db.flush()
            ids[subject] = member.id
        personal = m.Department(
            tenant_id=tenant,
            name="Anna",
            frame={"closed": True},
            kind="personal",
            owner_member_id=ids["anna"],
        )
        db.add(personal)
        await db.flush()
        private = m.Agent(tenant_id=tenant, department_id=personal.id, name="Pia", status="idle")
        db.add(private)
        await db.flush()
    return _World(tenant=tenant, agent=built.id, anna=ids["anna"], private_agent=private.id)


async def _batch(
    app_session: AppSessionFactory,
    world: _World,
    *,
    status: str = "ready",
    rows: int = 3,
    instruction: str = "Rate {{Company}}",
    result_columns: list[dict] | None = None,
    version_id: uuid.UUID | None = None,
    agent: uuid.UUID | None = None,
) -> uuid.UUID:
    async with app_session(world.tenant) as db:
        batch = m.AgentBatch(
            tenant_id=world.tenant,
            agent_id=agent or world.agent,
            created_by=world.anna,
            name="Leads",
            status=status,
            instruction=instruction,
            columns=["Company"],
            result_columns=(
                [{"name": "Score", "description": "1-5", "type": "number"}]
                if result_columns is None
                else result_columns
            ),
            token_cap=1_000_000,
            agent_version_id=version_id,
            source_key=f"{world.tenant}/agent_batch/x/leads.csv",
            source_filename="leads.csv",
            source_content_type="text/csv",
            row_count=rows,
        )
        db.add(batch)
        await db.flush()
        for i in range(rows):
            db.add(
                m.AgentBatchRow(
                    tenant_id=world.tenant,
                    batch_id=batch.id,
                    row_index=i,
                    input={"Company": f"Co {i}"},
                )
            )
        await db.flush()
        return batch.id


async def _upload(client: AsyncClient, world: _World, body: bytes, name: str = "leads.csv", **kw):
    return await client.post(
        f"/api/v1/agents/{world.agent}/batches",
        files={"file": (name, body, "text/csv")},
        headers=_h(world, "anna"),
        **kw,
    )


async def test_upload_parses_and_previews(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    async with _http() as client:
        res = await _upload(client, world, _CSV.encode())
        assert res.status_code == 201, res.text
        body = res.json()
        assert body["rowCount"] == 7
        assert len(body["preview"]) == 5
        assert body["name"] == "leads"
        assert body["status"] == "draft"
        assert body["columns"] == ["Company", "Country"]
        assert body["tokenCap"] == 50_000 * 7
        assert body["mayEdit"] is True and body["mayControl"] is True
        assert body["createdBy"]["name"] == "Anna"
        stored = await s3.get_object(f"{world.tenant}/agent_batch/{body['id']}/leads.csv")
        assert stored == _CSV.encode()
        src = await client.get(
            f"/api/v1/agents/{world.agent}/batches/{body['id']}/source",
            headers=_h(world, "anna"),
        )
        assert src.status_code == 200 and src.content == _CSV.encode()
        listed = await client.get(
            f"/api/v1/agents/{world.agent}/batches", headers=_h(world, "anna")
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["available"] is True
        assert listed.json()["mayStart"] is True
        assert [b["id"] for b in listed.json()["batches"]] == [body["id"]]
        assert listed.json()["batches"][0]["counts"]["queued"] == 7


async def test_upload_refusals(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    async with _http() as client:
        big = await _upload(client, world, b"a,b\n" + b"x" * (6 * 1024 * 1024))
        assert big.status_code == 413, big.text
        assert big.json()["detail"]["error"] == "too_large"
        xls = await _upload(client, world, b"whatever", name="leads.xls")
        assert xls.status_code == 422, xls.text
        assert xls.json()["detail"]["error"] == "unsupported_type"
    bare = await _world(app_session)
    async with app_session(bare.tenant) as db:
        agent = await db.get(m.Agent, bare.agent)
        assert agent is not None
        agent.current_version_id = None
        await db.flush()
    async with _http() as client:
        res = await _upload(client, bare, _CSV.encode())
        assert res.status_code == 409, res.text
        assert res.json()["detail"] == {"error": "batch_unavailable", "reason": "unpublished"}


async def test_patch_rejects_unknown_columns(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="draft")
    async with _http() as client:
        url = f"/api/v1/agents/{world.agent}/batches/{bid}"
        res = await client.patch(url, json={"instruction": "{{Nope}}"}, headers=_h(world, "anna"))
        assert res.status_code == 422, res.text
        assert res.json()["detail"] == {"error": "unknown_columns", "columns": ["Nope"]}
        bad = await client.patch(
            url, json={"resultColumns": [{"name": "Company"}]}, headers=_h(world, "anna")
        )
        assert bad.status_code == 422
        assert bad.json()["detail"]["error"] == "result_columns_invalid"
        ok = await client.patch(
            url,
            json={"instruction": "Check {{Company}}", "tokenCap": 5000},
            headers=_h(world, "anna"),
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["instruction"] == "Check {{Company}}"
        assert ok.json()["tokenCap"] == 5000
        low = await client.patch(url, json={"tokenCap": 10}, headers=_h(world, "anna"))
        assert low.status_code == 422
        high = await client.patch(url, json={"tokenCap": 100_000_001}, headers=_h(world, "anna"))
        assert high.status_code == 422
        top = await client.patch(url, json={"tokenCap": 100_000_000}, headers=_h(world, "anna"))
        assert top.status_code == 200


async def test_a_change_in_ready_returns_to_draft(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="ready")
    async with _http() as client:
        res = await client.patch(
            f"/api/v1/agents/{world.agent}/batches/{bid}",
            json={"instruction": "Judge {{Company}}"},
            headers=_h(world, "anna"),
        )
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "draft"
    running = await _batch(app_session, world, status="running")
    async with _http() as client:
        res = await client.patch(
            f"/api/v1/agents/{world.agent}/batches/{running}",
            json={"instruction": "x"},
            headers=_h(world, "anna"),
        )
        assert res.status_code == 409
        assert res.json()["detail"]["error"] == "invalid_state"


async def test_only_the_creator_edits_and_starts(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="ready")
    url = f"/api/v1/agents/{world.agent}/batches/{bid}"
    async with _http() as client:
        patch = await client.patch(url, json={"name": "Mine"}, headers=_h(world, "ben"))
        assert patch.status_code == 403, patch.text
        assert patch.json()["detail"]["error"] == "not_your_batch"
        start = await client.post(f"{url}/start", json={}, headers=_h(world, "ben"))
        assert start.status_code == 403, start.text
        seen = await client.get(url, headers=_h(world, "ben"))
        assert seen.status_code == 200, seen.text
        # An operator holds run:control, so may stop it; only anna edits.
        assert seen.json()["mayControl"] is True
        assert seen.json()["mayEdit"] is False
        reader = await client.get(url, headers=_h(world, "vera"))
        assert reader.json()["mayControl"] is False


async def test_admin_may_cancel_someone_elses_batch(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="running")
    url = f"/api/v1/agents/{world.agent}/batches/{bid}/cancel"
    async with _http() as client:
        denied = await client.post(url, headers=_h(world, "vera"))
        assert denied.status_code == 403, denied.text
        res = await client.post(url, headers=_h(world, "root"))
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "cancelled"
        assert res.json()["counts"]["skipped"] == 3
        again = await client.post(url, headers=_h(world, "root"))
        assert again.status_code == 409
        assert again.json()["detail"]["error"] == "invalid_state"
    async with app_session(world.tenant) as db:
        events = (
            (
                await db.execute(
                    select(m.AuditEvent).where(m.AuditEvent.action == "agent_batch.cancel")
                )
            )
            .scalars()
            .all()
        )
        assert len(events) == 1


async def test_viewer_without_run_reach_gets_404(app_session: AppSessionFactory) -> None:
    """An agent of somebody's personal department is outside everyone else's
    reach, an admin's included."""
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="completed", agent=world.private_agent)
    base = f"/api/v1/agents/{world.private_agent}/batches"
    async with _http() as client:
        for path in ("", f"/{bid}", f"/{bid}/download", f"/{bid}/rows", f"/{bid}/source"):
            res = await client.get(base + path, headers=_h(world, "root"))
            assert res.status_code == 404, (path, res.text)


async def test_batch_of_another_agent_is_404(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world)
    async with app_session(world.tenant) as db:
        other = m.Agent(
            tenant_id=world.tenant,
            department_id=(await db.get(m.Agent, world.agent)).department_id,  # type: ignore[union-attr]
            name="Other agent",
        )
        db.add(other)
        await db.flush()
        other_id = other.id
    async with _http() as client:
        res = await client.get(
            f"/api/v1/agents/{other_id}/batches/{bid}", headers=_h(world, "root")
        )
        assert res.status_code == 404


async def test_start_reports_version_changed(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        agent = await db.get(m.Agent, world.agent)
        assert agent is not None
        v1 = agent.current_version_id
    bid = await _batch(app_session, world, status="ready", version_id=v1)
    async with app_session(world.tenant) as db:
        agent = await db.get(m.Agent, world.agent)
        assert agent is not None
        agent.mission = "A new mission"
        await db.flush()
        await publish_version(db, agent, origin="system")
    url = f"/api/v1/agents/{world.agent}/batches/{bid}/start"
    async with _http() as client:
        res = await client.post(url, json={}, headers=_h(world, "anna"))
        assert res.status_code == 409, res.text
        assert res.json()["detail"] == {
            "error": "version_changed",
            "rehearsedVersion": 1,
            "currentVersion": 2,
        }
        kept = await client.post(
            url, json={"keepRehearsedVersion": True}, headers=_h(world, "anna")
        )
        assert kept.status_code == 200, kept.text
        assert kept.json()["status"] == "running"
        assert kept.json()["versionNo"] == 1
        assert kept.json()["currentVersionNo"] == 2
    async with app_session(world.tenant) as db:
        events = (
            (
                await db.execute(
                    select(m.AuditEvent).where(m.AuditEvent.action == "agent_batch.start")
                )
            )
            .scalars()
            .all()
        )
        assert len(events) == 1


async def test_start_reports_incomplete(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="draft", result_columns=[])
    async with _http() as client:
        res = await client.post(
            f"/api/v1/agents/{world.agent}/batches/{bid}/start", json={}, headers=_h(world, "anna")
        )
        assert res.status_code == 409, res.text
        assert res.json()["detail"]["error"] == "batch_incomplete"
        assert res.json()["detail"]["errors"]


async def test_download_is_audited_and_aligned(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Run links point at the configured public URL, never at whatever Origin
    # the request claims.
    monkeypatch.setattr(config.get_settings(), "frontend_base_url", "https://app.example/")
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="completed", rows=3)
    async with app_session(world.tenant) as db:
        run = m.AgentRun(tenant_id=world.tenant, agent_id=world.agent, state="done", source="batch")
        db.add(run)
        await db.flush()
        rows = (
            (
                await db.execute(
                    select(m.AgentBatchRow)
                    .where(m.AgentBatchRow.batch_id == bid)
                    .order_by(m.AgentBatchRow.row_index.desc())
                )
            )
            .scalars()
            .all()
        )
        for row in rows:  # touched newest-first: storage order is not row order
            row.status = "done" if row.row_index != 1 else "failed"
            row.result = {"Score": row.row_index + 10} if row.row_index != 1 else None
            row.error = "boom" if row.row_index == 1 else None
            row.agent_run_id = run.id
        run_id = run.id
        await db.flush()
    async with _http() as client:
        res = await client.get(
            f"/api/v1/agents/{world.agent}/batches/{bid}/download?format=csv",
            headers={**_h(world, "vera"), "Origin": "https://evil.example"},
        )
        assert res.status_code == 200, res.text
        assert res.headers["content-disposition"].startswith(
            'attachment; filename="Leads-results.csv"'
        )
        table = list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"))))
        assert table[0] == ["Company", "Score", "Status", "Error", "Run"]
        assert [r[0] for r in table[1:]] == ["Co 0", "Co 1", "Co 2"]
        assert [r[1] for r in table[1:]] == ["10", "", "12"]
        assert [r[2] for r in table[1:]] == ["done", "failed", "done"]
        assert table[1][4] == f"https://app.example/agents/{world.agent}?tab=livelog&runId={run_id}"
        xlsx = await client.get(
            f"/api/v1/agents/{world.agent}/batches/{bid}/download", headers=_h(world, "vera")
        )
        assert xlsx.status_code == 200
        assert xlsx.headers["content-disposition"].startswith(
            'attachment; filename="Leads-results.xlsx"'
        )
    async with app_session(world.tenant) as db:
        events = (
            (
                await db.execute(
                    select(m.AuditEvent).where(m.AuditEvent.action == "agent_batch.download")
                )
            )
            .scalars()
            .all()
        )
        assert len(events) == 2


async def test_rows_are_paged_and_filtered(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="running", rows=5)
    async with _http() as client:
        res = await client.get(
            f"/api/v1/agents/{world.agent}/batches/{bid}/rows?limit=2&offset=1",
            headers=_h(world, "vera"),
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["totalCount"] == 5
        assert [r["index"] for r in body["items"]] == [2, 3]
        assert body["items"][0]["input"] == {"Company": "Co 1"}
        none = await client.get(
            f"/api/v1/agents/{world.agent}/batches/{bid}/rows?status=done",
            headers=_h(world, "vera"),
        )
        assert none.json()["totalCount"] == 0


async def test_a_waiting_row_names_what_it_waits_on(app_session: AppSessionFactory) -> None:
    """A waiting row carries the id of the approval or question it waits on,
    so the Batch tab can open that item itself."""
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="running", rows=3)
    async with app_session(world.tenant) as db:
        task = m.Task(
            tenant_id=world.tenant,
            department_id=(await db.get(m.Agent, world.agent)).department_id,
            assigned_agent_id=world.agent,
            title="Rate",
        )
        db.add(task)
        await db.flush()
        approving = m.AgentRun(
            tenant_id=world.tenant,
            agent_id=world.agent,
            state="waiting_for_approval",
            source="batch",
            task_id=task.id,
        )
        asking = m.AgentRun(
            tenant_id=world.tenant, agent_id=world.agent, state="waiting_for_input", source="batch"
        )
        db.add_all([approving, asking])
        await db.flush()
        card = m.ApprovalRequest(
            tenant_id=world.tenant,
            agent_id=world.agent,
            task_id=task.id,
            action_type="tool_send",
            status="pending",
            payload={"tool": "send_mail", "arguments": {}, "run_id": str(approving.id)},
        )
        question = m.Clarification(
            tenant_id=world.tenant,
            run_id=asking.id,
            agent_id=world.agent,
            question="Which Acme?",
            status="open",
        )
        db.add_all([card, question])
        await db.flush()
        rows = (
            (
                await db.execute(
                    select(m.AgentBatchRow)
                    .where(m.AgentBatchRow.batch_id == bid)
                    .order_by(m.AgentBatchRow.row_index)
                )
            )
            .scalars()
            .all()
        )
        rows[0].status, rows[0].agent_run_id = "waiting", approving.id
        rows[1].status, rows[1].agent_run_id = "waiting", asking.id
        card_id, question_id = str(card.id), str(question.id)
    async with _http() as client:
        res = await client.get(
            f"/api/v1/agents/{world.agent}/batches/{bid}/rows", headers=_h(world, "vera")
        )
        assert res.status_code == 200, res.text
    items = res.json()["items"]
    assert [(i["waitingFor"], i["waitingOnId"]) for i in items] == [
        ("approval", card_id),
        ("input", question_id),
        (None, None),
    ]


async def test_history_filter_by_source(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        batch_run = m.AgentRun(
            tenant_id=world.tenant, agent_id=world.agent, state="done", source="batch"
        )
        other = m.AgentRun(
            tenant_id=world.tenant, agent_id=world.agent, state="done", source="manual"
        )
        db.add_all([batch_run, other])
        await db.flush()
        batch_id = str(batch_run.id)
    async with _http() as client:
        res = await client.get(
            f"/api/v1/agents/{world.agent}/runs?source=batch", headers=_h(world, "vera")
        )
        assert res.status_code == 200, res.text
        assert [r["id"] for r in res.json()["items"]] == [batch_id]
        both = await client.get(f"/api/v1/agents/{world.agent}/runs", headers=_h(world, "vera"))
        assert both.json()["totalCount"] == 2


async def test_run_links_fall_back_to_the_request_without_a_public_url(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.get_settings(), "frontend_base_url", "")
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="completed", rows=1)
    async with app_session(world.tenant) as db:
        run = m.AgentRun(tenant_id=world.tenant, agent_id=world.agent, state="done", source="batch")
        db.add(run)
        await db.flush()
        row = (
            await db.execute(select(m.AgentBatchRow).where(m.AgentBatchRow.batch_id == bid))
        ).scalar_one()
        row.agent_run_id = run.id
        run_id = run.id
    async with _http() as client:
        res = await client.get(
            f"/api/v1/agents/{world.agent}/batches/{bid}/download?format=csv",
            headers={**_h(world, "vera"), "Origin": "https://evil.example"},
        )
        assert res.status_code == 200, res.text
    table = list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"))))
    assert table[1][-1] == f"http://t/agents/{world.agent}?tab=livelog&runId={run_id}"


async def test_the_ascii_file_name_transliterates(app_session: AppSessionFactory) -> None:
    """The plain `filename` a browser without RFC 6266 falls back to reads
    like the real name: umlauts spelled out, accents dropped, the rest `_`."""
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="completed")
    async with app_session(world.tenant) as db:
        batch = await db.get(m.AgentBatch, bid)
        assert batch is not None
        batch.name = "Prüfung Größe \u2013 Köln"
        batch.source_filename = "A\u0308rger café.csv"  # decomposed, as macOS names files
        batch.source_key = f"{world.tenant}/agent_batch/{bid}/src.csv"
        await db.flush()
    await s3.put_object(f"{world.tenant}/agent_batch/{bid}/src.csv", b"a\n1\n", "text/csv")
    base = f"/api/v1/agents/{world.agent}/batches/{bid}"
    async with _http() as client:
        results = await client.get(f"{base}/download?format=csv", headers=_h(world, "vera"))
        source = await client.get(f"{base}/source", headers=_h(world, "vera"))
    assert results.headers["content-disposition"].startswith(
        'attachment; filename="Pruefung Groesse _ Koeln-results.csv"; '
    )
    assert source.headers["content-disposition"].startswith(
        'attachment; filename="Aerger cafe.csv"; '
    )


async def test_the_ascii_file_name_cannot_break_out_of_its_quotes(
    app_session: AppSessionFactory,
) -> None:
    """Compatibility characters decompose into ones the name was cleaned of
    (fullwidth quote, backslash and semicolon): the ASCII fallback is
    cleaned after spelling it out, so the header keeps its two quotes."""
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="completed")
    async with app_session(world.tenant) as db:
        batch = await db.get(m.AgentBatch, bid)
        assert batch is not None
        batch.name = 'Leads\uff02; evil=\uff3cx\uff1b\r\n"y'
        batch.source_filename = "a\uff02b\uff3cc\uff1bd\re.csv"
        batch.source_key = f"{world.tenant}/agent_batch/{bid}/src.csv"
        await db.flush()
    await s3.put_object(f"{world.tenant}/agent_batch/{bid}/src.csv", b"a\n1\n", "text/csv")
    base = f"/api/v1/agents/{world.agent}/batches/{bid}"
    async with _http() as client:
        for url in (f"{base}/download?format=csv", f"{base}/source"):
            res = await client.get(url, headers=_h(world, "vera"))
            assert res.status_code == 200, (url, res.text)
            header = res.headers["content-disposition"]
            plain = header.split("; filename*=", 1)[0]
            assert plain.count('"') == 2, header
            assert header.count('"') == 2, header
            for bad in ("\r", "\n", "\\"):
                assert bad not in header, header
            assert ";" not in plain.removeprefix("attachment;"), header


async def test_downloads_survive_a_non_ascii_name(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="completed")
    async with app_session(world.tenant) as db:
        batch = await db.get(m.AgentBatch, bid)
        assert batch is not None
        batch.name = "Leads \u2013 März 東京 🚀"
        batch.source_filename = "Märzliste.csv"
        batch.source_key = f"{world.tenant}/agent_batch/{bid}/src.csv"
        await db.flush()
    await s3.put_object(f"{world.tenant}/agent_batch/{bid}/src.csv", b"a\n1\n", "text/csv")
    base = f"/api/v1/agents/{world.agent}/batches/{bid}"
    async with _http() as client:
        for url in (f"{base}/download?format=csv", f"{base}/download", f"{base}/source"):
            res = await client.get(url, headers=_h(world, "vera"))
            assert res.status_code == 200, (url, res.text)
            header = res.headers["content-disposition"]
            assert "filename*=UTF-8''" in header
            header.encode("ascii")
        assert "M%C3%A4rz" in res.headers["content-disposition"]


async def test_a_missing_source_is_404(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world)
    async with _http() as client:
        res = await client.get(
            f"/api/v1/agents/{world.agent}/batches/{bid}/source", headers=_h(world, "vera")
        )
        assert res.status_code == 404, res.text
        assert res.json()["detail"] == {"error": "source_missing"}


async def test_a_batch_without_a_file_has_no_source(app_session: AppSessionFactory) -> None:
    """A flow's batch was never uploaded: it shows and exports like any
    other, and its source is simply missing."""
    world = await _world(app_session)
    bid = await _batch(app_session, world)
    async with app_session(world.tenant) as db:
        batch = await db.get(m.AgentBatch, bid)
        assert batch is not None
        batch.source_key = batch.source_filename = batch.source_content_type = None
        batch.flow_run_id = uuid.uuid4()
        batch.flow_stage_id = "check"
    base = f"/api/v1/agents/{world.agent}/batches/{bid}"
    async with _http() as client:
        res = await client.get(f"{base}/source", headers=_h(world, "vera"))
        assert res.status_code == 404, res.text
        assert res.json()["detail"] == {"error": "source_missing"}
        shown = await client.get(base, headers=_h(world, "vera"))
        assert shown.status_code == 200, shown.text
        # The Batch tab offers no "Original file" for it.
        assert shown.json()["hasSource"] is False
        listed = await client.get(
            f"/api/v1/agents/{world.agent}/batches", headers=_h(world, "vera")
        )
        assert listed.status_code == 200, listed.text
        exported = await client.get(f"{base}/download?format=csv", headers=_h(world, "vera"))
        assert exported.status_code == 200, exported.text


async def test_a_crafted_upload_filename_is_sanitised(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    evil = '../x/"evil\r\nX: y.csv'
    async with _http() as client:
        res = await _upload(client, world, _CSV.encode(), name=evil)
        assert res.status_code == 201, res.text
        bid = res.json()["id"]
        async with app_session(world.tenant) as db:
            batch = await db.get(m.AgentBatch, uuid.UUID(bid))
            assert batch is not None
            key = batch.source_key
        prefix = f"{world.tenant}/agent_batch/{bid}/"
        assert key.startswith(prefix)
        tail = key[len(prefix) :]
        assert "/" not in tail and ".." not in tail
        assert not any(c in tail for c in '"\r\n\\')
        for path in ("source", "download?format=csv"):
            got = await client.get(
                f"/api/v1/agents/{world.agent}/batches/{bid}/{path}", headers=_h(world, "anna")
            )
            assert got.status_code == 200, got.text
            header = got.headers["content-disposition"]
            assert "\r" not in header and "\n" not in header
            assert header.count('"') == 2


async def test_a_creator_who_lost_start_reach_cannot_edit(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="draft")
    url = f"/api/v1/agents/{world.agent}/batches/{bid}"
    # Anna, now holding a role without run:start.
    token = get_identity_provider().mint(tenant_id=world.tenant, subject="anna", role="auditor")
    demoted = {"Authorization": f"Bearer {token}"}
    async with _http() as client:
        res = await client.patch(url, json={"name": "x"}, headers=demoted)
        assert res.status_code == 403, res.text
        seen = await client.get(url, headers=demoted)
        assert seen.status_code == 200
        assert seen.json()["mayEdit"] is False


async def _current_version(app_session: AppSessionFactory, world: _World) -> uuid.UUID:
    async with app_session(world.tenant) as db:
        agent = await db.get(m.Agent, world.agent)
        assert agent is not None and agent.current_version_id is not None
        return agent.current_version_id


async def _actions(app_session: AppSessionFactory, world: _World) -> list[str]:
    async with app_session(world.tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AuditEvent.action).where(m.AuditEvent.action.like("agent_batch.%"))
                )
            )
            .scalars()
            .all()
        )


async def test_resume_and_retry_are_the_creators_with_start_reach(
    app_session: AppSessionFactory,
) -> None:
    """Resuming or retrying starts rows, and every row acts as the creator:
    only they may, and only inside their run:start reach. Pausing and
    cancelling stay open to anyone with run:control."""
    world = await _world(app_session)
    version = await _current_version(app_session, world)
    bid = await _batch(app_session, world, status="running", version_id=version)
    url = f"/api/v1/agents/{world.agent}/batches/{bid}"
    token = get_identity_provider().mint(tenant_id=world.tenant, subject="anna", role="auditor")
    demoted = {"Authorization": f"Bearer {token}"}
    async with _http() as client:
        seen = await client.get(url, headers=_h(world, "ben"))
        assert (seen.json()["mayControl"], seen.json()["mayResume"]) == (True, False)
        mine = await client.get(url, headers=_h(world, "anna"))
        assert (mine.json()["mayControl"], mine.json()["mayResume"]) == (True, True)
        assert (await client.get(url, headers=demoted)).json()["mayResume"] is False

        paused = await client.post(f"{url}/pause", headers=_h(world, "ben"))
        assert paused.status_code == 200, paused.text
        for path in ("resume", "retry"):
            res = await client.post(f"{url}/{path}", headers=_h(world, "ben"))
            assert res.status_code == 403, (path, res.text)
            assert res.json()["detail"]["error"] == "not_your_batch"
            res = await client.post(f"{url}/{path}", headers=demoted)
            assert res.status_code in (403, 404), (path, res.text)
        resumed = await client.post(f"{url}/resume", headers=_h(world, "anna"))
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["status"] == "running"
        retried = await client.post(f"{url}/retry", headers=_h(world, "anna"))
        assert retried.status_code == 200, retried.text
        renamed = await client.patch(url, json={"name": "Leads 2"}, headers=_h(world, "anna"))
        assert renamed.status_code == 200, renamed.text
    actions = await _actions(app_session, world)
    for action in ("pause", "resume", "retry", "update"):
        assert actions.count(f"agent_batch.{action}") == 1, (action, actions)


async def test_rehearse_is_audited(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    bid = await _batch(app_session, world, status="draft")
    async with _http() as client:
        res = await client.post(
            f"/api/v1/agents/{world.agent}/batches/{bid}/rehearse", headers=_h(world, "anna")
        )
        assert res.status_code == 200, res.text
    assert (await _actions(app_session, world)).count("agent_batch.rehearse") == 1


async def test_resume_and_retry_refuse_an_archived_agent(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    version = await _current_version(app_session, world)
    bid = await _batch(app_session, world, status="paused", version_id=version)
    async with app_session(world.tenant) as db:
        agent = await db.get(m.Agent, world.agent)
        assert agent is not None
        agent.deleted_at = func.now()
    url = f"/api/v1/agents/{world.agent}/batches/{bid}"
    async with _http() as client:
        for path in ("resume", "retry"):
            res = await client.post(f"{url}/{path}", headers=_h(world, "anna"))
            assert res.status_code == 409, (path, res.text)
            assert res.json()["detail"] == {"error": "batch_unavailable", "reason": "archived"}
        seen = await client.get(url, headers=_h(world, "anna"))
        assert seen.json()["mayResume"] is False
        # Stopping it stays possible.
        cancelled = await client.post(f"{url}/cancel", headers=_h(world, "anna"))
        assert cancelled.status_code == 200, cancelled.text


async def test_flow_batch_cannot_be_paused_resumed_or_retried(
    app_session: AppSessionFactory,
) -> None:
    """A flow's batch runs by itself (its pauses resume on their own, its
    rows retry by the stage's `retries`): pause, resume and retry answer
    409; cancel still works."""
    world = await _world(app_session)
    version = await _current_version(app_session, world)
    bid = await _batch(app_session, world, status="running", version_id=version)
    async with app_session(world.tenant) as db:
        await db.execute(
            update(m.AgentBatch)
            .where(m.AgentBatch.id == bid)
            .values(flow_run_id=uuid.uuid4(), flow_stage_id="check")
        )
    url = f"/api/v1/agents/{world.agent}/batches/{bid}"
    async with _http() as client:
        # The Batch tab knows it for a flow's and offers none of them.
        shown = await client.get(url, headers=_h(world, "anna"))
        assert shown.status_code == 200, shown.text
        assert shown.json()["flowRunId"] is not None
        assert (shown.json()["mayResume"], shown.json()["mayEdit"]) == (False, False)
        assert shown.json()["hasSource"] is True
        for path in ("pause", "resume", "retry"):
            res = await client.post(f"{url}/{path}", headers=_h(world, "anna"))
            assert res.status_code == 409, (path, res.text)
            assert res.json()["detail"]["error"] == "flow_batch"
        capped = await client.patch(url, json={"tokenCap": 5_000_000}, headers=_h(world, "anna"))
        assert capped.status_code == 409, capped.text
        assert capped.json()["detail"]["error"] == "flow_batch"
        cancelled = await client.post(f"{url}/cancel", headers=_h(world, "anna"))
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
