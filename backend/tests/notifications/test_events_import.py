"""`oc8.notifications.events` imports on its own.

It imported the stop texts from `oc8.agent.run_limits`, which loads the whole
`oc8.agent` package -- and that chain reaches `oc8.runtime.repository`, which
imports this module back. The app happened to import in an order that hid it;
anything that imported notifications first (enabling a capa, a test) failed
with a circular import. A fresh interpreter is the only honest check: inside
pytest everything is already imported.
"""

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module", ["oc8.notifications.events", "oc8.capas.lifecycle", "oc8.runtime.repository"]
)
def test_module_imports_in_a_fresh_interpreter(module: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", f"import {module}"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr[-2000:]
