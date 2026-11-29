"""Each process entry point imports cleanly in a fresh interpreter.

The test suite imports `oc8.main` early, which happens to load modules in an
order that hides import cycles. A worker starts from `oc8.cli` instead and
imports its own modules first, so a cycle only it walks into crashes the
container at start while every test stays green.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

ENTRY_IMPORTS = (
    "from oc8.knowledge.worker import get_ingestion_queue, ingest_job, recover_ingestion",
    "from oc8.runtime.worker import run_worker",
    "from oc8.notifications.events import on_run_failed",
    "from oc8.triggers.scheduler import list_active_tenant_ids",
    "from oc8.agent.run_limits import stop_reason",
    "import oc8.main",
)


@pytest.mark.parametrize("statement", ENTRY_IMPORTS)
def test_an_entry_point_imports_on_its_own(statement: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", statement],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-800:]
