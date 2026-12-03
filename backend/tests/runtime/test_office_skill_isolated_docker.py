"""An office skill end to end in the isolated runtime, against a real Docker
sandbox running the office image: the microsoft365 capa is installed and
enabled, so its xlsx skill reaches the agent without an assignment; the
workbook attached to the chat lands in `/workspace/input/`, the skill's
scripts in `/skills/xlsx/scripts/`; `recalc.py` recalculates a copy with
LibreOffice, and what the run wrote to `/workspace/output/` comes back as
run-output FileAttachments.

Only the model and the shell's step loop are stood in for: the sandbox runs
the one `run_shell` command the model would send, the way
`oc8.isolated_shell._run_shell_locally` runs it (`sh -c`, cwd /workspace),
with the network off. Skipped when the office image is not built locally
(`docker build -f backend/Dockerfile.isolated-office -t oc8-agent-isolated-office:dev backend`)."""

from __future__ import annotations

import dataclasses
import io
import json
import uuid
from pathlib import Path
from typing import Any

import docker
import openpyxl
import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.capas.discovery import find_plugin
from oc8.capas.lifecycle import enable_plugin
from oc8.capas.service import install_plugin
from oc8.config import get_settings
from oc8.runtime.isolated import DockerIsolatedRuntime
from oc8.runtime.registry import BUILTIN_ISOLATED_RUNTIME_REF
from oc8.sandbox.docker_driver import DockerSandboxDriver
from oc8.sandbox.types import SandboxHandle, SandboxSpec
from oc8.skills.files import SKILL_FILES_KEY
from oc8.storage import s3
from tests.chat.test_edit_and_switch import _client, _new_chat, _post
from tests.conftest import AppSessionFactory
from tests.runtime.test_run_input_files import _upload

OFFICE_IMAGE = "oc8-agent-isolated-office:dev"


def _no_office_image() -> str | None:
    """Why the test cannot run here, or None. Asked once, at collection, so a
    missing image skips before the database/Redis/MinIO containers start."""
    try:
        docker.from_env().images.get(OFFICE_IMAGE)
    except docker.errors.ImageNotFound:
        return f"{OFFICE_IMAGE} is not built locally"
    except docker.errors.DockerException as exc:
        return f"no Docker: {exc}"
    return None


_SKIP_REASON = _no_office_image()
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or ""),
]
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_CAPAS = Path(__file__).resolve().parents[3] / "capas"
_RW: dict[str, Any] = {"enabled": True, "read": True, "modify": True}

#: The model's one run_shell call: recalculate a copy of the attached
#: workbook (the skill's guardrail: never the original in place).
COMMAND = (
    "set -e; mkdir -p /workspace/output; "
    "cp /workspace/input/sample.xlsx /workspace/output/sample-checked.xlsx; "
    "cd /skills/xlsx/scripts; "
    "python recalc.py /workspace/output/sample-checked.xlsx 90 > /workspace/output/recalc.json"
)


def _workbook() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"], ws["A2"], ws["A3"] = 6, 7, "=A1*A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class _OneShellCall(DockerSandboxDriver):
    """The real driver, running the model's run_shell command in place of the
    shell's step loop -- which would need a model and the internal API."""

    def __init__(self) -> None:
        super().__init__()
        self.spec: SandboxSpec | None = None

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        self.spec = spec
        return await super().provision(
            dataclasses.replace(
                spec,
                command=["sh", "-c", COMMAND],
                workdir="/workspace",
                env={},
                network=None,
                network_disabled=True,
            )
        )


async def _office_agent(app_session: AppSessionFactory, tenant: uuid.UUID) -> uuid.UUID:
    found = find_plugin("microsoft365", [str(_CAPAS)])
    assert found is not None and found.valid and found.manifest is not None, found
    async with app_session(tenant) as db:
        version = await install_plugin(
            db, tenant_id=tenant, manifest_data=dict(found.manifest), trust_level="first_party"
        )
        await enable_plugin(
            db,
            tenant_id=tenant,
            capa_id=version.capa_id,
            granted_permissions=list(version.permissions),
        )
        dept = m.Department(
            tenant_id=tenant, name="Controlling", frame={"tools": {"microsoft365": _RW}}
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Erika",
            status="idle",
            narrowing={},
            definition={},
            presentation={},
            runtime_ref=BUILTIN_ISOLATED_RUNTIME_REF,
        )
        db.add(agent)
        await db.flush()
        return agent.id


async def test_recalc_runs_on_an_attached_workbook_and_the_copy_comes_back(
    app_session: AppSessionFactory,
    redis_url: str,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "capas_path", str(_CAPAS))
    monkeypatch.setattr(settings, "agent_runtime_image", OFFICE_IMAGE)
    monkeypatch.setattr(settings, "agent_runtime_mem_limit", "2g")
    monkeypatch.setattr(settings, "agent_runtime_cpu_limit", 2.0)
    monkeypatch.setattr(settings, "agent_runtime_pids_limit", 512)
    # The shipped default: no sandbox_user. The seed is then root's, and the
    # image's own user (uid 1000) must still enter /workspace and write to it.
    monkeypatch.setattr(settings, "sandbox_user", "")
    monkeypatch.setattr(settings, "agent_runtime_features", ["office"])
    driver = _OneShellCall()
    monkeypatch.setattr("oc8.runtime.isolated.get_sandbox_driver", lambda: driver)

    tenant = uuid.uuid4()
    agent_id = await _office_agent(app_session, tenant)
    async with _client() as c:
        sid = await _new_chat(c, tenant, agent_id)
        att = await _upload(c, tenant, sid, "sample.xlsx", _workbook(), XLSX)
        turn = await _post(c, tenant, sid, "rechne die Mappe nach", attachmentIds=[att])
    run_id = uuid.UUID(turn["runId"])

    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await DockerIsolatedRuntime().execute(
            db, agent=agent, task_text="rechne die Mappe nach", tenant_id=tenant, run_id=run_id
        )
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        # The capa's auto-assigned office skills were seeded where the
        # prompt says, xlsx among them.
        assert sorted(run.context[SKILL_FILES_KEY].values()) == [
            "/skills/docx",
            "/skills/pdf",
            "/skills/pptx",
            "/skills/xlsx",
        ]
        assert "/workspace/input/" in run.context["task"]
        rows = {
            r.filename: r
            for r in (
                await db.execute(
                    select(m.FileAttachment).where(
                        m.FileAttachment.owner_type == "agent_run",
                        m.FileAttachment.owner_id == run_id,
                    )
                )
            ).scalars()
        }
        assert set(rows) == {"sample-checked.xlsx", "recalc.json"}, rows
        checked = rows["sample-checked.xlsx"]
        assert checked.content_type == XLSX
        report = json.loads(await s3.get_object(rows["recalc.json"].bucket_key))
        raw = await s3.get_object(checked.bucket_key)

    assert driver.spec is not None
    assert driver.spec.image == OFFICE_IMAGE
    assert report.get("status") == "success", report
    assert report.get("total_errors") == 0, report
    assert report.get("total_formulas") == 1, report
    # The copy carries the value LibreOffice computed; the formula stays.
    values = openpyxl.load_workbook(io.BytesIO(raw), data_only=True).active
    formulas = openpyxl.load_workbook(io.BytesIO(raw)).active
    assert values is not None and formulas is not None
    assert values["A3"].value == 42
    assert formulas["A3"].value == "=A1*A2"
