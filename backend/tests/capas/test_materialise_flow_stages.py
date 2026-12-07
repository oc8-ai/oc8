"""A plugin's flow_template may hold handoff stages only."""

import logging
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from oc8.capas.materialise import _materialise_flow


def _manifest(stage: dict[str, object]) -> SimpleNamespace:
    dept = str(uuid.uuid4())
    spec = {
        "id": "f",
        "version": "1.0.0",
        "trigger": {"event": "e", "from_department_id": dept},
        "stages": [stage],
    }
    return SimpleNamespace(
        name="p", version="1.0.0", flow_template=SimpleNamespace(name="F", spec=spec)
    )


@pytest.mark.asyncio
async def test_plugin_template_with_agent_stage_is_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = MagicMock()
    db.execute = AsyncMock()
    db.flush = AsyncMock()
    stage = {
        "id": "a",
        "kind": "agent",
        "agent": {
            "agent_id": str(uuid.uuid4()),
            "instruction": "x",
            "result_fields": [{"name": "r"}],
        },
    }
    with caplog.at_level(logging.WARNING):
        await _materialise_flow(db, tenant_id=uuid.uuid4(), manifest=_manifest(stage))  # type: ignore[arg-type]
    db.add.assert_not_called()
    assert "handoff stages only" in caplog.text
